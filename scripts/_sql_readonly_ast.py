"""有界、纯 AST 的只读 SQL 来源证明（task-89 探测模块）。

本模块不 import 主扫描器、不执行 SQL、不写任何库；它只把三类真实来源形状
解析成可被主扫描器消费的事实（owner / parameter / 真实 callee / evidence）：

1. SQLite 惰性只读属性：只认 getter 实际返回值上那个 sqlite3.connect，
   要求 file: URI、mode=ro 且 uri=True；初始化 None、close() 置 None 可以，
   任何不可证的 non-None 赋值、读写 fallback、多 return 形态一律 unsupported。
   事实里带 scope=primary_database_only：mode=ro 只保护主库。
2. _cursor 的 SQL 参数：沿类内转发链（self.row/self.rows/self.scalar ->
   self._cursor）和文件内真实调用点，把每个实际参数分类为
   select / readonly_pragma；identifier 只接受结构证明过的加引号 helper
   （内部双引号加倍），值洞只接受 isoformat() 或结构证明只返回 ISO/None 的
   本地函数。未知/多态/ATTACH/跨 schema 引用一律 unsupported。
3. _RawStore(conn) -> 字面 import 的 schema.py::init_duckdb_schema：
   沿 real module source 递归，把 read_query / execute_script 的实际参数绑定
   成事实；只有「单条 strict SELECT」与「全部是 CREATE/ALTER/DROP 的多语句
   DDL 脚本」可被证明。DDL 是写操作，所以仅在调用方目的地被静态证明
   dest.exists() 先抛错的 fresh-only 路径上才判 proven。schema helper 注入的
   DML/ATTACH/未知 SQL 仍然失败。transaction()/write_connection() 的裸连接体
   不逐条证明（边界写进 boundaries），但其中的字面 ATTACH/COPY 会拒绝。

明确不做（file-local 与 external 未验证边界都写进 Proof.boundaries）：
* 不证明 DuckDBStore.read_connection 只读——单独事实显示它有 RW fallback，
  名字/装饰器/yield 都不算证据；
* 不枚举模块之外的 caller（本模块只证明文件内可见调用点），公共方法若可能被
  外部以未知 SQL 调用，必须由调用方把边界传播出去；
* 不做运行期验证；临时 SQLite/DuckDB 能力反例在测试里。
"""

from __future__ import annotations

import ast
import builtins as _builtins
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from scripts._sql_ast_bindings import _MUTATING_METHODS, BindingInventory

STATUS_PROVEN = "proven"
STATUS_UNSUPPORTED = "unsupported"

# pattern 洞标记：加引号 identifier / ISO 值 / 未证明洞
_QID = "\x01"
_ISO = "\x02"
_UNKNOWN = "\x00"
_BACKTICK = chr(96)

_READONLY_PRAGMAS = frozenset(
    {
        "table_info",
        "table_xinfo",
        "table_list",
        "index_list",
        "index_info",
        "index_xinfo",
        "foreign_key_list",
        "database_list",
        "collation_list",
        "compile_options",
    }
)
_DML_WORDS = frozenset({"insert", "update", "delete", "merge", "replace", "upsert", "truncate"})
_MULTI_DB_WORDS = frozenset({"attach", "detach"})
_FILE_WORDS = frozenset({"copy", "export", "import", "install", "load", "vacuum", "checkpoint"})
_WRITE_WORDS = (
    _DML_WORDS
    | _MULTI_DB_WORDS
    | _FILE_WORDS
    | frozenset(
        {
            "create",
            "alter",
            "drop",
            "pragma",
            "set",
            "reset",
            "call",
            "grant",
            "revoke",
            "into",
            "outfile",
            "dumpfile",
        }
    )
)
_DDL_HEADS = frozenset({"create", "alter", "drop"})
_DDL_OBJECTS = frozenset({"table", "index", "view", "sequence", "schema", "macro", "type"})
_READ_HEADS = frozenset({"select", "with", "show", "explain", "describe", "values"})
_COMPOUND_WORDS = frozenset({"union", "intersect", "except"})

_PROOF_BOUNDARIES_COMMON = (
    "file-local：只证明本模块 AST 中可见的调用点；模块外 import/动态调用未枚举",
    "纯静态：未执行 SQL、未打开数据库；运行期能力由测试里的临时库反例覆盖",
)


# --------------------------------------------------------------------------- #
# 公共事实模型（主扫描器可直接消费/序列化）
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SqlFact:
    """一条被静态分类过的 SQL 参数事实。"""

    kind: str
    statements: int = 0
    main_only: bool = False
    text_preview: str = ""
    text_length: int = 0
    evidence: str = ""
    operation: str = ""
    targets: tuple[str, ...] = ()
    has_where: bool = False
    permissions: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "statements": self.statements,
            "main_only": self.main_only,
            "text_preview": self.text_preview,
            "text_length": self.text_length,
            "evidence": self.evidence,
            "operation": self.operation,
            "targets": list(self.targets),
            "has_where": self.has_where,
            "permissions": list(self.permissions),
        }


@dataclass(frozen=True)
class Binding:
    """一个真实调用点：callee/参数/参数 owner/实际 SQL 参数事实。"""

    callee: str
    callee_line: int
    parameter: str
    parameter_owner: str
    caller_line: int
    via: tuple[str, ...]
    sql: SqlFact

    def to_dict(self) -> dict:
        return {
            "callee": self.callee,
            "callee_line": self.callee_line,
            "parameter": self.parameter,
            "parameter_owner": self.parameter_owner,
            "caller_line": self.caller_line,
            "via": list(self.via),
            "sql": self.sql.to_dict(),
        }


@dataclass(frozen=True)
class Proof:
    """单个来源形状的证明结果；unsupported 必须带 rejections。"""

    name: str
    status: str
    owners: tuple[str, ...] = ()
    bindings: tuple[Binding, ...] = ()
    evidence: tuple[str, ...] = ()
    rejections: tuple[str, ...] = ()
    boundaries: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == STATUS_PROVEN

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "status": self.status,
            "owners": list(self.owners),
            "bindings": [item.to_dict() for item in self.bindings],
            "evidence": list(self.evidence),
            "rejections": list(self.rejections),
            "boundaries": list(self.boundaries),
        }


# --------------------------------------------------------------------------- #
# 小型 SQL lexer + 分类器（只判结构，不做语义执行）
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class _Token:
    kind: str
    value: str


def _tokenize_sql(text: str) -> list[_Token] | None:
    tokens: list[_Token] = []
    index = 0
    length = len(text)
    closers = {"'": "'", '"': '"', _BACKTICK: _BACKTICK, "[": "]"}
    while index < length:
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if text.startswith("--", index):
            end = text.find("\n", index)
            if end < 0:
                return tokens
            index = end + 1
            continue
        if text.startswith("/*", index):
            end = text.find("*/", index + 2)
            if end < 0:
                return None
            index = end + 2
            continue
        closer = closers.get(char)
        if closer is not None:
            value: list[str] = []
            index += 1
            while index < length:
                current = text[index]
                if current == closer:
                    if index + 1 < length and text[index + 1] == closer and closer != "]":
                        value.append(closer)
                        index += 2
                        continue
                    index += 1
                    break
                value.append(current)
                index += 1
            else:
                return None
            kind = "string" if char == "'" else "ident"
            joined = "".join(value)
            tokens.append(_Token(kind, joined if kind == "string" else joined.lower()))
            continue
        if char.isalpha() or char == "_":
            end = index + 1
            while end < length and (text[end].isalnum() or text[end] in {"_", "$"}):
                end += 1
            tokens.append(_Token("word", text[index:end].lower()))
            index = end
            continue
        if char.isdigit():
            end = index + 1
            while end < length and (text[end].isdigit() or text[end] == "."):
                end += 1
            tokens.append(_Token("number", text[index:end]))
            index = end
            continue
        tokens.append(_Token("punct", char))
        index += 1
    return tokens


def _split_statements(tokens: list[_Token]) -> list[list[_Token]]:
    statements: list[list[_Token]] = []
    current: list[_Token] = []
    for token in tokens:
        if token.kind == "punct" and token.value == ";":
            if current:
                statements.append(current)
            current = []
        else:
            current.append(token)
    if current:
        statements.append(current)
    return statements


def _skip_ddl_if_exists(tokens: list[_Token], start: int) -> int:
    """跳过 DDL objecttype 后的语法噪声 if exists / if not exists。

    只在真实 token phase 生效：if/not/exists 必须是未加引号的 word；
    引号 identifier（如字面表名 "if"）不是语法关键字，绝不跳过。
    """
    if start >= len(tokens) or tokens[start].kind != "word" or tokens[start].value != "if":
        return start
    if start + 1 >= len(tokens) or tokens[start + 1].kind != "word":
        return start
    if tokens[start + 1].value == "exists":
        return start + 2
    if (
        tokens[start + 1].value == "not"
        and start + 2 < len(tokens)
        and tokens[start + 2].kind == "word"
        and tokens[start + 2].value == "exists"
    ):
        return start + 3
    return start


def _has_schema_qualifier(tokens: list[_Token]) -> bool:
    """FROM/JOIN/INTO/UPDATE/TABLE 后出现的 x.y 才可能是 ATTACH 的其它 schema。"""
    anchors = {"from", "join", "into", "update", "table", "references", "using"}
    for index, head in enumerate(tokens):
        if head.kind != "word" or head.value not in anchors:
            continue
        start = index + 1
        if head.value in _DDL_OBJECTS:
            start = _skip_ddl_if_exists(tokens, start)
        if start + 2 >= len(tokens):
            continue
        name, dot, table = tokens[start : start + 3]
        if name.kind not in {"word", "ident"} or dot.kind != "punct" or dot.value != ".":
            continue
        if table.kind not in {"word", "ident"}:
            continue
        if name.value != "main":
            return True
    return False


def _ddl_allowed(words: list[str]) -> bool:
    head = words[0]
    if head == "create":
        body = words[1:]
        while body and body[0] in {"or", "replace", "unique", "temporary", "temp"}:
            body = body[1:]
        if not body or body[0] not in _DDL_OBJECTS:
            return False
        return not (body[0] == "table" and "as" in words and "select" in words)
    if head == "alter":
        return len(words) > 1 and words[1] in _DDL_OBJECTS
    if head == "drop":
        return len(words) > 1 and words[1] in _DDL_OBJECTS
    return False


def _classify_statement(tokens: list[_Token]) -> tuple[str, bool, str]:
    """返回 (kind, main_only, evidence)。"""
    words = [token.value for token in tokens if token.kind == "word"]
    if not words:
        return "unknown", False, "empty statement"
    head = words[0]
    main_only = not _has_schema_qualifier(tokens)
    if head in _READ_HEADS:
        compound = sorted(word for word in words if word in _COMPOUND_WORDS)
        if compound:
            return (
                "compound",
                main_only,
                f"compound query {compound[:3]} is not an authorized single shape",
            )
        banned = sorted(word for word in words if word in _WRITE_WORDS)
        if banned:
            if banned[0] in _MULTI_DB_WORDS:
                return "attach", main_only, f"attach word inside {head}: {banned[:3]}"
            if banned[0] in _DML_WORDS:
                if head == "with":
                    # CTE 头部的 DML 不是一条可独立分类的 DML 语句：与
                    # readonly_sql_fact 的公开拒绝保持一致，不得在这里再拆成
                    # 第二条正常 DML fact。
                    return (
                        "unknown",
                        main_only,
                        f"CTE/with statement contains DML {banned[:3]}: not a sole readable statement",
                    )
                return "dml", main_only, f"CTE/DML word inside {head}: {banned[:3]}"
            if banned[0] in _FILE_WORDS:
                return "file_write", main_only, f"file op inside {head}: {banned[:3]}"
            return "write", main_only, f"write word inside {head}: {banned[:3]}"
        if head == "with" and "select" not in words:
            return "unknown", main_only, "WITH without SELECT"
        return "select", main_only, f"{head} with no write words"
    if head == "pragma":
        if any(token.kind == "punct" and token.value == "=" for token in tokens):
            return "write", main_only, "PRAGMA assignment"
        rest = [token.value for token in tokens[1:] if token.kind in {"word", "ident"}]
        if not rest:
            return "unknown", main_only, "PRAGMA without name"
        name = rest[0]
        if name in _READONLY_PRAGMAS:
            return "readonly_pragma", main_only, f"PRAGMA {name} in readonly allowlist"
        return "write", main_only, f"PRAGMA {name} not in readonly allowlist"
    if head in _DML_WORDS:
        return "dml", main_only, f"DML {head}"
    if head in _MULTI_DB_WORDS:
        return "attach", main_only, f"{head} targets another database"
    if head in _FILE_WORDS:
        return "file_write", main_only, f"file operation {head}"
    if head in _DDL_HEADS:
        if _ddl_allowed(words):
            return "ddl", main_only, f"DDL {head} in fresh-schema allowlist"
        return "write", main_only, f"DDL {head} outside allowlist"
    return "unknown", main_only, f"first word {head}"


def _statement_targets(tokens: list[_Token], head: str) -> tuple[str, ...]:
    values = [token.value for token in tokens]

    def after(keyword: str) -> str:
        for index, value in enumerate(values):
            if value == keyword and index + 1 < len(values):
                next_value = values[index + 1]
                if next_value == "." and index + 2 < len(values):
                    next_value = values[index + 2]
                return next_value
        return ""

    if head == "insert":
        target = after("into")
        return (target,) if target else ()
    if head == "update":
        return (values[1],) if len(values) > 1 else ()
    if head == "delete":
        target = after("from")
        return (target,) if target else ()
    if head in {"create", "alter", "drop"}:
        for index, token in enumerate(tokens):
            if token.kind != "word" or token.value not in _DDL_OBJECTS:
                continue
            start = _skip_ddl_if_exists(tokens, index + 1)
            if start >= len(tokens):
                return ()
            first = tokens[start]
            if first.kind not in {"word", "ident"}:
                return ()
            if (
                start + 2 < len(tokens)
                and tokens[start + 1].kind == "punct"
                and tokens[start + 1].value == "."
                and tokens[start + 2].kind in {"word", "ident"}
            ):
                return (f"{first.value}.{tokens[start + 2].value}",)
            return (first.value,)
        return ()
    if head in {"select", "with"}:
        target = after("from")
        return (target,) if target else ()
    return ()


def _classify_pattern(pattern: str) -> SqlFact:
    if _UNKNOWN in pattern:
        return SqlFact("unknown", evidence="dynamic SQL hole not proven")
    preview_source = pattern.replace(_QID, '"quoted_identifier"').replace(_ISO, "1970-01-01")
    tokens = _tokenize_sql(preview_source)
    if tokens is None:
        return SqlFact("unknown", evidence="unterminated SQL literal/comment")
    statements = _split_statements(tokens)
    if not statements:
        return SqlFact("unknown", evidence="empty SQL")
    classified = [_classify_statement(statement) for statement in statements]
    kinds = [item[0] for item in classified]
    preview = preview_source.replace("\n", " ")[:200]
    if len(statements) == 1:
        kind, main_only, evidence = classified[0]
        words = [token.value for token in statements[0] if token.kind in {"word", "ident"}]
        head = words[0] if words else ""
        return SqlFact(
            kind,
            statements=1,
            main_only=main_only,
            text_preview=preview,
            text_length=len(preview_source),
            evidence=evidence,
            operation=head,
            targets=_statement_targets(statements[0], head),
            has_where="where" in words,
        )
    if all(kind == "ddl" for kind in kinds) and all(item[1] for item in classified):
        return SqlFact(
            "ddl_script",
            statements=len(statements),
            text_preview=preview,
            text_length=len(preview_source),
            evidence=f"{len(statements)} DDL statements, every statement in allowlist",
        )
    return SqlFact(
        "multi_statement",
        statements=len(statements),
        main_only=False,
        text_preview=preview,
        text_length=len(preview_source),
        evidence=f"multi-statement kinds={sorted(set(kinds))}",
    )


def readonly_sql_fact(text: str) -> SqlFact | None:
    """公共 R1 API：只证明单条 main-only 的 SELECT / 只读 PRAGMA 语句形状。

    不背书 connection 权限、任何外部 UDF/扩展副作用或运行期数据；调用方必须
    自己证明连接只读。注释、字符串、identifier 不能冒充语句（lexer 先分类）；
    ATTACH/COPY/write PRAGMA/journal_mode/WAL/writable_schema/query_only=OFF、
    EXPLAIN ANALYZE DML、多语句与跨 schema 一律返回 None。
    """
    if not isinstance(text, str):
        return None
    fact = _classify_pattern(text)
    if fact.kind not in {"select", "readonly_pragma"}:
        return None
    if fact.statements != 1 or not fact.main_only:
        return None
    return fact


# --------------------------------------------------------------------------- #
# AST 基础设施
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class _Import:
    module: str
    name: str | None
    line: int


def _imports(tree: ast.Module) -> dict[str, _Import]:
    result: dict[str, _Import] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                result[alias.asname or alias.name.split(".")[0]] = _Import(
                    alias.name, None, node.lineno
                )
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                result[alias.asname or alias.name] = _Import(node.module, alias.name, node.lineno)
    return result


_MISSING = object()


def _literal_value(node: ast.expr | None) -> object:
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, int, float, bool)):
        return node.value
    if isinstance(node, ast.Constant) and node.value is None:
        return None
    return _MISSING


def _raw_assignments(tree: ast.Module) -> dict[str, list[ast.expr]]:
    result: dict[str, list[ast.expr]] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    result.setdefault(target.id, []).append(node.value)
    return result


def _module_constants(tree: ast.Module) -> dict[str, object]:
    """literal 常量只取 module scope 唯一、非条件、无 mutation 的 binding。"""
    inventory = BindingInventory(tree)
    module = inventory.module_scope_id
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names.extend(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
    dangerous = {
        "dynamic_execution",
        "dynamic_import",
        "fast_locals_not_rebinding",
        "unproven_object_namespace",
    }
    if any(item.reason in dangerous for item in inventory.unproven(module)):
        return {}
    result: dict[str, object] = {}
    for name in names:
        events = inventory.bindings(name, module, value_only=True)
        if len(events) != 1:
            continue
        event = events[0]
        if event.conditional or event.unproven:
            continue
        if event.kind not in {"assign", "ann_assign"} or event.value_node is None:
            continue
        if any(
            mutation.name == name
            or (mutation.name is None and mutation.native and mutation.scope_id == module)
            for mutation in inventory.mutations(name=name)
        ):
            continue
        literal = _literal_value(event.value_node)
        if literal is not _MISSING:
            result[name] = literal
    return result


def _local_assignments(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> dict[str, list[ast.expr]]:
    result: dict[str, list[ast.expr]] = {}
    for node in ast.walk(function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node is not function:
            continue
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    result.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            result.setdefault(node.target.id, []).append(node.value)
    return result


def _loop_bindings(
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
) -> dict[str, list[str]]:
    """for 循环字面量迭代变量：把 for column in ("a", "b") 解析成候选值。"""
    result: dict[str, list[str]] = {}
    if owner is None:
        return result
    for node in ast.walk(owner):
        if not isinstance(node, ast.For):
            continue
        targets = [target.id for target in ast.walk(node.target) if isinstance(target, ast.Name)]
        if not targets or not isinstance(node.iter, (ast.Tuple, ast.List)):
            continue
        for target in targets:
            values: list[str] = []
            for element in node.iter.elts:
                if (
                    target == targets[0]
                    and isinstance(element, ast.Constant)
                    and isinstance(element.value, str)
                ):
                    values.append(element.value)
                elif (
                    len(targets) > 1
                    and isinstance(element, (ast.Tuple, ast.List))
                    and targets.index(target) < len(element.elts)
                    and isinstance(element.elts[targets.index(target)], ast.Constant)
                    and isinstance(element.elts[targets.index(target)].value, str)
                ):
                    values.append(element.elts[targets.index(target)].value)
            if values:
                result.setdefault(target, []).extend(values)
    return result


def _definition_nodes(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return "<dynamic>"


def _call_name(node: ast.expr, imports: dict[str, _Import]) -> str:
    if isinstance(node, ast.Name):
        entry = imports.get(node.id)
        if entry is None:
            return node.id
        if entry.name is None:
            return entry.module
        return f"{entry.module}.{entry.name}"
    if isinstance(node, ast.Attribute):
        base = node.value
        if isinstance(base, ast.Name):
            entry = imports.get(base.id)
            if entry is not None:
                root = entry.module if entry.name is None else f"{entry.module}.{entry.name}"
            else:
                root = base.id
            return f"{root}.{node.attr}"
        return f"{_dotted(base)}.{node.attr}"
    return _dotted(node)


def _enclosing_function(
    tree: ast.Module, lineno: int
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    candidates = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.lineno <= lineno <= (node.end_lineno or node.lineno)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda node: node.lineno)


def _enclosing_class(tree: ast.Module, lineno: int) -> ast.ClassDef | None:
    candidates = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        and node.lineno <= lineno <= (node.end_lineno or node.lineno)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda node: node.lineno)


# --------------------------------------------------------------------------- #
# 结构证明：加引号 identifier helper / ISO producer
# --------------------------------------------------------------------------- #
def _flatten_add(node: ast.expr) -> list[ast.expr] | None:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _flatten_add(node.left)
        right = _flatten_add(node.right)
        if left is None or right is None:
            return None
        return left + right
    return [node]


def _quote_literal(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in {'"', "'"}:
        return node.value
    return None


def _is_doubling_replace(node: ast.expr, quote: str) -> bool:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    if node.func.attr != "replace" or len(node.args) != 2 or node.keywords:
        return False
    if not isinstance(node.func.value, ast.Name):
        return False
    first, second = node.args
    if not (isinstance(first, ast.Constant) and isinstance(second, ast.Constant)):
        return False
    return first.value == quote and second.value == quote * 2


def _is_quote_body(node: ast.expr) -> str | None:
    parts = _flatten_add(node)
    if parts is None or len(parts) != 3:
        return None
    first = _quote_literal(parts[0])
    same = _quote_literal(parts[2])
    if first is None or first != same or not _is_doubling_replace(parts[1], first):
        return None
    return first


_DANGEROUS_MODULE_UNPROVEN = frozenset(
    {
        "dynamic_execution",
        "dynamic_import",
        "star_import",
        "star_import_unknown_names",
        "unproven_object_namespace",
        "conditional_binding_unresolved",
        "fast_locals_not_rebinding",
    }
)


def _module_source_unproven(inventory: BindingInventory, module: str) -> bool:
    """module source 可能被不可枚举改写：只统计能改写 source/binding 的 unproven。

    import-registry/attribute-identity 等具体 mutation unproven 由对应 guard 负责，
    不能在这里当作“整个 module source 不可信”（否则 canonical bootstrap 会误伤）。
    """
    return any(
        item.reason in _DANGEROUS_MODULE_UNPROVEN
        for item in inventory.unproven(module)
    )

_PURE_RECORD_ANNOTATIONS = frozenset(
    {"str", "int", "float", "bool", "bytes", "bytearray", "dict", "list", "tuple", "set", "frozenset"}
)
_PURE_RECORD_IDENTITY_SLOTS = frozenset(
    {"__new__", "__init__", "__bases__", "__base__", "__mro__", "__dict__", "__class__"}
)


def _pure_record_value(expr: ast.expr | None) -> bool:
    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.USub, ast.UAdd)):
        return isinstance(expr.operand, ast.Constant)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return all(_pure_record_value(item) for item in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(
            key is not None and _pure_record_value(key) and _pure_record_value(value)
            for key, value in zip(expr.keys, expr.values, strict=False)
        )
    return False


def _inert_record_method(method: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """record 方法只能惰性：docstring / pass / return None；任何调用/导入/属性写都拒绝。"""
    if isinstance(method, ast.AsyncFunctionDef):
        return False
    body = list(method.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    for statement in body:
        if isinstance(statement, ast.Pass):
            continue
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            continue
        if isinstance(statement, ast.Return) and (
            statement.value is None
            or (isinstance(statement.value, ast.Constant) and statement.value.value is None)
        ):
            continue
        return False
    return True


def _canonical_import_member(
    inventory: BindingInventory, imports: dict[str, _Import], local: str, module: str, name: str
) -> bool:
    """local 名字必须是唯一、未被 rebind 的 literal import member（防 fake 同名）。"""
    entry = imports.get(local)
    if entry is None or entry.module != module or entry.name != name:
        return False
    events = inventory.bindings(local, inventory.module_scope_id, value_only=True)
    if (
        len(events) != 1
        or events[0].kind not in {"import", "import_from"}
        or events[0].conditional
        or events[0].unproven
    ):
        return False
    for mutation in inventory.mutations(name=local):
        if mutation.kind in _SEQUENCE_MUTATION_KINDS:
            continue
        if mutation.name in {None, local} and mutation.native:
            return False
    return True


def _pure_record_definition(
    klass: ast.ClassDef, inventory: BindingInventory, imports: dict[str, _Import]
) -> bool:
    """bounded pure data record：canonical dataclass/NamedTuple + literal fields + inert。

    decorator/base 必须是 canonical dataclasses.dataclass / typing.NamedTuple 的
    唯一未 rebind literal import；class identity、__new__/__init__/base 等 slot 写
    一律拒绝；class body 只允许 docstring/字段/literal 常量/inert 方法。
    """
    # class 关键字（metaclass=/**kwargs）在 class 创建时就执行任意 callable，
    # 是 record body/字段来源之外的 live behavior；bounded 证明不建模它，
    # 任意 keyword 一律拒绝（不虚构曾观测到的 live bypass，仅 defense in depth）。
    if klass.keywords:
        return False
    module = inventory.module_scope_id
    events = inventory.bindings(klass.name, module, value_only=True)
    if (
        len(events) != 1
        or events[0].kind != "class"
        or events[0].node is not klass
        or events[0].conditional
        or events[0].unproven
    ):
        return False
    for mutation in inventory.mutations():
        base = mutation.base or ""
        if base != klass.name and not base.startswith(klass.name + "."):
            continue
        if mutation.kind == "setattr" or mutation.name in _PURE_RECORD_IDENTITY_SLOTS:
            return False
    if not klass.decorator_list and not klass.bases:
        # 未声明 dataclass/NamedTuple 的普通 class 不是 pure record：保持
        # INSTANCE/capability 语义，不给空 class 当 data 的捷径。
        return False
    for decorator in klass.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if not (
            isinstance(target, ast.Name)
            and _canonical_import_member(
                inventory, imports, target.id, "dataclasses", "dataclass"
            )
        ):
            return False
    for base in klass.bases:
        if not (
            isinstance(base, ast.Name)
            and _canonical_import_member(
                inventory, imports, base.id, "typing", "NamedTuple"
            )
        ):
            return False
    body = list(klass.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    for statement in body:
        if isinstance(statement, ast.AnnAssign):
            if not isinstance(statement.target, ast.Name):
                return False
            if statement.value is not None:
                if not _pure_record_value(statement.value):
                    return False
            elif not (
                isinstance(statement.annotation, ast.Name)
                and statement.annotation.id in _PURE_RECORD_ANNOTATIONS
            ):
                return False
        elif isinstance(statement, ast.Assign):
            if len(statement.targets) != 1 or not isinstance(statement.targets[0], ast.Name):
                return False
            if not _pure_record_value(statement.value):
                return False
        elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not _inert_record_method(statement):
                return False
        else:
            return False
    return True

def _quoted_identifier_helpers(tree: ast.Module) -> dict[str, str]:
    """结构证明：module def 无 decorator、唯一绑定，wrap quote == escape quote。"""
    helpers: dict[str, str] = {}
    inventory = BindingInventory(tree)
    module = inventory.module_scope_id
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.decorator_list:
            continue
        name = node.name
        events = inventory.bindings(name, module, value_only=True)
        if len(events) != 1 or events[0].kind != "def" or events[0].line != node.lineno:
            continue
        if events[0].conditional or events[0].unproven:
            continue
        mutated = any(
            mutation.name in {None, name}
            and mutation.kind not in _SEQUENCE_MUTATION_KINDS
            and module in (mutation.scope_id, mutation.affected_scope_id)
            for mutation in inventory.mutations(name=name)
        )
        if mutated or _module_source_unproven(inventory, module):
            continue
        if len(node.args.args) != 1 or node.args.vararg or node.args.kwarg:
            continue
        returns = [item for item in ast.walk(node) if isinstance(item, ast.Return)]
        if len(returns) != 1 or returns[0].value is None:
            continue
        quote = _is_quote_body(returns[0].value)
        if quote is not None:
            helpers[name] = f"identifier_quoted:{name}:wrap={quote}:replace(doubling same quote)"
    if not helpers:
        return helpers
    roots = {name: name for name in helpers}
    aliases: dict[str, str] = {}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign):
                targets, value = [node.target], node.value
            if not isinstance(value, ast.Name) or value.id not in roots:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in roots:
                    roots[target.id] = roots[value.id]
                    changed = True
    attrs = {"__code__", "__defaults__", "__kwdefaults__", "__dict__", "__globals__", "__closure__"}
    for node in ast.walk(tree):
        targets: list[ast.expr] = []
        if isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        for target in targets:
            if isinstance(target, ast.Attribute) and target.attr in attrs:
                base = target.value
                if isinstance(base, ast.Name) and base.id in roots:
                    aliases[base.id] = roots[base.id]
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Attribute)
                and target.value.attr in attrs
                and isinstance(target.value.value, ast.Name)
                and target.value.value.id in roots
            ):
                aliases[target.value.value.id] = roots[target.value.value.id]
        if isinstance(node, ast.Delete):
            for target in node.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr in attrs
                    and isinstance(target.value, ast.Name)
                    and target.value.id in roots
                ):
                    aliases[target.value.id] = roots[target.value.id]
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "setattr"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in roots
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in attrs
        ):
            aliases[node.args[0].id] = roots[node.args[0].id]
    for root in aliases.values():
        helpers.pop(root, None)
    parents = _parents(tree)
    tainted: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Name) and node.id in roots):
            continue
        parent = parents.get(id(node))
        allowed = isinstance(parent, ast.Call) and parent.func is node
        if isinstance(parent, (ast.Assign, ast.AnnAssign)):
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            allowed = len(targets) == 1 and isinstance(targets[0], ast.Name)
            if allowed and any(
                isinstance(klass, ast.ClassDef)
                and klass.lineno <= node.lineno <= (klass.end_lineno or 0)
                for klass in ast.walk(tree)
            ):
                # 类体赋值即字段/容器持有，之后可被取出篡改；不再算 direct callable。
                allowed = False
        if not allowed:
            tainted.add(roots[node.id])
    for root in tainted:
        helpers.pop(root, None)
    return helpers


def _helper_shadowed(
    name: str, owner: ast.FunctionDef | ast.AsyncFunctionDef | None, scope: _Scope
) -> bool:
    if name not in scope.quoted:
        return True
    module = scope.inventory.module_scope_id
    events = scope.inventory.bindings(name, module, value_only=True)
    if len(events) != 1 or events[0].kind != "def":
        return True
    if _name_mutated(scope, name, None) or _module_source_unproven(
        scope.inventory, module
    ):
        return True
    if owner is not None:
        if _name_events(scope, name, owner):
            return True
        if _name_mutated(scope, name, owner):
            return True
    return False


def _iso_producers(tree: ast.Module) -> dict[str, str]:
    """只接受 exact native date/datetime 构造/fromisoformat 或已证 producer；isinstance subclass 不放行。"""
    functions = _definition_nodes(tree)
    imports = _imports(tree)
    inventory = BindingInventory(tree)
    module = inventory.module_scope_id
    result: dict[str, str] = {}
    cache: dict[str, bool] = {}

    def unpatched(expr: ast.expr, expected: str) -> bool:
        if _call_name(expr, imports) != expected:
            return False
        root: ast.expr = expr
        while isinstance(root, ast.Attribute):
            root = root.value
        if not (isinstance(root, ast.Name) and root.id in imports):
            return False
        events = inventory.bindings(root.id, module, value_only=True)
        if len(events) != 1 or events[0].conditional or events[0].unproven:
            return False
        if any(
            mutation.name in {None, root.id}
            and mutation.kind not in _SEQUENCE_MUTATION_KINDS
            and module in (mutation.scope_id, mutation.affected_scope_id)
            and mutation.native
            for mutation in inventory.mutations(name=root.id)
        ):
            return False
        return not _native_patched_tree(tree, inventory, imports, {"datetime"}, _NATIVE_MEMBERS)

    def local_exact(name: str, function: ast.FunctionDef, depth: int) -> bool:
        if depth > 3:
            return False
        assignments = [
            node
            for node in ast.walk(function)
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
        ]
        if not assignments:
            return False
        return all(iso_receiver(node.value, function, depth + 1) for node in assignments)

    def iso_receiver(expr: ast.expr, function: ast.FunctionDef, depth: int = 0) -> bool:
        if depth > 5:
            return False
        if isinstance(expr, ast.Call):
            func = expr.func
            if isinstance(func, ast.Attribute) and func.attr in {"isoformat", "date"}:
                return iso_receiver(func.value, function, depth + 1)
            if unpatched(func, "datetime.date") or unpatched(func, "datetime.datetime"):
                return True
            if unpatched(func, "datetime.date.fromisoformat") or unpatched(
                func, "datetime.datetime.fromisoformat"
            ):
                return True
            if isinstance(func, ast.Name) and func.id in functions:
                return is_producer(func.id, (function.name,))
            return False
        if isinstance(expr, ast.Name):
            return local_exact(expr.id, function, depth + 1)
        return False

    def is_producer(name: str, stack: tuple[str, ...]) -> bool:
        if name in cache:
            return cache[name]
        if name in stack or name not in functions:
            return False
        function = functions[name]
        if function.decorator_list:
            return False
        events = inventory.bindings(name, module, value_only=True)
        if (
            len(events) != 1
            or events[0].kind != "def"
            or events[0].line != function.lineno
            or events[0].conditional
            or events[0].unproven
            or any(
                mutation.name in {None, name}
                and module in (mutation.scope_id, mutation.affected_scope_id)
                and mutation.native
                for mutation in inventory.mutations(name=name)
            )
        ):
            return False
        if any(
            event.name == "isinstance"
            for scope in inventory.scopes()
            for event in inventory.bindings("isinstance", scope.scope_id)
        ):
            return False
        returns = [node for node in ast.walk(function) if isinstance(node, ast.Return)]
        if not returns:
            return False
        for item in returns:
            value = item.value
            if value is None or (isinstance(value, ast.Constant) and value.value is None):
                continue
            if isinstance(value, ast.Call):
                if isinstance(value.func, ast.Attribute) and value.func.attr == "isoformat":
                    if iso_receiver(value.func.value, function):
                        continue
                elif isinstance(value.func, ast.Name) and is_producer(
                    value.func.id, stack + (name,)
                ):
                    continue
            return False
        cache[name] = True
        return True

    for name in functions:
        if is_producer(name, ()):
            result[name] = f"iso_producer:{name}:exact-native-date"
    return result


def _function_iso_producer(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    scope: _Scope,
    stack: tuple[int, ...] = (),
) -> bool:
    """结构证明：任意（含类方法）函数只返回 None / isoformat() / ISO producer。"""
    key = (id(function), _exemption_context(scope.tree))
    if key in scope.iso_cache:
        return scope.iso_cache[key]
    if id(function) in stack:
        return False
    returns = [node for node in ast.walk(function) if isinstance(node, ast.Return)]
    if not returns:
        return False
    for item in returns:
        value = item.value
        if value is None or (isinstance(value, ast.Constant) and value.value is None):
            continue
        if isinstance(value, ast.Call):
            if (
                isinstance(value.func, ast.Attribute)
                and value.func.attr == "isoformat"
                and _iso_receiver_safe(value.func.value, scope, function)
            ):
                continue
            if isinstance(value.func, ast.Name) and value.func.id in scope.iso:
                continue
            if isinstance(value.func, ast.Attribute):
                klass = _receiver_class(value.func.value, scope, function, frozenset())
                target = _find_method(scope, klass, value.func.attr) if klass else None
                if target is not None and _function_iso_producer(
                    target, scope, stack + (id(function),)
                ):
                    continue
            if (
                isinstance(value.func, ast.Name)
                and value.func.id in scope.functions
                and _function_iso_producer(
                    scope.functions[value.func.id], scope, stack + (id(function),)
                )
            ):
                continue
            return False
        return False
    scope.iso_cache[key] = True
    return True


_NATIVE_PATCHED_CACHE_BUDGET = 64
_NativePatchedCacheKey = tuple[
    frozenset[str],
    frozenset[str],
    bool,
    frozenset[int],
    frozenset[int],
    frozenset[int],
]


@dataclass
class _Scope:
    module: str
    tree: ast.Module
    consts: dict[str, object]
    quoted: dict[str, str]
    iso: dict[str, str]
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef]
    classes: dict[str, ast.ClassDef]
    imports: dict[str, _Import]
    inventory: BindingInventory = field(default=None)  # type: ignore[assignment]
    iso_cache: dict[
        tuple[int, tuple[frozenset[int], frozenset[int]]], bool
    ] = field(default_factory=dict)
    loop_cache: dict[
        tuple[int, tuple[frozenset[int], frozenset[int]]], dict[str, list[str]]
    ] = field(default_factory=dict)
    # native 判断只依赖本 _Scope 的 AST/inventory snapshot + module_names/members/
    # force_closure + 当前 tree 豁免上下文；键含豁免上下文，candidate/restore 阶段
    # 不会互相复用。每 _Scope 有界，超限只停止新增，不复用 partial/删除条目。
    native_cache: dict[_NativePatchedCacheKey, bool] = field(default_factory=dict)
    # canonical builtin identity cache，按本 _Scope 的 inventory snapshot 与 lexical
    # scope_id 隔离；不同 scope/模块不共享同一 cache。
    builtin_identity: _BuiltinIdentity | None = None

    @classmethod
    def build(cls, tree: ast.Module, module: str) -> _Scope:
        return cls(
            module=module,
            tree=tree,
            consts=_module_constants(tree),
            quoted=_quoted_identifier_helpers(tree),
            iso=_iso_producers(tree),
            functions=_definition_nodes(tree),
            classes={node.name: node for node in tree.body if isinstance(node, ast.ClassDef)},
            imports=_imports(tree),
            inventory=BindingInventory(tree),
        )


# --------------------------------------------------------------------------- #
# SQL/URI 表达式解析
# --------------------------------------------------------------------------- #
_CANDIDATE_BUDGET = 64


def _dedupe(items: Iterable[str]) -> list[str]:
    result: list[str] = []
    for item in items:
        if item not in result:
            result.append(item)
    return result


def _bounded_patterns(items: Iterable[str]) -> list[str]:
    """受限分支候选必须完整覆盖；超预算或含洞即 Unsupported 标记，不截断。"""
    patterns = _dedupe(items)
    if len(patterns) > _CANDIDATE_BUDGET:
        return [_UNKNOWN]
    return patterns


_CANDIDATE_BUDGET = 64


def _concat_candidates(left: list[str], right: list[str], limit: int) -> list[str] | None:
    """完整笛卡尔积；超过预算即 Unsupported（绝不截断后当 proven）。"""
    if not left or not right:
        return None
    product = _dedupe([first + second for first in left for second in right])
    if len(product) > min(limit, _CANDIDATE_BUDGET):
        return None
    return product


def _scope_id_of(scope: _Scope, owner: ast.AST | None) -> str | None:
    if owner is None:
        return scope.inventory.module_scope_id
    return scope.inventory.scope_id_of(owner)


# 运行期函数身份 = 函数对象本身（__code__/defaults/closure/globals/...）。
# 名字仍是原 def/import 不等于行为仍是源码：这些 slot 的写/删都能把已审计
# body 换掉。只按结构（target 路径/值来源）判定，不按函数名白名单；普通
# literal data mapping（manifest/list/JSON metadata）的字段写不在此列。
_FUNCTION_IDENTITY_SLOTS = frozenset(
    {
        "__code__",
        "__defaults__",
        "__kwdefaults__",
        "__globals__",
        "__closure__",
        "__dict__",
        "__wrapped__",
        "__func__",
        "__self__",
        "__module__",
        "__qualname__",
        "__class__",
        "cell_contents",
    }
)


def _identity_path(expr: ast.expr) -> str | None:
    """Name / Attribute / literal-key Subscript 的精确路径；动态下标返回 None。"""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        base = _identity_path(expr.value)
        return f"{base}.{expr.attr}" if base is not None else None
    if isinstance(expr, ast.Subscript):
        base = _identity_path(expr.value)
        if (
            base is not None
            and isinstance(expr.slice, ast.Constant)
            and isinstance(expr.slice.value, str)
        ):
            return f"{base}[{expr.slice.value!r}]"
    return None


def _identity_receiver(expr: ast.expr, aliases: set[str]) -> bool:
    """可写 receiver 是否来自函数对象身份（函数或其 __dict__/globals 等 namespace）。"""
    path = _identity_path(expr)
    if path is not None and path in aliases:
        return True
    if isinstance(expr, ast.Attribute):
        if expr.attr in _FUNCTION_IDENTITY_SLOTS:
            return True
        return _identity_receiver(expr.value, aliases)
    if isinstance(expr, ast.Subscript):
        return _identity_receiver(expr.value, aliases)
    if isinstance(expr, ast.Call):
        func = expr.func
        if (
            isinstance(func, ast.Name)
            and func.id in {"vars", "globals", "locals"}
            and expr.args
        ):
            return True
        if (
            isinstance(func, ast.Name)
            and func.id == "getattr"
            and len(expr.args) >= 2
            and isinstance(expr.args[1], ast.Constant)
            and expr.args[1].value in _FUNCTION_IDENTITY_SLOTS
        ):
            return True
    return False


def _identity_alias_closure(tree: ast.Module) -> set[str]:
    """函数身份 namespace/函数的可写 alias（含精确 tuple 解包位置），有界不动点。"""
    aliases: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = list(node.targets), node.value
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                targets, value = [node.target], node.value
            if value is None:
                continue
            pairs: list[tuple[ast.expr, ast.expr]] = []
            if (
                len(targets) == 1
                and isinstance(targets[0], (ast.Tuple, ast.List))
                and isinstance(value, (ast.Tuple, ast.List))
                and len(targets[0].elts) == len(value.elts)
                and not any(isinstance(item, ast.Starred) for item in targets[0].elts)
            ):
                pairs = list(zip(targets[0].elts, value.elts, strict=True))
            else:
                pairs = [(target, value) for target in targets]
            for target, source in pairs:
                path = _identity_path(target)
                if path is None or path in aliases:
                    continue
                if _identity_receiver(source, aliases):
                    aliases.add(path)
                    changed = True
    return aliases


def _identity_target_slot(target: ast.expr) -> str | None:
    """写/删目标自身的 identity slot（含 cell_contents 与 subscript slot receiver）。"""
    if isinstance(target, ast.Starred):
        return _identity_target_slot(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        for item in target.elts:
            slot = _identity_target_slot(item)
            if slot is not None:
                return slot
        return None
    node = target
    while True:
        if isinstance(node, ast.Attribute):
            if node.attr in _FUNCTION_IDENTITY_SLOTS:
                return node.attr
            node = node.value
            continue
        if isinstance(node, ast.Subscript):
            inner = node.value
            if isinstance(inner, ast.Attribute) and inner.attr in _FUNCTION_IDENTITY_SLOTS:
                return inner.attr
            if (
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Name)
                and inner.func.id in {"vars", "globals", "locals"}
            ):
                return f"{inner.func.id}()"
            node = inner
            continue
        return None


# --------------------------------------------------------------------------- #
# task-154 回修：函数/模块身份 namespace 的有界值来源
#   - plain data：literal dict/list/tuple/set、canonical json.loads raw data、
#     构造/selector/identity-forwarding helper 实参归因后的可证数据；
#   - identity：globals()/locals()/vars()/getattr(slot)/__globals__/__dict__、
#     函数/类/import 对象本身、它们的 alias、tuple/dict/field/selector 承载、
#     file-local helper/lambda 的实际实参归因返回值；
#   - 其它 = unknown（调用方必须 fail closed）。
# 只沿 AST 结构与 BindingInventory 事实求值，不按函数名/表达式 kwargs 白名单。
# --------------------------------------------------------------------------- #
_PROVENANCE_BUDGET = 32
_COPY_CONSTRUCTOR_NAMES = frozenset({"dict", "list", "set", "tuple", "frozenset"})
_NAMESPACE_BUILTIN_KINDS = frozenset({"globals", "locals", "vars", "getattr"})
_PURE_BUILTIN_CALLS = frozenset(
    {
        "sorted",
        "reversed",
        "enumerate",
        "zip",
        "range",
        "str",
        "int",
        "float",
        "len",
        "sum",
        "max",
        "min",
        "abs",
        "round",
    }
)

# canonical 纯数据 provider 构造：产生本地数据对象（如 hashlib digest），
# 不是 module/function identity namespace。其数据 mutator（digest.update）不改写
# 已审计源码身份；只按 canonical import 模块+成员识别，未知/伪装构造仍按 unknown。
_PROVENANCE_DATA_FACTORY_MEMBERS = {
    "hashlib": frozenset({"sha256", "sha1", "sha512", "md5", "blake2b", "new"}),
}


# task169 回修：builtin 调用/类型假设只能来自真实 canonical builtin identity。
# 不再仅凭 AST 里的 func.id 字符串；共享 BindingInventory 的 lexical/global/
# nonlocal/import 事件与 namespace mutation 共同决定该名字是否被遮蔽。
_BUILTIN_REBIND_NAMESPACES = frozenset(
    {"globals", "builtins", "builtins_dict", "locals", "vars", "sys.modules"}
)
# 可执行任意代码/改写 module globals 的 unproven 事实：exec/eval/compile 可在任意
# 函数内重绑 module builtin，star import 可注入未知名字，因此对整模块 builtin
# identity 都按 shadow；dynamic_import 只在自身 lexical 链内保守处理（真实 repo 的
# 无关 __import__ 不应误杀其它函数）。
_BUILTIN_GLOBAL_SHADOW_UNPROVEN = frozenset(
    {
        "dynamic_execution",
        "monkey_patched_builtin",
        "star_import_unknown_names",
    }
)
# conditional_binding_unresolved 也会出现在任意“名字有条件的普通方法调用”上（真实
# repo 大量 .get/.read/conn.execute），不能据此让所有 builtin 失效；只有被条件绑定
# 的 exec/eval/compile/__import__ 调用仍可能执行任意代码，按 detail 精确识别。
_CONDITIONAL_DYNAMIC_CALL_PREFIXES = (
    "exec(",
    "eval(",
    "compile(",
    "__import__(",
)


def _builtin_alias_is_sys_modules_builtins(expr: ast.expr) -> bool:
    """sys.modules['builtins']（任意 sys 别名）是 builtins module 的可写别名。"""
    return (
        isinstance(expr, ast.Subscript)
        and isinstance(expr.slice, ast.Constant)
        and expr.slice.value == "builtins"
        and isinstance(expr.value, ast.Attribute)
        and expr.value.attr == "modules"
    )


def _alias_target_paths(target: ast.expr) -> list[str]:
    """赋值/循环/推导式 target 上可能承载 namespace 别名的 Name/精确路径。"""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Attribute, ast.Subscript)):
        path = _identity_path(target)
        return [path] if path is not None else []
    if isinstance(target, ast.Starred):
        return _alias_target_paths(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        paths: list[str] = []
        for item in target.elts:
            paths.extend(_alias_target_paths(item))
        return paths
    return []


def _builtin_alias_base(base: str | None, aliases: set[str]) -> bool:
    """mutation.base 或其前缀是否落在 builtins 别名集合（含字段/下标承载路径）。"""
    if not base:
        return False
    if base in aliases:
        return True
    parts = base.split(".")
    for index in range(1, len(parts) + 1):
        prefix = ".".join(parts[:index])
        if prefix in aliases:
            return True
        root = prefix.split("[", 1)[0]
        if root in aliases:
            return True
    return False


def _builtins_alias_names(tree: ast.Module) -> set[str]:
    """有界语法 alias 闭包：哪些名字/路径可能持有 builtins 可变 namespace/mapping。

    覆盖 __builtins__ Load、import builtins / from builtins import ...、
    sys.modules['builtins']、file-local helper 返回/形参实参、next/iter、
    for/解包/推导式 target、容器承载与 alias 链；显式 copy（dict(...)、.copy()）
    不并入。只按 AST 结构传播，不执行代码；用于 builtin canonical shadow 与
    provenance identity 的保守种子（未知 alias 仍由各写 guard fail closed）。
    """
    aliases: set[str] = {"__builtins__"}
    functions: dict[
        str,
        list[tuple[int, ast.FunctionDef | ast.AsyncFunctionDef, set[str], list[ast.expr]]],
    ] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = {
                argument.arg
                for argument in (
                    node.args.posonlyargs + node.args.args + node.args.kwonlyargs
                )
            }
            if node.args.vararg is not None:
                params.add(node.args.vararg.arg)
            if node.args.kwarg is not None:
                params.add(node.args.kwarg.arg)
            returns = [
                item.value
                for item in _provenance_own_nodes(node)
                if isinstance(item, ast.Return) and item.value is not None
            ]
            functions.setdefault(node.name, []).append(
                (id(node), node, params, returns)
            )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "builtins":
                    aliases.add(alias.asname or "builtins")
        elif isinstance(node, ast.ImportFrom) and node.module == "builtins":
            for alias in node.names:
                if alias.name in {"__dict__", "builtins"}:
                    aliases.add(alias.asname or alias.name)
    lambdas: dict[str, ast.Lambda] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and isinstance(node.value, ast.Lambda):
                    lambdas[target.id] = node.value
    classes: dict[str, list[ast.ClassDef]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            classes.setdefault(node.name, []).append(node)
    yield_infos: dict[int, list[tuple[str, ast.expr]]] = {}
    generator_ids: set[int] = set()
    for infos in functions.values():
        for fid, node, _params, _returns in infos:
            yields: list[tuple[str, ast.expr]] = []
            has_yield = False
            for item in _provenance_own_nodes(node):
                if isinstance(item, ast.Yield):
                    has_yield = True
                    if item.value is not None:
                        yields.append(("yield", item.value))
                elif isinstance(item, ast.YieldFrom):
                    has_yield = True
                    yields.append(("yield_from", item.value))
            if has_yield:
                generator_ids.add(fid)
            yield_infos[fid] = yields
    iterators: set[str] = set()
    always: dict[int, bool] = {}
    depends: dict[int, bool] = {}

    def constant_str(expr: ast.expr | None) -> str | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        return None

    def lambda_params(lam: ast.Lambda) -> set[str]:
        params = {
            argument.arg
            for argument in (
                lam.args.posonlyargs + lam.args.args + lam.args.kwonlyargs
            )
        }
        if lam.args.vararg is not None:
            params.add(lam.args.vararg.arg)
        if lam.args.kwarg is not None:
            params.add(lam.args.kwarg.arg)
        return params

    def function_params(
        node: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> set[str]:
        params = {
            argument.arg
            for argument in (
                node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            )
        }
        if node.args.vararg is not None:
            params.add(node.args.vararg.arg)
        if node.args.kwarg is not None:
            params.add(node.args.kwarg.arg)
        return params

    def expr_alias(expr: ast.expr | None, alias_set: set[str], depth: int = 0) -> bool:
        if expr is None or depth > 12:
            return False
        if isinstance(expr, ast.Name):
            return expr.id in alias_set
        if isinstance(expr, ast.Attribute):
            path = _identity_path(expr)
            if path is not None and path in alias_set:
                return True
            return expr.attr == "__dict__" and expr_alias(
                expr.value, alias_set, depth + 1
            )
        if isinstance(expr, ast.Subscript):
            path = _identity_path(expr)
            if path is not None and path in alias_set:
                return True
            if _builtin_alias_is_sys_modules_builtins(expr):
                return True
            if constant_str(expr.slice) == "__builtins__":
                return True
            return expr_alias(expr.value, alias_set, depth + 1)
        if isinstance(expr, ast.Starred):
            return expr_alias(expr.value, alias_set, depth + 1)
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return any(expr_alias(item, alias_set, depth + 1) for item in expr.elts)
        if isinstance(expr, ast.Dict):
            return any(
                (key is not None and expr_alias(key, alias_set, depth + 1))
                or (value is not None and expr_alias(value, alias_set, depth + 1))
                for key, value in zip(expr.keys, expr.values, strict=False)
            )
        if isinstance(expr, ast.IfExp):
            return expr_alias(expr.body, alias_set, depth + 1) or expr_alias(
                expr.orelse, alias_set, depth + 1
            )
        if isinstance(expr, ast.BoolOp):
            return any(
                expr_alias(value, alias_set, depth + 1) for value in expr.values
            )
        if isinstance(expr, ast.NamedExpr):
            return expr_alias(expr.value, alias_set, depth + 1)
        if isinstance(expr, ast.Call):
            func = expr.func
            actuals = list(expr.args) + [
                keyword.value for keyword in expr.keywords
            ]
            if isinstance(func, ast.Name):
                if func.id in {"next", "iter"}:
                    return any(
                        expr_alias(argument, alias_set, depth + 1)
                        or expr_iter_alias(argument, alias_set, depth + 1)
                        for argument in actuals
                    )
                if func.id in {"getattr", "vars"}:
                    return bool(actuals) and expr_alias(
                        actuals[0], alias_set, depth + 1
                    )
                if func.id == "__import__":
                    return bool(actuals) and constant_str(actuals[0]) == "builtins"
                for fid, _node, _params, _returns in functions.get(func.id, ()):
                    if always.get(fid):
                        return True
                    if depends.get(fid) and any(
                        expr_alias(argument, alias_set, depth + 1)
                        for argument in actuals
                    ):
                        return True
                lam = lambdas.get(func.id)
                if lam is not None:
                    if expr_alias(lam.body, alias_set, depth + 1):
                        return True
                    params = lambda_params(lam)
                    if any(
                        expr_alias(argument, alias_set, depth + 1)
                        for argument in actuals
                    ) and expr_alias(lam.body, alias_set | params, depth + 1):
                        return True
                return False
            if isinstance(func, ast.Attribute):
                if (
                    func.attr == "import_module"
                    and actuals
                    and constant_str(actuals[0]) == "builtins"
                ):
                    return True
                for fid, _node, _params, _returns in functions.get(func.attr, ()):
                    if always.get(fid):
                        return True
                    if depends.get(fid) and any(
                        expr_alias(argument, alias_set, depth + 1)
                        for argument in actuals
                    ):
                        return True
                return False
            return False
        return False

    def expr_iter_function_alias(
        fid: int,
        params: set[str],
        returns: list[ast.expr],
        alias_set: set[str],
        actuals: list[ast.expr],
        depth: int,
    ) -> bool:
        """调用该函数后，迭代其返回值是否可能产出 builtins 别名。"""
        if depth > 12:
            return False
        if fid in generator_ids:
            yields = yield_infos.get(fid, ())
            if any(
                (
                    expr_iter_alias(value, alias_set, depth + 1)
                    if kind == "yield_from"
                    else False
                )
                or expr_alias(value, alias_set, depth + 1)
                for kind, value in yields
            ):
                return True
            if params and any(
                expr_alias(a, alias_set, depth + 1)
                or expr_iter_alias(a, alias_set, depth + 1)
                for a in actuals
            ):
                return any(
                    (
                        expr_iter_alias(value, alias_set | params, depth + 1)
                        if kind == "yield_from"
                        else False
                    )
                    or expr_alias(value, alias_set | params, depth + 1)
                    for kind, value in yields
                )
            return False
        if any(
            expr_iter_alias(r, alias_set, depth + 1)
            or (
                expr_alias(r, alias_set, depth + 1)
                and not isinstance(r, ast.GeneratorExp)
            )
            for r in returns
        ):
            return True
        if params and any(
            expr_alias(a, alias_set, depth + 1)
            or expr_iter_alias(a, alias_set, depth + 1)
            for a in actuals
        ):
            return any(
                expr_iter_alias(r, alias_set | params, depth + 1)
                or (
                    expr_alias(r, alias_set | params, depth + 1)
                    and not isinstance(r, ast.GeneratorExp)
                )
                for r in returns
            )
        return False

    def expr_iter_lambda_alias(
        lam: ast.Lambda,
        alias_set: set[str],
        actuals: list[ast.expr],
        depth: int,
    ) -> bool:
        if depth > 12:
            return False
        params = lambda_params(lam)
        body = lam.body
        if expr_iter_alias(body, alias_set, depth + 1):
            return True
        if isinstance(body, ast.GeneratorExp):
            if any(
                expr_alias(a, alias_set, depth + 1)
                or expr_iter_alias(a, alias_set, depth + 1)
                for a in actuals
            ):
                return expr_iter_alias(body, alias_set | params, depth + 1)
            return False
        if expr_alias(body, alias_set, depth + 1):
            return True
        if params and any(
            expr_alias(a, alias_set, depth + 1)
            or expr_iter_alias(a, alias_set, depth + 1)
            for a in actuals
        ):
            return expr_iter_alias(body, alias_set | params, depth + 1) or expr_alias(
                body, alias_set | params, depth + 1
            )
        return False

    def expr_iter_alias(
        expr: ast.expr | None, alias_set: set[str], depth: int = 0
    ) -> bool:
        """迭代 expr 是否可能产出 builtins 别名。

        generator/GeneratorExp 调用本身只是迭代器对象，不因此被宣称成 builtins 值；
        只在其被迭代的位置（for/next/iter/yield from）传播 yield 出的别名。容器仍按
        可能在元素中携带别名处理；未知 shape 返回 False，由 binding/写入 guard fail close。
        """
        if expr is None or depth > 12:
            return False
        if isinstance(expr, ast.Name):
            return expr.id in iterators or expr.id in alias_set
        if isinstance(expr, ast.GeneratorExp):
            return expr_alias(
                expr.elt, alias_set, depth + 1
            ) or expr_iter_alias(expr.elt, alias_set, depth + 1)
        if isinstance(expr, (ast.Yield, ast.YieldFrom)):
            return expr_iter_alias(
                expr.value, alias_set, depth + 1
            ) or expr_alias(expr.value, alias_set, depth + 1)
        if isinstance(expr, ast.Call):
            func = expr.func
            actuals = list(expr.args) + [keyword.value for keyword in expr.keywords]
            if isinstance(func, ast.Name):
                if func.id in {"next", "iter"}:
                    return any(
                        expr_alias(a, alias_set, depth + 1)
                        or expr_iter_alias(a, alias_set, depth + 1)
                        for a in actuals
                    )
                for fid, _node, params, returns in functions.get(func.id, ()):
                    if expr_iter_function_alias(
                        fid, params, returns, alias_set, actuals, depth
                    ):
                        return True
                lam = lambdas.get(func.id)
                if lam is not None:
                    return expr_iter_lambda_alias(lam, alias_set, actuals, depth)
                return False
            if isinstance(func, ast.Attribute):
                for fid, _node, params, returns in functions.get(func.attr, ()):
                    if expr_iter_function_alias(
                        fid, params, returns, alias_set, actuals, depth
                    ):
                        return True
                return False
            return False
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return any(
                expr_alias(item, alias_set, depth + 1)
                or expr_iter_alias(item, alias_set, depth + 1)
                for item in expr.elts
            )
        if isinstance(expr, ast.Dict):
            return any(
                value is not None
                and (
                    expr_alias(value, alias_set, depth + 1)
                    or expr_iter_alias(value, alias_set, depth + 1)
                )
                for value in expr.values
            )
        if isinstance(expr, ast.Starred):
            return expr_iter_alias(expr.value, alias_set, depth + 1)
        if isinstance(expr, ast.IfExp):
            return expr_iter_alias(
                expr.body, alias_set, depth + 1
            ) or expr_iter_alias(expr.orelse, alias_set, depth + 1)
        if isinstance(expr, ast.BoolOp):
            return any(
                expr_iter_alias(value, alias_set, depth + 1)
                for value in expr.values
            )
        if isinstance(expr, ast.NamedExpr):
            return expr_iter_alias(expr.value, alias_set, depth + 1)
        return False

    def expr_enter_alias(
        context_expr: ast.expr | None, alias_set: set[str], depth: int = 0
    ) -> bool:
        """with Ctx() as b 的 __enter__/__aenter__ 返回是否传播 builtins 别名。"""
        if depth > 8:
            return False
        if not isinstance(context_expr, ast.Call) or not isinstance(
            context_expr.func, ast.Name
        ):
            return False
        actuals = list(context_expr.args) + [
            keyword.value for keyword in context_expr.keywords
        ]
        for klass in classes.get(context_expr.func.id, ()):
            for member in klass.body:
                if not (
                    isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and member.name in {"__enter__", "__aenter__"}
                ):
                    continue
                if member.decorator_list:
                    continue
                params = function_params(member)
                returns = [
                    item.value
                    for item in _provenance_own_nodes(member)
                    if isinstance(item, ast.Return) and item.value is not None
                ]
                if any(
                    expr_alias(value, alias_set, depth + 1)
                    for value in returns
                ):
                    return True
                if params and any(
                    expr_alias(a, alias_set, depth + 1)
                    or expr_iter_alias(a, alias_set, depth + 1)
                    for a in actuals
                ) and any(
                    expr_alias(value, alias_set | params, depth + 1)
                    for value in returns
                ):
                    return True
        return False

    budget = 16
    changed = True
    while changed and budget:
        budget -= 1
        changed = False
        for _name, infos in functions.items():
            for fid, _node, params, returns in infos:
                new_always = fid not in generator_ids and any(
                    expr_alias(item, aliases) for item in returns
                )
                new_depends = fid not in generator_ids and (not new_always) and any(
                    expr_alias(item, aliases | params) for item in returns
                )
                if always.get(fid) != new_always or depends.get(fid) != new_depends:
                    always[fid] = new_always
                    depends[fid] = new_depends
                    changed = True
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target, source in _provenance_pairs(node):
                    alias_source = expr_alias(source, aliases)
                    iter_source = expr_iter_alias(source, aliases)
                    if not alias_source and not iter_source:
                        continue
                    for path in _alias_target_paths(target):
                        if alias_source and path not in aliases:
                            aliases.add(path)
                            changed = True
                        if iter_source and path not in iterators:
                            iterators.add(path)
                            changed = True
                alias_value = expr_alias(node.value, aliases)
                iter_value = expr_iter_alias(node.value, aliases)
                if alias_value or iter_value:
                    for target in node.targets:
                        for path in _alias_target_paths(target):
                            if alias_value and path not in aliases:
                                aliases.add(path)
                                changed = True
                            if iter_value and path not in iterators:
                                iterators.add(path)
                                changed = True
            elif (
                isinstance(node, (ast.AnnAssign, ast.NamedExpr))
                and node.value is not None
            ):
                for target, source in _provenance_pairs(node):
                    alias_source = expr_alias(source, aliases)
                    iter_source = expr_iter_alias(source, aliases)
                    if not alias_source and not iter_source:
                        continue
                    for path in _alias_target_paths(target):
                        if alias_source and path not in aliases:
                            aliases.add(path)
                            changed = True
                        if iter_source and path not in iterators:
                            iterators.add(path)
                            changed = True
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                if expr_alias(node.iter, aliases) or expr_iter_alias(
                    node.iter, aliases
                ):
                    for path in _alias_target_paths(node.target):
                        if path not in aliases:
                            aliases.add(path)
                            changed = True
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is None:
                        continue
                    if not (
                        expr_alias(item.context_expr, aliases)
                        or expr_enter_alias(item.context_expr, aliases)
                    ):
                        continue
                    for path in _alias_target_paths(item.optional_vars):
                        if path not in aliases:
                            aliases.add(path)
                            changed = True
            if isinstance(node, ast.Call):
                actuals = list(node.args) + [
                    keyword.value for keyword in node.keywords
                ]
                alias_actuals = any(
                    expr_alias(argument, aliases) for argument in actuals
                )
                iter_actuals = any(
                    expr_iter_alias(argument, aliases) for argument in actuals
                )
                if not alias_actuals and not iter_actuals:
                    continue
                callee = node.func
                if isinstance(callee, ast.Name):
                    name = callee.id
                    skip_first = False
                elif isinstance(callee, ast.Attribute):
                    name = callee.attr
                    skip_first = True
                else:
                    continue
                for _fid, function, params, _returns in functions.get(name, ()):
                    mapping = _call_argument_bindings(
                        function, node, skip_first=skip_first
                    )
                    pending_alias = (
                        set(params)
                        if mapping is None and alias_actuals
                        else {
                            param
                            for param, actual in mapping.items()
                            if expr_alias(actual, aliases)
                        }
                        if mapping is not None
                        else set()
                    )
                    pending_iter = (
                        set(params)
                        if mapping is None and iter_actuals
                        else {
                            param
                            for param, actual in mapping.items()
                            if expr_iter_alias(actual, aliases)
                        }
                        if mapping is not None
                        else set()
                    )
                    for param in pending_alias:
                        if param not in aliases:
                            aliases.add(param)
                            changed = True
                    for param in pending_iter:
                        if param not in iterators:
                            iterators.add(param)
                            changed = True
                lam = lambdas.get(name)
                if lam is not None:
                    for param in lambda_params(lam):
                        if alias_actuals and param not in aliases:
                            aliases.add(param)
                            changed = True
                        if iter_actuals and param not in iterators:
                            iterators.add(param)
                            changed = True
    return aliases


class _BuiltinIdentity:
    """Per-_Scope canonical builtin identity facts（共享 BindingInventory）。

    一个 builtin 名在调用点可证 canonical，当且仅当它在真实 Python lexical 查找链
    （function/lambda/comprehension 跳过 class body）上没有任何 binding/import/
    global/nonlocal/delete 事件，且没有可能重绑它的 namespace mutation（globals/
    builtins/locals/vars/sys.modules 写或 shadowed setattr）。只看共享 inventory，不
    增补第二套 builtin 名字白名单；cache 按 (name, lexical scope_id) 且只属于本
    _Scope snapshot。
    """

    def __init__(self, scope: _Scope) -> None:
        self._init(scope.tree, scope.inventory)

    @classmethod
    def from_tree(cls, tree: ast.Module) -> _BuiltinIdentity:
        instance = cls.__new__(cls)
        instance._init(tree, BindingInventory(tree))
        return instance

    def _init(self, tree: ast.Module, inventory: BindingInventory) -> None:
        self.inventory = inventory
        self.parents = _parents(tree)
        self._scope_nodes = {
            id(item.node): item for item in self.inventory.scopes()
        }
        self._cache: dict[tuple[str, str], bool] = {}
        rebind_mutations = []
        for mutation in self.inventory.mutations():
            if (
                mutation.namespace in _BUILTIN_REBIND_NAMESPACES
                or mutation.affected_scope_id is not None
                or mutation.unproven == "setattr_shadowed"
            ):
                rebind_mutations.append(mutation)
        self._rebind_mutations = tuple(rebind_mutations)
        unproven = self.inventory.unproven()
        self._global_shadow_unproven = any(
            item.reason in _BUILTIN_GLOBAL_SHADOW_UNPROVEN
            or (
                item.reason == "conditional_binding_unresolved"
                and isinstance(item.detail, str)
                and item.detail.startswith(_CONDITIONAL_DYNAMIC_CALL_PREFIXES)
            )
            for item in unproven
        )
        self._dynamic_import_scopes = {
            item.scope_id for item in unproven if item.reason == "dynamic_import"
        }
        # task170 回修：`__builtins__` 是真正的 builtin 查找映射/模块槽位，不能只查
        # queried builtin name。任何 binding/import/delete/global/nonlocal/条件声明，
        # 或对 `__builtins__` 槽位的写/删，都可能替换整个 builtin 映射；无法可信映射
        # 来源时 bounded deny。`from builtins import __dict__` 暴露真实可变 builtins
        # mapping，同样按全局 shadow 处理。
        self._builtins_global_shadow = False
        self._builtins_shadow_scopes: set[str] = set()
        module_scope_id = self.inventory.module_scope_id
        for event in self.inventory.bindings("__builtins__"):
            if event.kind == "global" or event.scope_id == module_scope_id:
                self._builtins_global_shadow = True
                continue
            self._builtins_shadow_scopes.add(event.scope_id)
            self._builtins_shadow_scopes.add(event.syntactic_scope_id)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.module != "builtins":
                continue
            if any(alias.name == "__dict__" for alias in node.names):
                self._builtins_global_shadow = True
        for mutation in self.inventory.mutations():
            if mutation.name != "__builtins__":
                continue
            if mutation.namespace in {
                "globals",
                "builtins",
                "builtins_dict",
                "sys.modules",
                "module_mapping",
                "module_dict",
                "module_attribute",
                "builtins_module",
            } or mutation.affected_scope_id == module_scope_id:
                self._builtins_global_shadow = True
            elif mutation.namespace in {"local_attribute", "local_mapping"}:
                self._builtins_shadow_scopes.add(mutation.scope_id)
                if mutation.affected_scope_id is not None:
                    self._builtins_shadow_scopes.add(mutation.affected_scope_id)
            else:
                # dynamic/object/unknown receiver：无法证明只影响局部对象。
                self._builtins_global_shadow = True
        # task-171 回修：__builtins__ 经 helper 返回、next(iter(...))、for target、
        # tuple 解包、sys.modules['builtins']、容器/字段承载与 alias 链得到可变
        # namespace 别名时，对别名的 member/item 写就是在改共享 builtins mapping。
        # 只按 AST 语法 alias 闭包识别 receiver；若写入名字具体则 shadow 该 builtin，
        # 名字未知（动态 key/update 无字面量）则全局 shadow；写入非 builtin 名不扩权。
        self.builtin_aliases = _builtins_alias_names(tree)
        self._shadowed_global_names: set[str] = set()
        for mutation in self.inventory.mutations():
            base = mutation.base or ""
            if not _builtin_alias_base(base, self.builtin_aliases):
                continue
            if mutation.name is None or mutation.name in {"__builtins__", "__dict__"}:
                self._builtins_global_shadow = True
            else:
                self._shadowed_global_names.add(mutation.name)

    def _lexical_scope_id(self, node: ast.AST | None) -> str:
        current = self.parents.get(id(node)) if node is not None else None
        while current is not None:
            item = self._scope_nodes.get(id(current))
            if item is not None:
                return item.scope_id
            current = self.parents.get(id(current))
        return self.inventory.module_scope_id

    def _lexical_chain(self, scope_id: str) -> list[str]:
        chain: list[str] = []
        seen: set[str] = set()
        current: str | None = scope_id
        while current is not None and current not in seen:
            seen.add(current)
            chain.append(current)
            item = self.inventory.scope(current)
            parent = item.parent_id
            if parent is not None:
                parent_item = self.inventory.scope(parent)
                if item.kind in {"function", "lambda", "comprehension"} and (
                    parent_item.kind == "class"
                ):
                    parent = parent_item.parent_id
            current = parent
        return chain

    def shadowed(self, name: str, node: ast.AST | None) -> bool:
        scope_id = self._lexical_scope_id(node)
        key = (name, scope_id)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        result = self._compute_shadowed(name, scope_id)
        self._cache[key] = result
        return result

    def canonical(self, name: str, node: ast.AST | None) -> bool:
        return not self.shadowed(name, node)

    def _compute_shadowed(self, name: str, scope_id: str) -> bool:
        if (
            self._global_shadow_unproven
            or self._builtins_global_shadow
            or name in self._shadowed_global_names
        ):
            return True
        chain = self._lexical_chain(scope_id)
        chain_set = set(chain)
        for current in chain:
            if current in self._builtins_shadow_scopes:
                return True
            if self.inventory.bindings(name, current):
                return True
            if current in self._dynamic_import_scopes:
                return True
        for mutation in self._rebind_mutations:
            if mutation.name not in {None, name}:
                continue
            if mutation.unproven == "setattr_shadowed":
                # shadowed setattr 可以是任意 callable；不能证明它不重绑 builtin。
                return True
            if mutation.namespace in {"globals", "builtins", "builtins_dict"}:
                return True
            if mutation.namespace in {"locals", "vars"} and (
                mutation.scope_id in chain_set
            ):
                return True
            if mutation.namespace == "sys.modules":
                return True
            if (
                mutation.affected_scope_id is not None
                and mutation.affected_scope_id in chain_set
            ):
                return True
        return False


def _builtin_identity(scope: _Scope) -> _BuiltinIdentity:
    facts = scope.builtin_identity
    if facts is None:
        facts = _BuiltinIdentity(scope)
        scope.builtin_identity = facts
    return facts


def _provenance_builtin_canonical(
    ctx: _ProvenanceContext, name: str, node: ast.AST
) -> bool:
    facts = ctx.builtin_identity
    return facts is not None and facts.canonical(name, node)


@dataclass
class _ProvenanceContext:
    tree: ast.Module
    imports: dict[str, _Import]
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef]
    classes: dict[str, ast.ClassDef]
    consts: dict[str, object]
    helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | None]
    lambdas: dict[str, ast.Lambda | None]
    builtin_kinds: dict[str, str]
    json_modules: set[str]
    json_loaders: set[str]
    identity_names: set[str]
    data_factory_locals: dict[str, tuple[str, str]] = field(default_factory=dict)
    builtin_identity: _BuiltinIdentity | None = None
    identity_paths: set[str] = field(default_factory=set)
    plain_paths: set[str] = field(default_factory=set)
    copy_paths: set[str] = field(default_factory=set)
    scope: _Scope | None = None
    comp_target_facts: object | None = None


_COMP_TARGET_FACTS_BUILDING = object()


def _provenance_comp_facts(ctx: _ProvenanceContext):
    """comprehension Attribute/Subscript target 的 scope-aware 字段/来源判据。

    仅在需要 positive plain/caller-local 字段授权时懒构建 _LocalObjectFacts；与
    _LocalObjectFacts._plain_context 共享同一实例避免递归，构建中重入则 fail closed。
    """
    if ctx.comp_target_facts is not None:
        if ctx.comp_target_facts is _COMP_TARGET_FACTS_BUILDING:
            return None
        return ctx.comp_target_facts
    if ctx.scope is None:
        return None
    ctx.comp_target_facts = _COMP_TARGET_FACTS_BUILDING
    try:
        imported = _ImportedMemberFacts(
            ctx.scope.tree, ctx.scope.imports, ctx.builtin_identity
        )
        facts = _LocalObjectFacts(ctx.scope, imported)
    finally:
        if ctx.comp_target_facts is _COMP_TARGET_FACTS_BUILDING:
            ctx.comp_target_facts = None
    ctx.comp_target_facts = facts
    return facts


def _provenance_own_nodes(root: ast.AST):
    """该函数/lambda 自身作用域的节点（不下降嵌套 def/class/lambda）。"""
    stack: list[ast.AST] = [root]
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
            ):
                continue
            stack.append(child)


def _provenance_callables(
    tree: ast.Module,
) -> tuple[
    dict[str, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | None],
    dict[str, ast.Lambda | None],
]:
    helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | None] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            helpers[node.name] = None if node.name in helpers else node
    lambdas: dict[str, ast.Lambda | None] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and isinstance(node.value, ast.Lambda):
                lambdas[target.id] = None if target.id in lambdas else node.value
    return helpers, lambdas


def _provenance_builtin_kinds(
    tree: ast.Module, imports: dict[str, _Import]
) -> dict[str, str]:
    """namespace builtin（globals/locals/vars/getattr）的名字 alias（literal import / Name 链）。"""
    kinds: dict[str, str] = {}
    defined = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    for name in _NAMESPACE_BUILTIN_KINDS:
        entry = imports.get(name)
        if name in defined:
            continue
        if entry is not None and not (entry.module == "builtins" and entry.name == name):
            continue
        kinds[name] = name
    builtins_refs = {
        local
        for local, entry in imports.items()
        if entry.module == "builtins" and entry.name is None
    }
    budget = _PROVENANCE_BUDGET
    changed = True
    while changed and budget:
        budget -= 1
        changed = False
        for node in ast.walk(tree):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = list(node.targets), node.value
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                targets, value = [node.target], node.value
            if value is None:
                continue
            kind: str | None = None
            if isinstance(value, ast.Name) and value.id in kinds:
                kind = kinds[value.id]
            elif (
                isinstance(value, ast.Attribute)
                and value.attr in _NAMESPACE_BUILTIN_KINDS
                and isinstance(value.value, ast.Name)
                and (value.value.id in builtins_refs or value.value.id in kinds)
            ):
                kind = value.attr
            if kind is None:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in kinds:
                    kinds[target.id] = kind
                    changed = True
    return kinds


def _provenance_context(scope: _Scope) -> _ProvenanceContext:
    helpers, lambdas = _provenance_callables(scope.tree)
    json_modules: set[str] = set()
    json_loaders: set[str] = set()
    for local, entry in scope.imports.items():
        if entry.module != "json" or entry.name not in (None, "loads", "load"):
            continue
        imported_name = entry.name if entry.name is not None else "json"
        if not _module_import_event(scope, local, "json", imported_name):
            continue
        if entry.name is None:
            json_modules.add(local)
        else:
            json_loaders.add(local)
    data_factory_locals: dict[str, tuple[str, str]] = {}
    for local, entry in scope.imports.items():
        factory_members = _PROVENANCE_DATA_FACTORY_MEMBERS.get(entry.module)
        if factory_members is None:
            continue
        imported_name = entry.name if entry.name is not None else entry.module
        if not _module_import_event(scope, local, entry.module, imported_name):
            continue
        if entry.name is None:
            data_factory_locals[local] = (entry.module, "")
        elif entry.name in factory_members:
            data_factory_locals[local] = (entry.module, entry.name)
    builtin_identity = _builtin_identity(scope)
    return _ProvenanceContext(
        tree=scope.tree,
        imports=scope.imports,
        functions=dict(scope.functions),
        classes=dict(scope.classes),
        consts=dict(scope.consts),
        helpers=helpers,
        lambdas=lambdas,
        builtin_kinds=_provenance_builtin_kinds(scope.tree, scope.imports),
        json_modules=json_modules,
        json_loaders=json_loaders,
        identity_names=set(scope.functions) | set(scope.classes) | set(scope.imports),
        data_factory_locals=data_factory_locals,
        builtin_identity=builtin_identity,
        identity_paths=set(builtin_identity.builtin_aliases),
        scope=scope,
    )


def _provenance_helper_env(
    helper: ast.FunctionDef | ast.AsyncFunctionDef,
    call: ast.Call,
    *,
    skip_first: bool = False,
) -> tuple[dict[str, ast.expr | None], list[ast.Return]] | None:
    """file-local helper 的形参 -> 实际实参 source + 本地单值赋值环境。"""
    if helper.args.vararg is not None or helper.args.kwarg is not None:
        return None
    mapping = _call_argument_bindings(helper, call, skip_first=skip_first)
    if mapping is None:
        return None
    params = [argument.arg for argument in helper.args.posonlyargs + helper.args.args]
    if skip_first:
        params = params[1:]
    params += [argument.arg for argument in helper.args.kwonlyargs]
    env: dict[str, ast.expr | None] = {name: mapping.get(name) for name in params}
    if any(value is None for value in env.values()):
        return None
    assignments: dict[str, list[ast.expr]] = {}
    for node in _provenance_own_nodes(helper):
        if isinstance(node, ast.Assign):
            targets, value = list(node.targets), node.value
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                assignments.setdefault(target.id, []).append(value)
    for name, values in assignments.items():
        # body 内重绑：唯一赋值就是该名字的值来源，多次赋值即 lost provenance。
        env[name] = values[0] if len(values) == 1 else None
    returns = [node for node in _provenance_own_nodes(helper) if isinstance(node, ast.Return)]
    if not returns:
        return None
    return env, returns


def _provenance_helper_identity(
    helper: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
    call: ast.Call,
    ctx: _ProvenanceContext,
    depth: int,
) -> bool:
    if depth > 6:
        return True
    if isinstance(helper, ast.Lambda):
        mapping = _call_argument_bindings(helper, call)
        if mapping is None:
            return True
        return _provenance_identity(helper.body, ctx, mapping, depth + 1)
    bound = _provenance_helper_env(helper, call)
    if bound is None:
        return True
    env, returns = bound
    return any(
        _provenance_identity(item.value, ctx, env, depth + 1)
        for item in returns
        if item.value is not None
    )


def _provenance_helper_plain(
    helper: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
    call: ast.Call,
    ctx: _ProvenanceContext,
    depth: int,
) -> bool:
    if depth > 6:
        return False
    if isinstance(helper, ast.Lambda):
        mapping = _call_argument_bindings(helper, call)
        if mapping is None:
            return False
        return _provenance_plain(helper.body, ctx, mapping, depth + 1)
    bound = _provenance_helper_env(helper, call)
    if bound is None:
        return False
    env, returns = bound
    return all(
        _provenance_plain(item.value, ctx, env, depth + 1)
        for item in returns
        if item.value is not None
    )


# --------------------------------------------------------------------------- #
# task-174 回修：json.loads/json.load 的有界来源证明（共享 helper）
#   - loader identity 仍来自 canonical json import event；Name alias 与
#     Attribute (json.loads/load) 共用同一规则，env 里被形参/局部遮蔽的 loader 名
#     不借用外层 import；
#   - 位置参数必须有来源证据：loads 的 JSON 文本是 strict plain data；load 的文件
#     对象只接受 canonical 未被遮蔽的 open(<plain>, mode=只读...)，任意 file-like/
#     变量/底层来源都不无条件 plain；
#   - 关键字只允许已证明的 hooks / cls=None / strict 字面 bool/None；**mapping 仅
#     literal string-key/value dict 且逐项满足同一规则；未知/重复/别名/None mapping
#     一律拒绝；
#   - hooks：literal None 等价默认；一元 lambda / 本地 helper 的 return 在参数=JSON
#     基础数据/容器的 env 下全部 strict plain（显式 Return、无 mutator/控制流、深度
#     有界）；canonical builtin 数据构造器按真实 builtin identity；pathlib/模块/
#     imported class/unknown alias/factory call 一律 bounded Unsupported。
# --------------------------------------------------------------------------- #
_JSON_LOADER_KINDS = frozenset({"loads", "load"})
_JSON_HOOK_KEYWORDS = frozenset(
    {"object_hook", "object_pairs_hook", "parse_float", "parse_int", "parse_constant"}
)
_JSON_ACCEPTED_KEYWORDS = _JSON_HOOK_KEYWORDS | {"cls", "strict"}
_JSON_CALLBACK_BUILTINS = _COPY_CONSTRUCTOR_NAMES | frozenset(
    {"str", "int", "float", "sorted", "len", "sum", "max", "min", "abs", "round"}
)
_JSON_ITERATOR_BUILTINS = frozenset({"reversed", "enumerate", "zip", "range"})
_JSON_ANNOTATION_BUILTINS = frozenset(
    {
        "object",
        "dict",
        "list",
        "tuple",
        "set",
        "frozenset",
        "str",
        "int",
        "float",
        "bool",
        "bytes",
        "bytearray",
    }
)
_JSON_OPEN_KEYWORDS = frozenset(
    {"mode", "buffering", "encoding", "errors", "newline", "closefd"}
)
_JSON_READONLY_MODE_CHARS = frozenset({"r", "b", "t"})


def _json_callback_param_expr() -> ast.expr:
    """回调实参是 JSON 语法产出的基础数据/容器；用 plain 容器字面量作静态占位。"""
    return ast.Tuple(elts=[], ctx=ast.Load())


class _JsonClosureEnv(dict):
    """JSON callback lexical env: strict=True only accepts resolved bindings."""

    def __init__(
        self,
        *args,
        strict: bool = False,
        callback_depth: int | None = None,
        validated: object = None,
        owners: object = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.strict = strict
        self.callback_depth = callback_depth
        self.validated = set(validated or ())
        self.owners = dict(owners or {})


def _json_env_strict(env: dict[str, ast.expr | None] | None) -> bool:
    return bool(getattr(env, "strict", False))


def _json_env_callback_depth(env: dict[str, ast.expr | None] | None) -> int | None:
    depth = getattr(env, "callback_depth", None)
    return depth if isinstance(depth, int) else None


def _json_env_copy(
    env: dict[str, ast.expr | None] | None,
) -> dict[str, ast.expr | None]:
    if env is None:
        return _JsonClosureEnv(strict=False)
    if isinstance(env, _JsonClosureEnv):
        return _JsonClosureEnv(
            env,
            strict=env.strict,
            callback_depth=env.callback_depth,
            validated=env.validated,
            owners=env.owners,
        )
    return _JsonClosureEnv(env, strict=False)


def _json_env_with(
    env: dict[str, ast.expr | None] | None,
    name: str,
    value: ast.expr | None,
) -> dict[str, ast.expr | None]:
    result = _json_env_copy(env)
    result[name] = value
    return result


_JSON_CLOSURE_NAME_BUDGET = 40
_JSON_CLOSURE_ALIAS_BUDGET = 24
_JSON_REBIND_NAMESPACES = frozenset(
    {"globals", "builtins", "builtins_dict", "locals", "vars", "sys.modules"}
)
_JSON_GLOBAL_REBIND_NAMESPACES = frozenset(
    {"globals", "builtins", "builtins_dict", "sys.modules"}
)


def _json_pos(node: ast.AST | None) -> tuple[int, int] | None:
    line = getattr(node, "lineno", None)
    column = getattr(node, "col_offset", None)
    if isinstance(line, int) and isinstance(column, int):
        return (line, column)
    return None


def _json_event_before(event, deadline: tuple[int, int]) -> bool:
    return (event.line, event.column) < deadline


def _json_scope_declarations(node: ast.AST) -> set[str]:
    """global/nonlocal declarations declared inside one function scope."""
    names: set[str] = set()
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return names
    stack: list[ast.stmt] = list(node.body)
    while stack:
        item = stack.pop()
        if isinstance(
            item,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef),
        ):
            continue
        if isinstance(item, (ast.Global, ast.Nonlocal)):
            names.update(item.names)
            continue
        for child in ast.iter_child_nodes(item):
            if isinstance(child, ast.stmt):
                stack.append(child)
    return names


def _json_callback_occurrences(
    callback: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
) -> tuple[set[str], dict[str, list[tuple[int, int] | None]]]:
    """Loaded Names in callback defaults/body; defaults evaluated at def time."""
    if isinstance(callback, ast.Lambda):
        defaults = [
            *callback.args.defaults,
            *(item for item in callback.args.kw_defaults if item is not None),
        ]
        roots: list[ast.AST] = [callback.body]
    else:
        defaults = [
            *callback.args.defaults,
            *(item for item in callback.args.kw_defaults if item is not None),
        ]
        roots = list(callback.body)
    default_names: set[str] = set()
    loaded: dict[str, list[tuple[int, int] | None]] = {}
    for root in defaults:
        for item in ast.walk(root):
            if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load):
                default_names.add(item.id)
                loaded.setdefault(item.id, []).append(_json_pos(item))
    for root in roots:
        for item in ast.walk(root):
            if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load):
                loaded.setdefault(item.id, []).append(_json_pos(item))
    return default_names, loaded


def _json_names_in(expr: ast.AST, *, skip_scopes: bool = False) -> set[str]:
    names: set[str] = set()
    stack: list[ast.AST] = [expr]
    while stack:
        item = stack.pop()
        if skip_scopes and isinstance(
            item, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            continue
        if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load):
            names.add(item.id)
            continue
        stack.extend(ast.iter_child_nodes(item))
    return names


def _json_component_add(component: set[str], names: set[str]) -> bool:
    added = False
    for name in names:
        if name not in component:
            component.add(name)
            added = True
    return added


def _json_name_component(tree: ast.Module, seed: str) -> set[str] | None:
    """Bounded maybe-alias closure for one definition-chain name."""
    component: set[str] = {seed}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = list(node.targets), node.value
            elif (
                isinstance(node, (ast.AnnAssign, ast.NamedExpr, ast.AugAssign))
                and node.value is not None
            ):
                targets, value = [node.target], node.value
            if value is not None:
                value_names = _json_names_in(value, skip_scopes=True)
                target_names = {
                    item.id
                    for target in targets
                    for item in ast.walk(target)
                    if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)
                }
                if value_names & component:
                    changed = _json_component_add(component, target_names) or changed
                if target_names & component and isinstance(value, ast.Name):
                    changed = _json_component_add(component, {value.id}) or changed
                if (
                    len(targets) == 1
                    and isinstance(targets[0], (ast.Tuple, ast.List))
                    and isinstance(value, (ast.Tuple, ast.List))
                    and len(targets[0].elts) == len(value.elts)
                ):
                    for target_item, value_item in zip(
                        targets[0].elts, value.elts, strict=True
                    ):
                        if isinstance(target_item, ast.Name) and isinstance(
                            value_item, ast.Name
                        ) and (
                            target_item.id in component or value_item.id in component
                        ):
                            changed = _json_component_add(
                                component, {target_item.id, value_item.id}
                            ) or changed
            if (
                isinstance(node, (ast.For, ast.AsyncFor))
                and _json_names_in(node.iter, skip_scopes=True) & component
            ):
                target_names = {
                    item.id
                    for item in ast.walk(node.target)
                    if isinstance(item, ast.Name)
                    and isinstance(item.ctx, ast.Store)
                }
                changed = _json_component_add(component, target_names) or changed
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                for generator in node.generators:
                    if _json_names_in(generator.iter, skip_scopes=True) & component:
                        target_names = {
                            item.id
                            for item in ast.walk(generator.target)
                            if isinstance(item, ast.Name)
                            and isinstance(item.ctx, ast.Store)
                        }
                        changed = _json_component_add(component, target_names) or changed
            if len(component) > _JSON_CLOSURE_ALIAS_BUDGET:
                return None
    return component


def _json_closure_rebind_mutation(inventory, chain: list[str], component: set[str]) -> bool:
    """Globals/builtins/locals/vars/sys.modules rewrites may change name bindings."""
    chain_set = set(chain)
    for mutation in inventory.mutations():
        namespace = mutation.namespace
        if namespace not in _JSON_REBIND_NAMESPACES:
            continue
        if mutation.name is not None and mutation.name not in component:
            continue
        if namespace in _JSON_GLOBAL_REBIND_NAMESPACES:
            return True
        affected = mutation.affected_scope_id or mutation.scope_id
        if affected in chain_set or mutation.scope_id in chain_set:
            return True
    return False


def _json_closure_base_mutation(inventory, component: set[str]) -> bool:
    """Any direct receiver/base mutation that may touch a component value."""
    for mutation in inventory.mutations():
        base = mutation.base or ""
        root = base.split(".", 1)[0].split("[", 1)[0].split("(", 1)[0]
        if root and root in component:
            return True
    return False


def _json_expr_has_component(expr: ast.AST, component: set[str]) -> bool:
    return bool(_json_names_in(expr, skip_scopes=True) & component)


def _json_component_escapes(
    tree: ast.Module,
    component: set[str],
    callback_node: ast.AST,
) -> bool:
    """Mutable captured value escaping into calls/returns/other arrays is Unsupported."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            arguments = list(node.args) + [keyword.value for keyword in node.keywords]
            if any(_json_expr_has_component(arg, component) for arg in arguments):
                return True
        elif (
            isinstance(node, (ast.Return, ast.Yield, ast.YieldFrom))
            and node.value is not None
            and _json_expr_has_component(node.value, component)
        ):
            return True
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = (
                list(node.targets)
                if isinstance(node, ast.Assign)
                else [node.target]
            )
            if (
                node.value is not None
                and _json_expr_has_component(node.value, component)
                and any(not isinstance(target, ast.Name) for target in targets)
            ):
                return True
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if _json_expr_has_component(item.context_expr, component):
                    return True
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            if node is callback_node:
                continue
            defaults = [
                *node.args.defaults,
                *(item for item in node.args.kw_defaults if item is not None),
            ]
            if any(_json_expr_has_component(item, component) for item in defaults):
                return True
    return False


def _json_value_mutable(expr: ast.expr | None, env, seen=None, depth: int = 0) -> bool:
    """Conservative: does the resolved value possibly hold a mutable object?"""
    if expr is None or depth > 6:
        return True
    if isinstance(expr, ast.Constant):
        return False
    if isinstance(expr, ast.JoinedStr):
        return False
    if isinstance(expr, ast.Name):
        if env is not None and expr.id in env:
            actual = env[expr.id]
            if actual is None:
                return True
            if seen is not None and expr.id in seen:
                return True
            next_seen = set(seen) if seen is not None else set()
            next_seen.add(expr.id)
            return _json_value_mutable(actual, env, next_seen, depth + 1)
        return True
    if isinstance(
        expr,
        (
            ast.List,
            ast.Dict,
            ast.Set,
            ast.ListComp,
            ast.SetComp,
            ast.DictComp,
            ast.GeneratorExp,
        ),
    ):
        return True
    if isinstance(expr, ast.Tuple):
        return any(_json_value_mutable(item, env, seen, depth + 1) for item in expr.elts)
    if isinstance(expr, ast.Starred):
        return _json_value_mutable(expr.value, env, seen, depth + 1)
    if isinstance(expr, ast.IfExp):
        return _json_value_mutable(expr.body, env, seen, depth + 1) or _json_value_mutable(
            expr.orelse, env, seen, depth + 1
        )
    if isinstance(expr, ast.BoolOp):
        return any(
            _json_value_mutable(value, env, seen, depth + 1) for value in expr.values
        )
    if isinstance(expr, ast.BinOp):
        return _json_value_mutable(expr.left, env, seen, depth + 1) or _json_value_mutable(
            expr.right, env, seen, depth + 1
        )
    if isinstance(expr, ast.UnaryOp):
        return _json_value_mutable(expr.operand, env, seen, depth + 1)
    if isinstance(expr, ast.Compare):
        return False
    if isinstance(expr, ast.Call):
        func = expr.func
        if isinstance(func, ast.Name):
            if func.id in {"sorted", "list", "dict", "set", "bytearray"}:
                return True
            if func.id in {"str", "int", "float", "bool", "len", "sum", "abs", "round"}:
                return any(
                    _json_value_mutable(item, env, seen, depth + 1)
                    for item in [
                        *expr.args,
                        *(keyword.value for keyword in expr.keywords),
                    ]
                )
            if func.id in {"tuple", "frozenset", "max", "min"}:
                return any(
                    _json_value_mutable(item, env, seen, depth + 1)
                    for item in [
                        *expr.args,
                        *(keyword.value for keyword in expr.keywords),
                    ]
                )
        return True
    if isinstance(expr, (ast.Attribute, ast.Subscript)):
        return True
    return True


def _json_resolve_closure_name(
    name: str,
    chain: list[str],
    inventory,
    ctx: _ProvenanceContext,
) -> tuple[str, ast.expr | None, object | None]:
    """Resolve one free name along the real definition lexical chain."""
    for scope_id in chain:
        scope = inventory.scope(scope_id)
        declarations = _json_scope_declarations(scope.node)
        if declarations and name in declarations and scope_id != inventory.module_scope_id:
            return ("reject", None, None)
        events = inventory.bindings(name, scope_id)
        if not events:
            continue
        if len(events) != 1:
            return ("reject", None, None)
        event = events[0]
        if (
            event.unproven
            or event.conditional
            or event.escape in {"global", "nonlocal"}
            or event.kind in {"global", "nonlocal"}
        ):
            return ("reject", None, event)
        if not event.value_binding:
            return ("reject", None, event)
        if event.kind in {"import", "import_from"}:
            if (
                name in ctx.json_modules
                and event.kind == "import"
                and event.import_source == "json"
                and event.imported_name is None
            ) or (
                name in ctx.json_loaders
                and event.kind == "import_from"
                and event.import_source == "json"
                and event.imported_name in _JSON_LOADER_KINDS
            ):
                return ("import_ok", None, event)
            return ("reject", None, event)
        if (
            event.kind not in {"assign", "ann_assign"}
            or event.value_node is None
            or not event.simple_target
        ):
            return ("reject", None, event)
        return ("expr", event.value_node, event)
    return ("unbound", None, None)


def _json_closed_literal(expr: ast.expr | None, depth: int = 0) -> bool:
    """same-owner param 的实参只接受 definition-independent 的 plain literal；
    caller/unknown call alias、模块对象、可变容器别名都 fail close。"""
    if expr is None or depth > 6:
        return False
    if isinstance(expr, ast.Constant):
        return True
    if (
        isinstance(expr, ast.UnaryOp)
        and isinstance(expr.op, (ast.USub, ast.UAdd))
        and isinstance(expr.operand, ast.Constant)
        and isinstance(expr.operand.value, (int, float))
    ):
        return True
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return all(_json_closed_literal(item, depth + 1) for item in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(
            key is not None
            and isinstance(key, ast.Constant)
            and isinstance(key.value, (str, int))
            and _json_closed_literal(value, depth + 1)
            for key, value in zip(expr.keys, expr.values, strict=True)
        )
    return False


def _json_callback_parameters(
    callback: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
) -> set[str]:
    args = callback.args
    names = {
        argument.arg
        for argument in [*args.posonlyargs, *args.args, *args.kwonlyargs]
    }
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _json_callback_local_names(
    callback: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
) -> set[str]:
    """回调自身 body 绑定的名字（不含 defaults；用于避免把被 shadow 的 base
    capture 当成实际读取，也避免 caller local 误拒）。"""
    names = _json_callback_parameters(callback)
    if isinstance(callback, ast.Lambda):
        for node in ast.walk(callback.body):
            if isinstance(node, ast.NamedExpr):
                for item in ast.walk(node.target):
                    if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
                        names.add(item.id)
        return names
    for node in _provenance_own_nodes(callback):
        if node is callback:
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = (
                list(node.targets) if isinstance(node, ast.Assign) else [node.target]
            )
            for target in targets:
                for item in ast.walk(target):
                    if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
                        names.add(item.id)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            for item in ast.walk(node.target):
                if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
                    names.add(item.id)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    for sub in ast.walk(item.optional_vars):
                        if isinstance(sub, ast.Name):
                            names.add(sub.id)
        elif isinstance(node, ast.ExceptHandler) and node.name is not None:
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
    return names


def _json_base_capture_valid(
    name: str,
    *,
    inventory,
    ctx: _ProvenanceContext,
    def_scope: str,
    chain: list[str],
    callback: ast.AST,
    base_env: dict[str, ast.expr | None],
    env: dict[str, ast.expr | None],
    deadlines: dict[str, list[tuple[int, int] | None]],
) -> bool:
    """same-owner base capture 的 owner/deadline/rebind/mutation/escape 证明。
    只有 def_scope 自身的唯一 non-conditional 绑定可作 capture；param 实参只能是
    closed plain literal；alias component 上任何 mutation/escape 都拒绝。"""
    events = inventory.bindings(name, def_scope)
    if len(events) != 1:
        return False
    event = events[0]
    if event.scope_id != def_scope:
        return False
    if (
        event.conditional
        or event.unproven
        or event.escape in {"global", "nonlocal"}
        or event.kind in {"global", "nonlocal"}
        or inventory.scope(event.scope_id).kind == "class"
    ):
        return False
    value = base_env.get(name)
    if event.kind in {"assign", "ann_assign"}:
        if (
            not event.simple_target
            or event.value_node is None
            or event.value_node is not value
        ):
            return False
        required = [pos for pos in deadlines.get(name, []) if pos is not None]
        if required and not _json_event_before(event, min(required)):
            return False
    elif event.kind in {"param", "lambda_param"}:
        if not _json_closed_literal(value):
            return False
    else:
        return False
    component = _json_name_component(ctx.tree, name)
    if component is None:
        return False
    if _json_closure_rebind_mutation(inventory, chain, component):
        return False
    if _json_value_mutable(env.get(name), env):
        if _json_closure_base_mutation(inventory, component):
            return False
        if _json_component_escapes(ctx.tree, component, callback):
            return False
    return True


def _json_callback_closure_env(
    callback: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
    def_scope: str,
    ctx: _ProvenanceContext,
    base_env: dict[str, ast.expr | None] | None,
    callback_depth: int = 0,
) -> _JsonClosureEnv | None:
    """Build strict definition-domain env for a callback; caller env never leaks in.

    task-176 回修：定义在 class body 的 lambda/def 默认值在 class body 作用域求值、
    body/free 名又不捕获普通 class local；本证明不做 class 默认作用域 + body lexical
    env 的组合，统一 bounded 拒绝 class-body callback。same-owner base env 只对实际
    读取的 capture 套用与 resolved source 相同的 owner/deadline/mutation/escape 证明。
    """
    facts = ctx.builtin_identity
    if facts is None:
        return None
    inventory = facts.inventory
    if inventory.scope(def_scope).kind == "class":
        return None
    chain = [
        scope_id
        for scope_id in facts._lexical_chain(def_scope)
        if inventory.scope(scope_id).kind != "class"
    ]
    env = _JsonClosureEnv(strict=True, callback_depth=callback_depth)
    base_names: set[str] = set()
    inherited: set[str] = set()
    if base_env:
        if _json_env_strict(base_env):
            inherited = set(getattr(base_env, "validated", ()))
            base_owners = dict(getattr(base_env, "owners", {}))
        else:
            base_owners = {}
        for key, value in base_env.items():
            env.setdefault(key, value)
            base_names.add(key)
            if key in inherited:
                env.validated.add(key)
                if key in base_owners:
                    env.owners[key] = base_owners[key]
            else:
                env.owners[key] = def_scope
    default_names, loaded = _json_callback_occurrences(callback)
    local_names = _json_callback_local_names(callback)
    def_pos = _json_pos(callback)
    pending: dict[str, list[tuple[int, int] | None]] = {}
    deadlines: dict[str, list[tuple[int, int] | None]] = {}
    for name, positions in loaded.items():
        entries = list(positions)
        if name in default_names:
            entries.append(def_pos)
        deadlines[name] = entries
        if name in env:
            continue
        pending.setdefault(name, []).extend(entries)
    resolved_exprs: dict[str, ast.expr] = {}
    resolved_events: dict[str, object] = {}
    budget = _JSON_CLOSURE_NAME_BUDGET
    while pending:
        name, _ = pending.popitem()
        if name in env or name in resolved_exprs:
            continue
        if budget <= 0:
            for remaining in list(pending):
                env.setdefault(remaining, None)
            env.setdefault(name, None)
            break
        budget -= 1
        kind, payload, event = _json_resolve_closure_name(
            name, chain, inventory, ctx
        )
        if kind == "expr" and payload is not None:
            env[name] = payload
            resolved_exprs[name] = payload
            if event is not None:
                resolved_events[name] = event
                env.owners[name] = event.scope_id
            else:
                env.owners[name] = def_scope
            for item in ast.walk(payload):
                if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load):
                    dependency = item.id
                    if dependency == name or dependency in env:
                        continue
                    position = _json_pos(item)
                    deadlines.setdefault(dependency, []).append(position)
                    pending.setdefault(dependency, []).append(position)
        elif kind == "import_ok":
            if event is not None:
                resolved_events[name] = event
        elif kind == "unbound":
            continue
        else:
            env[name] = None
    # 定义在 owner scope S 的 payload 只能读取 S 及其 lexical parents 的绑定；
    # 若它读到另一 owner 的 base capture / resolved name，base env 的 shadow 会让
    # 证明用错值（如 module `y = x` 读到 helper 本地 `x`），bounded fail close。
    for name, payload in list(resolved_exprs.items()):
        if env.get(name) is None:
            continue
        event = resolved_events.get(name)
        owner = event.scope_id if event is not None else def_scope
        for dependency in _json_names_in(payload, skip_scopes=True):
            if dependency == name or dependency not in env:
                continue
            if dependency not in base_names and dependency not in resolved_exprs:
                continue
            if env.owners.get(dependency) != owner:
                env[name] = None
                break
    for name in resolved_exprs:
        event = resolved_events.get(name)
        required = [pos for pos in deadlines.get(name, []) if pos is not None]
        if event is not None and required and not _json_event_before(event, min(required)):
            env[name] = None
    for name in list(resolved_exprs):
        if env.get(name) is None:
            continue
        component = _json_name_component(ctx.tree, name)
        if component is None:
            env[name] = None
            continue
        if _json_closure_rebind_mutation(inventory, chain, component):
            env[name] = None
            continue
        if _json_value_mutable(env[name], env):
            if _json_closure_base_mutation(inventory, component):
                env[name] = None
                continue
            if _json_component_escapes(ctx.tree, component, callback):
                env[name] = None
                continue
    # same-owner base env 是 capture 候选而不是自动 plain：仅对回调 defaults/body
    # 实际读取（含 free-name payload 依赖）的名字套用同一 owner/deadline/rebind/
    # base-mutation/escape 证明；未使用的 caller local/param 不拒绝。
    base_used: set[str] = set()
    for name in loaded:
        if name in base_names and (name in default_names or name not in local_names):
            base_used.add(name)
    for name, payload in resolved_exprs.items():
        if env.get(name) is None:
            continue
        for dependency in _json_names_in(payload, skip_scopes=True):
            if dependency in base_names:
                base_used.add(dependency)
    changed = True
    while changed:
        changed = False
        for name in list(base_used):
            value = env.get(name)
            if value is None:
                continue
            for dependency in _json_names_in(value, skip_scopes=True):
                if dependency in base_names and dependency not in base_used:
                    base_used.add(dependency)
                    changed = True
    for name in sorted(base_used):
        if name in inherited:
            continue
        if not _json_base_capture_valid(
            name,
            inventory=inventory,
            ctx=ctx,
            def_scope=def_scope,
            chain=chain,
            callback=callback,
            base_env=base_env or {},
            env=env,
            deadlines=deadlines,
        ):
            env[name] = None
    return env


def _json_named_callback_base_env(
    env: dict[str, ast.expr | None] | None,
    name: str,
    *,
    same_owner: bool,
) -> dict[str, ast.expr | None] | None:
    """Only same-owner caller env is a true definition-domain capture."""
    if not same_owner or env is None:
        return None
    base = _json_env_copy(env)
    base.pop(name, None)
    return base



def _json_loader_call_kind(
    ctx: _ProvenanceContext,
    func: ast.expr,
    env: dict[str, ast.expr | None] | None,
) -> str | None:
    """调用点是否 canonical json.loads/json.load（Name alias 或 json.<attr>）。"""
    if isinstance(func, ast.Name):
        if env is not None and func.id in env:
            return None
        if func.id not in ctx.json_loaders:
            return None
        entry = ctx.imports.get(func.id)
        if entry is None or entry.module != "json" or entry.name not in _JSON_LOADER_KINDS:
            return None
        return entry.name
    if isinstance(func, ast.Attribute):
        if func.attr not in _JSON_LOADER_KINDS:
            return None
        if not isinstance(func.value, ast.Name):
            return None
        if env is not None and func.value.id in env:
            return None
        if func.value.id not in ctx.json_modules:
            return None
        entry = ctx.imports.get(func.value.id)
        if entry is None or entry.module != "json" or entry.name is not None:
            return None
        return func.attr
    return None


def _json_readonly_mode_plain(expr: ast.expr) -> bool:
    """open 的 mode 只允许只读字面量（r/rb/rt 级），写/追加/更新模式拒绝。"""
    return (
        isinstance(expr, ast.Constant)
        and isinstance(expr.value, str)
        and bool(expr.value)
        and set(expr.value) <= _JSON_READONLY_MODE_CHARS
        and "r" in expr.value
    )


def _json_load_source_plain(
    expr: ast.expr,
    ctx: _ProvenanceContext,
    env: dict[str, ast.expr | None] | None,
    depth: int,
) -> bool:
    """json.load 的文件对象来源：只接受 canonical open(<plain>, 只读模式)。"""
    if not (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "open"
    ):
        return False
    if env is not None and "open" in env:
        return False
    if not _provenance_builtin_canonical(ctx, "open", expr):
        return False
    if any(isinstance(argument, ast.Starred) for argument in expr.args):
        return False
    if not 1 <= len(expr.args) <= 3:
        return False
    if not _json_callback_return_plain(expr.args[0], ctx, env, depth + 1):
        return False
    mode_positional = False
    if len(expr.args) >= 2:
        if not _json_readonly_mode_plain(expr.args[1]):
            return False
        mode_positional = True
    if len(expr.args) >= 3:
        buffering = expr.args[2]
        if not (
            isinstance(buffering, ast.Constant)
            and (buffering.value is None or type(buffering.value) is int)
        ):
            return False
    seen = {"mode"} if mode_positional else set()
    for keyword in expr.keywords:
        if keyword.arg is None or keyword.arg not in _JSON_OPEN_KEYWORDS:
            return False
        if keyword.arg in seen:
            return False
        seen.add(keyword.arg)
        if keyword.arg == "mode":
            if not _json_readonly_mode_plain(keyword.value):
                return False
        elif keyword.arg in {"buffering", "closefd"}:
            value = keyword.value
            if not (
                isinstance(value, ast.Constant)
                and (
                    value.value is None
                    or type(value.value) is int
                    or type(value.value) is bool
                )
            ):
                return False
        elif not _json_callback_return_plain(keyword.value, ctx, env, depth + 1):
            return False
    return True


def _json_annotation_ok(annotation: ast.expr | None, ctx: _ProvenanceContext) -> bool:
    """helper 注解不能引入 pathlib/外部 class/call；只允许 plain/builtin 类型形状。"""
    if annotation is None:
        return True
    if isinstance(annotation, ast.Constant):
        return annotation.value is None or isinstance(annotation.value, str)
    if isinstance(annotation, ast.Name):
        return annotation.id in _JSON_ANNOTATION_BUILTINS and _provenance_builtin_canonical(
            ctx, annotation.id, annotation
        )
    if isinstance(annotation, ast.Subscript):
        if not _json_annotation_ok(annotation.value, ctx):
            return False
        limit = annotation.slice
        if isinstance(limit, ast.Tuple):
            return all(_json_annotation_ok(item, ctx) for item in limit.elts)
        return _json_annotation_ok(limit, ctx)
    return False


def _json_callback_bind_args(
    args: ast.arguments,
    ctx: _ProvenanceContext,
    outer_env: dict[str, ast.expr | None] | None,
    depth: int,
) -> dict[str, ast.expr | None] | None:
    """把 JSON 回调实参（1 个位置实参 = JSON 基础数据/容器）绑定到参数 env。

    json 只会以 1 个位置实参调用 hook；需要更多必填实参/vararg/kwarg/无默认
    kwonly 的形状不猜测，返回 None（bounded Unsupported）。默认值在定义作用域
    （outer_env）下严格判 plain；首参即使有默认值也由 JSON 实参覆盖。"""
    if args.vararg is not None or args.kwarg is not None:
        return None
    positional = list(args.posonlyargs) + list(args.args)
    if len(positional) < 1:
        return None
    defaults = list(args.defaults)
    n_pos = len(positional)
    n_def = len(defaults)
    if n_def > n_pos or n_def < n_pos - 1:
        return None
    if any(
        not _json_callback_return_plain(default_expr, ctx, outer_env, depth + 1)
        for default_expr in defaults
    ):
        return None
    for default_expr in args.kw_defaults:
        if default_expr is None:
            return None
        if not _json_callback_return_plain(default_expr, ctx, outer_env, depth + 1):
            return None
    env = _json_env_copy(outer_env)
    bound_names = [positional[0].arg]
    env[positional[0].arg] = _json_callback_param_expr()
    first_default = n_pos - n_def
    for index in range(1, n_pos):
        bound_names.append(positional[index].arg)
        env[positional[index].arg] = defaults[index - first_default]
    for argument, default_expr in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        if default_expr is None:
            return None
        bound_names.append(argument.arg)
        env[argument.arg] = default_expr
    # 回调参数/default 已在 outer_env（strict closure env）下判 plain；标记为已证
    # 并清空 owner，仅供嵌套 callback 直接继承使用，不冒充 caller 定义域 capture。
    if isinstance(env, _JsonClosureEnv):
        for bound_name in bound_names:
            env.validated.add(bound_name)
            env.owners[bound_name] = None
    return env


def _json_helper_body_plain(
    helper: ast.FunctionDef,
    params_env: dict[str, ast.expr | None],
    ctx: _ProvenanceContext,
    depth: int,
) -> bool:
    """本地 helper 回调体的 bounded 求值：只允许 return/简单 Name 赋值/docstring。

    控制流/属性或下标写/嵌套调用链/缺失 return 一律 Unsupported；所有显式 return
    与赋值 RHS 都必须在同一 params+local env 下 strict plain。"""
    if depth > 6:
        return False
    assignments: dict[str, list[ast.expr]] = {}
    returns: list[ast.expr] = []
    for statement in helper.body:
        if isinstance(statement, ast.Return):
            if statement.value is None:
                return False
            returns.append(statement.value)
        elif isinstance(statement, ast.Pass):
            continue
        elif isinstance(statement, ast.Expr):
            if not (
                isinstance(statement.value, ast.Constant)
                and isinstance(statement.value.value, str)
            ):
                return False
        elif isinstance(statement, (ast.Assign, ast.AnnAssign)):
            targets = (
                list(statement.targets)
                if isinstance(statement, ast.Assign)
                else [statement.target]
            )
            if not targets or any(not isinstance(target, ast.Name) for target in targets):
                return False
            if isinstance(statement, ast.AnnAssign):
                if statement.value is None:
                    return False
                if not _json_annotation_ok(statement.annotation, ctx):
                    return False
            assert statement.value is not None
            for target in targets:
                assignments.setdefault(target.id, []).append(statement.value)
        else:
            return False
    if not returns:
        return False
    env = _json_env_copy(params_env)
    for name, values in assignments.items():
        env[name] = values[0] if len(values) == 1 else None
        if isinstance(env, _JsonClosureEnv):
            env.validated.discard(name)
            env.owners[name] = None
    for values in assignments.values():
        for value in values:
            if not _json_callback_return_plain(value, ctx, env, depth):
                return False
    return all(
        _json_callback_return_plain(value, ctx, env, depth) for value in returns
    )


def _json_callback_function_plain(
    helper: ast.FunctionDef | ast.AsyncFunctionDef,
    ctx: _ProvenanceContext,
    outer_env: dict[str, ast.expr | None] | None,
    depth: int,
) -> bool:
    if depth > 6:
        return False
    if not isinstance(helper, ast.FunctionDef) or isinstance(helper, ast.AsyncFunctionDef):
        return False
    if helper.decorator_list or getattr(helper, "type_params", ()):
        return False
    args = helper.args
    if args.vararg is not None or args.kwarg is not None:
        return False
    parameters = list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs)
    if any(
        argument.annotation is not None
        and not _json_annotation_ok(argument.annotation, ctx)
        for argument in parameters
    ):
        return False
    if helper.returns is not None and not _json_annotation_ok(helper.returns, ctx):
        return False
    env = _json_callback_bind_args(args, ctx, outer_env, depth)
    if env is None:
        return False
    return _json_helper_body_plain(helper, env, ctx, depth)


def _json_lambda_plain(
    node: ast.Lambda,
    ctx: _ProvenanceContext,
    outer_env: dict[str, ast.expr | None] | None,
    depth: int,
) -> bool:
    if depth > 6:
        return False
    env = _json_callback_bind_args(node.args, ctx, outer_env, depth)
    if env is None:
        return False
    return _json_callback_return_plain(node.body, ctx, env, depth)


def _json_callback_name_plain(
    expr: ast.Name,
    ctx: _ProvenanceContext,
    env: dict[str, ast.expr | None] | None,
    depth: int,
) -> bool:
    """回调 Name 的真实 lexical binding：单一 def/lambda alias 或 canonical builtin。

    env 遮蔽/imported class/module/rebind 多来源/条件绑定/Name alias 链都 fail close。
    命名 callback 的 defaults/自由变量只在真实定义 lexical chain 解析；只有与调用点同
    owner 的 caller env 可作为定义域 capture，既不接受任意 caller env 也不回退树级
    plain_paths/consts。"""
    if depth > 6:
        return False
    name = expr.id
    facts = ctx.builtin_identity
    if facts is None:
        return False
    inventory = facts.inventory
    scope_id = facts._lexical_scope_id(expr)
    kind, event = inventory._lookup_name(scope_id, name)
    if kind == "unbound":
        if env is not None and name in env:
            return False
        return name in _JSON_CALLBACK_BUILTINS and _provenance_builtin_canonical(
            ctx, name, expr
        )
    if kind not in {"module", "local"} or event is None:
        return False
    if event.conditional or event.unproven:
        return False
    if event.escape in {"global", "nonlocal"} or event.kind in {"global", "nonlocal"}:
        return False
    events = inventory.bindings(name, event.scope_id)
    if len(events) != 1:
        return False
    if event.kind == "def":
        if env is not None and name in env:
            return False
        if isinstance(event.node, ast.AsyncFunctionDef):
            return False
        helper = ctx.helpers.get(name)
        if helper is None or helper is not event.node:
            return False
        def_scope = facts._lexical_scope_id(helper)
        if def_scope != event.scope_id:
            return False
        base_env = _json_named_callback_base_env(
            env, name, same_owner=def_scope == scope_id
        )
        parent_depth = _json_env_callback_depth(env)
        callback_depth = 0 if parent_depth is None else parent_depth + 1
        if callback_depth > 6:
            return False
        closure_env = _json_callback_closure_env(
            helper, def_scope, ctx, base_env, callback_depth
        )
        if closure_env is None:
            return False
        return _json_callback_function_plain(
            helper, ctx, closure_env, callback_depth
        )
    if event.kind in {"assign", "ann_assign"} and isinstance(event.value_node, ast.Lambda):
        if not event.simple_target:
            return False
        if env is not None and name in env and env[name] is not event.value_node:
            return False
        def_scope = facts._lexical_scope_id(event.value_node)
        if def_scope != event.scope_id:
            return False
        base_env = _json_named_callback_base_env(
            env, name, same_owner=def_scope == scope_id
        )
        parent_depth = _json_env_callback_depth(env)
        callback_depth = 0 if parent_depth is None else parent_depth + 1
        if callback_depth > 6:
            return False
        closure_env = _json_callback_closure_env(
            event.value_node, def_scope, ctx, base_env, callback_depth
        )
        if closure_env is None:
            return False
        return _json_lambda_plain(
            event.value_node, ctx, closure_env, callback_depth
        )
    return False


def _json_callback_plain(
    expr: ast.expr | None,
    ctx: _ProvenanceContext,
    env: dict[str, ast.expr | None] | None,
    depth: int,
) -> bool:
    if expr is None or depth > 6:
        return False
    if isinstance(expr, ast.Constant):
        return expr.value is None
    if isinstance(expr, ast.Lambda):
        facts = ctx.builtin_identity
        if facts is None:
            return False
        def_scope = facts._lexical_scope_id(expr)
        base_env = _json_env_copy(env) if env is not None else None
        parent_depth = _json_env_callback_depth(env)
        callback_depth = 0 if parent_depth is None else parent_depth + 1
        if callback_depth > 6:
            return False
        closure_env = _json_callback_closure_env(
            expr, def_scope, ctx, base_env, callback_depth
        )
        if closure_env is None:
            return False
        return _json_lambda_plain(expr, ctx, closure_env, callback_depth)
    if isinstance(expr, ast.Name):
        return _json_callback_name_plain(expr, ctx, env, depth)
    return False


def _json_fstring_plain(
    expr: ast.JoinedStr,
    ctx: _ProvenanceContext,
    env: dict[str, ast.expr | None] | None,
    depth: int,
) -> bool:
    if depth > 6:
        return False
    for part in expr.values:
        if isinstance(part, ast.Constant):
            if not isinstance(part.value, str):
                return False
            continue
        if isinstance(part, ast.FormattedValue):
            if part.value is None or not _json_callback_return_plain(
                part.value, ctx, env, depth + 1
            ):
                return False
            spec = part.format_spec
            if spec is not None and (
                not isinstance(spec, ast.JoinedStr)
                or not _json_fstring_plain(spec, ctx, env, depth + 1)
            ):
                return False
            continue
        return False
    return True


def _json_callback_return_plain(
    expr: ast.expr | None,
    ctx: _ProvenanceContext,
    env: dict[str, ast.expr | None] | None,
    depth: int,
    *,
    allow_generator: bool = False,
) -> bool:
    """回调 return 的 strict plain data 证明。

    只接受 JSON 数据形状：常量/plain Name/容器/下标/算术/比较/条件/comp/f-string、
    canonical 数据构造器及 json loader 自身、plain data 上的方法调用（实参也必须
    strict plain）。本地 helper/lambda/class/factory/iter 返回/属性 receiver 链一律
    fail close；GeneratorExp 仅在 list/tuple/set/dict/sorted 等直接实参位置允许。"""
    if expr is None or depth > 6:
        return False
    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, ast.JoinedStr):
        return _json_fstring_plain(expr, ctx, env, depth)
    if isinstance(expr, ast.Name):
        if env is not None and expr.id in env:
            actual = env[expr.id]
            if actual is None:
                return False
            return _json_callback_return_plain(actual, ctx, env, depth + 1)
        if _json_env_strict(env):
            return False
        if expr.id in ctx.identity_paths or expr.id in ctx.identity_names:
            return False
        if _provenance_name_binding_unproven(ctx, expr, env, depth):
            return False
        if expr.id in ctx.plain_paths:
            return True
        return expr.id in ctx.consts
    if isinstance(expr, ast.Attribute):
        if _json_env_strict(env):
            return False
        path = _identity_path(expr)
        if path is None or path not in ctx.plain_paths:
            return False
        root = _provenance_root_name(expr)
        return not (
            root is not None
            and _provenance_name_binding_unproven(ctx, root, env, depth)
        )
    if isinstance(expr, ast.Subscript):
        path = _identity_path(expr)
        if path is not None and path in ctx.identity_paths:
            return False
        root = _provenance_root_name(expr)
        strict = _json_env_strict(env)
        if root is not None and env is not None and root.id in env:
            actual = env[root.id]
            if actual is None:
                return False
            if path is not None and path in ctx.plain_paths:
                return _json_callback_return_plain(
                    actual, ctx, env, depth + 1
                ) and _json_callback_return_plain(expr.slice, ctx, env, depth + 1)
        elif root is not None and strict and path is not None and path in ctx.plain_paths:
            return False
        if path is not None and path in ctx.plain_paths:
            root = _provenance_root_name(expr)
            return not (
                root is not None
                and _provenance_name_binding_unproven(ctx, root, env, depth)
            )
        if not _json_callback_return_plain(expr.value, ctx, env, depth + 1):
            return False
        return _json_callback_return_plain(expr.slice, ctx, env, depth + 1)
    if isinstance(expr, ast.Call):
        func = expr.func
        if isinstance(func, ast.Name):
            kind = _json_loader_call_kind(ctx, func, env)
            if kind is not None:
                return _json_loader_plain(expr, kind, ctx, env, depth + 1)
            if env is not None and func.id in env:
                return False
            if func.id in _JSON_ITERATOR_BUILTINS:
                return False
            if func.id in _COPY_CONSTRUCTOR_NAMES or func.id in _PURE_BUILTIN_CALLS:
                if not _provenance_builtin_canonical(ctx, func.id, expr):
                    return False
                if any(isinstance(arg, ast.Starred) for arg in expr.args):
                    return False
                allow_gen_arg = func.id in _COPY_CONSTRUCTOR_NAMES or func.id == "sorted"
                for argument in expr.args:
                    if not _json_callback_return_plain(
                        argument, ctx, env, depth + 1, allow_generator=allow_gen_arg
                    ):
                        return False
                for keyword in expr.keywords:
                    if keyword.arg is None:
                        return False
                    if not _json_callback_return_plain(
                        keyword.value, ctx, env, depth + 1
                    ):
                        return False
                return True
            return False
        if isinstance(func, ast.Attribute):
            if not _json_callback_return_plain(func.value, ctx, env, depth + 1):
                return False
            if any(isinstance(arg, ast.Starred) for arg in expr.args):
                return False
            for argument in expr.args:
                if not _json_callback_return_plain(argument, ctx, env, depth + 1):
                    return False
            for keyword in expr.keywords:
                if keyword.arg is None:
                    return False
                if not _json_callback_return_plain(keyword.value, ctx, env, depth + 1):
                    return False
            return True
        return False
    if isinstance(expr, ast.Starred):
        return _json_callback_return_plain(expr.value, ctx, env, depth + 1)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        for item in expr.elts:
            if isinstance(item, ast.Starred):
                if not _json_callback_return_plain(item.value, ctx, env, depth + 1):
                    return False
            elif not _json_callback_return_plain(item, ctx, env, depth + 1):
                return False
        return True
    if isinstance(expr, ast.Dict):
        for key, value in zip(expr.keys, expr.values, strict=True):
            if value is None:
                return False
            if key is not None and not _json_callback_return_plain(
                key, ctx, env, depth + 1
            ):
                return False
            if not _json_callback_return_plain(value, ctx, env, depth + 1):
                return False
        return True
    if isinstance(expr, ast.IfExp):
        return (
            _json_callback_return_plain(expr.test, ctx, env, depth + 1)
            and _json_callback_return_plain(expr.body, ctx, env, depth + 1)
            and _json_callback_return_plain(expr.orelse, ctx, env, depth + 1)
        )
    if isinstance(expr, ast.BoolOp):
        return all(
            _json_callback_return_plain(value, ctx, env, depth + 1)
            for value in expr.values
        )
    if isinstance(expr, (ast.BinOp, ast.UnaryOp, ast.Compare)):
        return all(
            _json_callback_return_plain(child, ctx, env, depth + 1)
            for child in ast.iter_child_nodes(expr)
            if isinstance(child, ast.expr)
        )
    if isinstance(expr, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        if isinstance(expr, ast.GeneratorExp) and not allow_generator:
            return False
        comp_env = _json_env_copy(env)
        for generator in expr.generators:
            if generator.is_async:
                return False
            if not _json_callback_return_plain(
                generator.iter, ctx, comp_env, depth + 1, allow_generator=True
            ):
                return False
            if not isinstance(generator.target, ast.Name):
                return False
            comp_env = _json_env_with(
                comp_env, generator.target.id, _json_callback_param_expr()
            )
            for condition in generator.ifs:
                if not _json_callback_return_plain(
                    condition, ctx, comp_env, depth + 1
                ):
                    return False
        if isinstance(expr, ast.DictComp):
            return _json_callback_return_plain(
                expr.key, ctx, comp_env, depth + 1
            ) and _json_callback_return_plain(expr.value, ctx, comp_env, depth + 1)
        return _json_callback_return_plain(expr.elt, ctx, comp_env, depth + 1)
    return False


def _json_keyword_value_plain(
    name: str,
    value: ast.expr,
    ctx: _ProvenanceContext,
    env: dict[str, ast.expr | None] | None,
    depth: int,
) -> bool:
    if name in _JSON_HOOK_KEYWORDS:
        return _json_callback_plain(value, ctx, env, depth)
    if name == "cls":
        return isinstance(value, ast.Constant) and value.value is None
    if name == "strict":
        return isinstance(value, ast.Constant) and (
            value.value is None or type(value.value) is bool
        )
    return False


def _json_mapping_keyword_plain(
    mapping: ast.Dict,
    ctx: _ProvenanceContext,
    env: dict[str, ast.expr | None] | None,
    depth: int,
    seen: set[str],
) -> bool:
    if any(key is None for key in mapping.keys):
        return False
    for key, value in zip(mapping.keys, mapping.values, strict=True):
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            return False
        name = key.value
        if name not in _JSON_ACCEPTED_KEYWORDS or name in seen:
            return False
        seen.add(name)
        if not _json_keyword_value_plain(name, value, ctx, env, depth):
            return False
    return True


def _json_loader_plain(
    call: ast.Call,
    kind: str,
    ctx: _ProvenanceContext,
    env: dict[str, ast.expr | None] | None,
    depth: int,
) -> bool:
    """json 调用的完整 bounded 证明：位置来源 + 每个 kw 来源都有证据。"""
    if depth > 6:
        return False
    args = call.args
    if any(isinstance(argument, ast.Starred) for argument in args):
        return False
    if len(args) != 1:
        return False
    if kind == "loads":
        if not _json_callback_return_plain(args[0], ctx, env, depth + 1):
            return False
    elif kind == "load":
        if not _json_load_source_plain(args[0], ctx, env, depth + 1):
            return False
    else:
        return False
    seen: set[str] = set()
    for keyword in call.keywords:
        if keyword.arg is None:
            mapping = keyword.value
            if not isinstance(mapping, ast.Dict):
                return False
            if not _json_mapping_keyword_plain(mapping, ctx, env, depth, seen):
                return False
            continue
        if keyword.arg not in _JSON_ACCEPTED_KEYWORDS or keyword.arg in seen:
            return False
        seen.add(keyword.arg)
        if not _json_keyword_value_plain(keyword.arg, keyword.value, ctx, env, depth):
            return False
    return True



def _provenance_copy(
    expr: ast.expr | None,
    ctx: _ProvenanceContext,
    env: dict[str, ast.expr | None] | None = None,
    depth: int = 0,
) -> bool:
    """表达式是否是一个可识别的 copy（顶层写不改原 namespace，嵌套值仍共享）。

    只认结构明确的 copy：dict(ns)/list(ns)/...、ns.copy()、{**ns}。copy 的
    顶层 key 写是安全的；通过 selector 取出的值来源未知，仍按 unknown 处理
    （不能借 copy 语法洗白共享嵌套对象）。
    """
    if expr is None or depth > 6:
        return False
    if isinstance(expr, ast.Name):
        if env is not None and expr.id in env:
            actual = env[expr.id]
            return False if actual is None else _provenance_copy(actual, ctx, env, depth + 1)
        return expr.id in ctx.copy_paths
    if isinstance(expr, ast.Attribute):
        path = _identity_path(expr)
        return bool(path is not None and path in ctx.copy_paths)
    if isinstance(expr, ast.Subscript):
        path = _identity_path(expr)
        return bool(path is not None and path in ctx.copy_paths)
    if isinstance(expr, ast.Call):
        func = expr.func
        if (
            isinstance(func, ast.Name)
            and func.id in _COPY_CONSTRUCTOR_NAMES
            and expr.args
        ):
            if not _provenance_builtin_canonical(ctx, func.id, expr):
                return False
            return any(
                _provenance_identity(argument, ctx, env, depth + 1)
                for argument in expr.args
            )
        if isinstance(func, ast.Attribute) and func.attr == "copy":
            return _provenance_identity(func.value, ctx, env, depth + 1)
        return False
    if isinstance(expr, ast.Dict):
        return any(
            key is None
            and value is not None
            and _provenance_identity(value, ctx, env, depth + 1)
            for key, value in zip(expr.keys, expr.values, strict=True)
        )
    return False


def _provenance_identity(
    expr: ast.expr | None,
    ctx: _ProvenanceContext,
    env: dict[str, ast.expr | None] | None = None,
    depth: int = 0,
) -> bool:
    """表达式是否可能求值为函数/类/module namespace 或它的 mutable mapping。"""
    if expr is None:
        return False
    if depth > 6:
        return True
    if isinstance(expr, ast.Name):
        if env is not None and expr.id in env:
            actual = env[expr.id]
            return True if actual is None else _provenance_identity(actual, ctx, env, depth + 1)
        return expr.id in ctx.identity_paths or expr.id in ctx.identity_names
    if isinstance(expr, ast.Attribute):
        if expr.attr in _FUNCTION_IDENTITY_SLOTS:
            return True
        path = _identity_path(expr)
        # 不沿任意 Attribute 递归：sys.path / os.environ 这类 module 成员的
        # 普通对象写不是函数身份改写；命名空间值的来源已在 assignment 路径里跟踪。
        return bool(path is not None and path in ctx.identity_paths)
    if isinstance(expr, ast.Subscript):
        path = _identity_path(expr)
        if path is not None and path in ctx.identity_paths:
            return True
        return _provenance_identity(expr.value, ctx, env, depth + 1)
    if isinstance(expr, ast.Call):
        func = expr.func
        if isinstance(func, ast.Name):
            kind = ctx.builtin_kinds.get(func.id)
            if (
                kind is not None
                and func.id in _NAMESPACE_BUILTIN_KINDS
                and not _provenance_builtin_canonical(ctx, func.id, expr)
            ):
                kind = None
            if kind in {"globals", "locals"} and not expr.args and not expr.keywords:
                return True
            if kind == "vars":
                return True
            if kind == "getattr":
                return _provenance_getattr_identity(expr, ctx, env, depth)
            if func.id in ctx.helpers:
                helper = ctx.helpers[func.id]
                return True if helper is None else _provenance_helper_identity(
                    helper, expr, ctx, depth + 1
                )
            if func.id in ctx.lambdas:
                helper = ctx.lambdas[func.id]
                return True if helper is None else _provenance_helper_identity(
                    helper, expr, ctx, depth + 1
                )
            return False
        if isinstance(func, ast.Attribute):
            # namespace 上的 mapping selector（.get/.setdefault/...）仍返回同一
            # namespace 的值；.copy() 是显式 copy，不并入 identity。其它方法
            # （如 hashlib.sha256()）返回普通对象，不自动算身份 namespace。
            if func.attr in {"get", "setdefault", "pop", "items", "values", "keys"}:
                return _provenance_identity(func.value, ctx, env, depth + 1)
            return False
        return False
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return any(_provenance_identity(item, ctx, env, depth + 1) for item in expr.elts)
    if isinstance(expr, ast.Dict):
        return any(
            value is not None and _provenance_identity(value, ctx, env, depth + 1)
            for value in expr.values
        )
    if isinstance(expr, ast.Starred):
        return _provenance_identity(expr.value, ctx, env, depth + 1)
    if isinstance(expr, ast.IfExp):
        return _provenance_identity(expr.body, ctx, env, depth + 1) or _provenance_identity(
            expr.orelse, ctx, env, depth + 1
        )
    if isinstance(expr, ast.BoolOp):
        return any(
            _provenance_identity(value, ctx, env, depth + 1) for value in expr.values
        )
    return False


def _provenance_getattr_identity(
    call: ast.Call,
    ctx: _ProvenanceContext,
    env: dict[str, ast.expr | None] | None,
    depth: int,
) -> bool:
    if len(call.args) < 2:
        return False
    slot = call.args[1]
    if isinstance(slot, ast.Constant) and isinstance(slot.value, str):
        if slot.value in _FUNCTION_IDENTITY_SLOTS:
            return True
        return _provenance_identity(call.args[0], ctx, env, depth + 1)
    # 动态 slot：只有 base 本身可能是身份对象/namespace 时才锁定为 identity。
    return _provenance_identity(call.args[0], ctx, env, depth + 1)


def _provenance_comp_target(
    target: ast.expr,
    env: dict[str, ast.expr | None],
    ctx: _ProvenanceContext,
    depth: int,
) -> dict[str, ast.expr | None] | None:
    """bounded plain comprehension target。

    简单 Name target 在局部 env 绑定 safe placeholder（占位值只用于验证 elt/ifs，
    不改写共享 ctx）；Attribute/Subscript store target 不绑定名字，但要求根 Name
    不在 identity 集合或 env 中 identity 实参上。Starred、tuple/list 解构等其它
    target 形态无法有界证明，fail closed。
    """
    if isinstance(target, ast.Name):
        return {**env, target.id: ast.Constant(value=None)}
    if not isinstance(target, (ast.Attribute, ast.Subscript)):
        return None
    if any(isinstance(item, ast.Starred) for item in ast.walk(target)):
        return None
    base: ast.expr = target
    while isinstance(base, (ast.Attribute, ast.Subscript)):
        base = base.value
    if not isinstance(base, ast.Name):
        return None
    if base.id in env:
        actual = env[base.id]
        if actual is None or not _provenance_plain(actual, ctx, env, depth + 1):
            return None
        return env
    if base.id in ctx.identity_names or base.id in ctx.identity_paths:
        return None
    # task-171 回修：generator 的 Attribute/Subscript STORE 与普通 store 走同一
    # scope-aware 来源判定；receiver 必须是已证 plain/copy 数据或 caller-owned
    # object/class/field，未知 receiver/alias/hidden namespace 一律 default deny，
    # 不再把“root 名字不在 identity 集合”当作可写。
    facts = _provenance_comp_facts(ctx)
    if facts is None or not facts.comp_target_receiver_authorized(target, target):
        return None
    return env


def _provenance_root_name(expr: ast.expr) -> ast.Name | None:
    """Attribute/Subscript 链的根 Name（仅静态路径；动态/非 Name 根返回 None）。"""
    node: ast.expr = expr
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        node = node.value
    return node if isinstance(node, ast.Name) else None


def _dict_iter_key_sources(node: ast.Dict) -> list[ast.expr] | None:
    """dict 字面量 for 迭代实际产出的 key 表达式。

    ``**mapping`` 展开在 AST 中以 ``key=None`` 表示；其 key 集合无法按字面量
    有界枚举，返回 None 交由调用方 fail close，不能沿用 value 或忽略该分支。
    """
    if any(key is None for key in node.keys):
        return None
    return [key for key in node.keys if key is not None]


def _provenance_for_iter_plain(
    ctx: _ProvenanceContext,
    iterable: ast.expr,
    env: dict[str, ast.expr | None] | None,
    depth: int,
) -> bool:
    """for 的可迭代源是否已证 plain data（literal/只读纯构造器/plain Name）。

    helper 调用不在此按“无 Return 即 all([])=True”放行；generator/未知 helper 一律
    不算 plain 迭代源，交由 binding guard fail close。
    """
    if isinstance(iterable, (ast.List, ast.Tuple, ast.Set)):
        return all(
            not isinstance(item, ast.Starred)
            and _provenance_plain(item, ctx, env, depth + 1)
            for item in iterable.elts
        )
    if isinstance(iterable, ast.Dict):
        keys = _dict_iter_key_sources(iterable)
        return keys is not None and all(
            _provenance_plain(key, ctx, env, depth + 1) for key in keys
        )
    if isinstance(iterable, ast.Name):
        return _provenance_plain(iterable, ctx, env, depth + 1)
    if isinstance(iterable, ast.Call):
        func = iterable.func
        if isinstance(func, ast.Name) and func.id in _PURE_BUILTIN_CALLS:
            if not _provenance_builtin_canonical(ctx, func.id, iterable):
                return False
            return all(
                _provenance_plain(argument, ctx, env, depth + 1)
                for argument in iterable.args
            ) and all(
                keyword.arg is not None
                and _provenance_plain(keyword.value, ctx, env, depth + 1)
                for keyword in iterable.keywords
            )
    return False


def _provenance_name_binding_unproven(
    ctx: _ProvenanceContext,
    expr: ast.Name,
    env: dict[str, ast.expr | None] | None,
    depth: int,
) -> bool:
    """Name 的当前 lexical binding 是否被 for/with/except/param 等真实重绑；
    旧 Assign 的 plain 值不能继续冒充当前 plain 绑定（共享 BindingInventory）。
    for 源可证 literal/只读数据迭代器时保留 plain binding。"""
    if env is not None and expr.id in env:
        return False
    facts = ctx.builtin_identity
    if facts is None:
        return False
    inventory = facts.inventory
    scope_id = facts._lexical_scope_id(expr)
    for current in facts._lexical_chain(scope_id):
        events = inventory.bindings(expr.id, current)
        if not events:
            continue
        for event in events:
            if not event.value_binding:
                if event.kind == "delete":
                    return True
                continue
            if event.kind in {"assign", "ann_assign", "walrus", "aug_assign"}:
                continue
            if event.kind in {"for", "async_for"} and isinstance(
                event.node, (ast.For, ast.AsyncFor)
            ):
                if _provenance_for_iter_plain(
                    ctx, event.node.iter, env, depth
                ):
                    continue
                return True
            return True
        return False
    return False


def _provenance_plain(
    expr: ast.expr | None,
    ctx: _ProvenanceContext,
    env: dict[str, ast.expr | None] | None = None,
    depth: int = 0,
) -> bool:
    """表达式是否可证为 plain data（不含任何函数/模块身份 namespace）。"""
    if expr is None:
        return False
    if depth > 6:
        return False
    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, ast.Name):
        if env is not None and expr.id in env:
            actual = env[expr.id]
            return False if actual is None else _provenance_plain(actual, ctx, env, depth + 1)
        if expr.id in ctx.identity_paths or expr.id in ctx.identity_names:
            return False
        if _provenance_name_binding_unproven(ctx, expr, env, depth):
            return False
        if expr.id in ctx.plain_paths:
            return True
        return expr.id in ctx.consts
    if isinstance(expr, ast.Attribute):
        path = _identity_path(expr)
        if path is None or path not in ctx.plain_paths:
            return False
        root = _provenance_root_name(expr)
        return not (
            root is not None
            and _provenance_name_binding_unproven(ctx, root, env, depth)
        )
    if isinstance(expr, ast.Subscript):
        path = _identity_path(expr)
        if path is not None:
            if path in ctx.identity_paths:
                return False
            if path in ctx.plain_paths:
                root = _provenance_root_name(expr)
                return not (
                    root is not None
                    and _provenance_name_binding_unproven(ctx, root, env, depth)
                )
        return _provenance_plain(expr.value, ctx, env, depth + 1)
    if isinstance(expr, ast.Call):
        func = expr.func
        if isinstance(func, ast.Name):
            loader_kind = _json_loader_call_kind(ctx, func, env)
            if loader_kind is not None:
                return _json_loader_plain(expr, loader_kind, ctx, env, depth + 1)
            factory = ctx.data_factory_locals.get(func.id)
            if factory is not None and factory[1] in _PROVENANCE_DATA_FACTORY_MEMBERS.get(
                factory[0], frozenset()
            ):
                return all(
                    _provenance_plain(argument, ctx, env, depth + 1)
                    for argument in expr.args
                ) and all(
                    keyword.arg is not None
                    and _provenance_plain(keyword.value, ctx, env, depth + 1)
                    for keyword in expr.keywords
                )
            if func.id in _COPY_CONSTRUCTOR_NAMES or func.id in _PURE_BUILTIN_CALLS:
                # canonical builtin identity 不成立（global/nonlocal/import/lexical/
                # conditional/unknown 重绑）时，不再按名字把它当 plain 构造器，也不
                # 回退到 tree-global helper（可能来自其它 scope 的同名函数）。
                if not _provenance_builtin_canonical(ctx, func.id, expr):
                    return False
                if func.id in _COPY_CONSTRUCTOR_NAMES:
                    if any(
                        not _provenance_plain(argument, ctx, env, depth + 1)
                        for argument in expr.args
                    ):
                        return False
                    return all(
                        keyword.arg is not None
                        and _provenance_plain(keyword.value, ctx, env, depth + 1)
                        for keyword in expr.keywords
                    )
                return all(
                    _provenance_plain(argument, ctx, env, depth + 1)
                    for argument in expr.args
                )
            if func.id in ctx.helpers:
                helper = ctx.helpers[func.id]
                return False if helper is None else _provenance_helper_plain(
                    helper, expr, ctx, depth + 1
                )
            if func.id in ctx.lambdas:
                helper = ctx.lambdas[func.id]
                return False if helper is None else _provenance_helper_plain(
                    helper, expr, ctx, depth + 1
                )
            return False
        if isinstance(func, ast.Attribute):
            loader_kind = _json_loader_call_kind(ctx, func, env)
            if loader_kind is not None:
                return _json_loader_plain(expr, loader_kind, ctx, env, depth + 1)
            factory = (
                ctx.data_factory_locals.get(func.value.id)
                if isinstance(func.value, ast.Name)
                else None
            )
            if (
                factory is not None
                and factory[1] == ""
                and func.attr in _PROVENANCE_DATA_FACTORY_MEMBERS.get(
                    factory[0], frozenset()
                )
            ):
                return all(
                    _provenance_plain(argument, ctx, env, depth + 1)
                    for argument in expr.args
                ) and all(
                    keyword.arg is not None
                    and _provenance_plain(keyword.value, ctx, env, depth + 1)
                    for keyword in expr.keywords
                )
            # plain data 上的 selector/method 结果仍是数据（不改变 receiver 身份）。
            return _provenance_plain(func.value, ctx, env, depth + 1)
        return False
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return all(_provenance_plain(item, ctx, env, depth + 1) for item in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(
            (key is None or _provenance_plain(key, ctx, env, depth + 1))
            and (value is None or _provenance_plain(value, ctx, env, depth + 1))
            for key, value in zip(expr.keys, expr.values, strict=True)
        )
    if isinstance(expr, ast.Starred):
        return _provenance_plain(expr.value, ctx, env, depth + 1)
    if isinstance(expr, ast.IfExp):
        return _provenance_plain(expr.body, ctx, env, depth + 1) and _provenance_plain(
            expr.orelse, ctx, env, depth + 1
        )
    if isinstance(expr, ast.BoolOp):
        return all(
            _provenance_plain(value, ctx, env, depth + 1) for value in expr.values
        )
    if isinstance(expr, (ast.BinOp, ast.UnaryOp, ast.Compare)):
        return all(
            _provenance_plain(child, ctx, env, depth + 1)
            for child in ast.iter_child_nodes(expr)
            if isinstance(child, ast.expr)
        )
    if isinstance(expr, (ast.DictComp, ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        # task170 回修：comp 的 elt/key/value、generator iter/ifs/target 都必须
        # 在局部 lexical env 下证明 plain；target Name 仅作 safe placeholder，
        # 不把同一 ctx 全局替换。任何 free identity/pathlib attr/helper/list()
        # 洗白、nested comp、async/解构 target、未知 iterator 均 fail closed。
        comp_env = dict(env) if env is not None else {}
        for generator in expr.generators:
            if generator.is_async:
                return False
            if not _provenance_plain(generator.iter, ctx, comp_env, depth + 1):
                return False
            bound = _provenance_comp_target(
                generator.target, comp_env, ctx, depth + 1
            )
            if bound is None:
                return False
            comp_env = bound
            if not all(
                _provenance_plain(condition, ctx, comp_env, depth + 1)
                for condition in generator.ifs
            ):
                return False
        if isinstance(expr, ast.DictComp):
            return _provenance_plain(
                expr.key, ctx, comp_env, depth + 1
            ) and _provenance_plain(expr.value, ctx, comp_env, depth + 1)
        return _provenance_plain(expr.elt, ctx, comp_env, depth + 1)
    return False


def _provenance_pairs(node: ast.AST) -> list[tuple[ast.expr, ast.expr]]:
    targets: list[ast.expr] = []
    value: ast.expr | None = None
    if isinstance(node, ast.Assign):
        targets, value = list(node.targets), node.value
    elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
        targets, value = [node.target], node.value
    if value is None:
        return []
    if (
        len(targets) == 1
        and isinstance(targets[0], (ast.Tuple, ast.List))
        and isinstance(value, (ast.Tuple, ast.List))
        and len(targets[0].elts) == len(value.elts)
        and not any(isinstance(item, ast.Starred) for item in targets[0].elts)
        and not any(isinstance(item, ast.Starred) for item in value.elts)
    ):
        return list(zip(targets[0].elts, value.elts, strict=True))
    return [(target, value) for target in targets]


def _provenance_container_paths(
    ctx: _ProvenanceContext, base: str, node: ast.expr
) -> None:
    """容器字面量元素的可写 selector 路径来源（identity 优先，plain 次之）。"""
    if isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values, strict=True):
            if value is None or not (
                isinstance(key, ast.Constant) and isinstance(key.value, (str, int))
            ):
                continue
            path = f"{base}[{key.value!r}]"
            if _provenance_identity(value, ctx):
                ctx.identity_paths.add(path)
            elif _provenance_plain(value, ctx):
                ctx.plain_paths.add(path)
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        for index, value in enumerate(node.elts):
            if isinstance(value, ast.Starred):
                continue
            path = f"{base}[{index}]"
            if _provenance_identity(value, ctx):
                ctx.identity_paths.add(path)
            elif _provenance_plain(value, ctx):
                ctx.plain_paths.add(path)


def _provenance_sets(scope: _Scope) -> tuple[_ProvenanceContext, set[str], set[str]]:
    """有界不动点：identity 路径集合先收敛，plain data 路径集合再收敛。"""
    ctx = _provenance_context(scope)
    tree = scope.tree
    budget = _PROVENANCE_BUDGET
    changed = True
    while changed and budget:
        budget -= 1
        changed = False
        for node in ast.walk(tree):
            for target, source in _provenance_pairs(node):
                path = _identity_path(target)
                if path is None or path in ctx.identity_paths:
                    continue
                if isinstance(source, ast.Dict):
                    _provenance_container_paths(ctx, path, source)
                if isinstance(source, (ast.List, ast.Tuple, ast.Set)):
                    _provenance_container_paths(ctx, path, source)
                if _provenance_copy(source, ctx):
                    ctx.copy_paths.add(path)
                if _provenance_identity(source, ctx):
                    ctx.identity_paths.add(path)
                    changed = True
            if isinstance(node, ast.For):
                iterable = node.iter
                source_items: list[ast.expr] = []
                if isinstance(iterable, (ast.List, ast.Tuple, ast.Set)):
                    source_items = list(iterable.elts)
                elif isinstance(iterable, ast.Dict):
                    dict_keys = _dict_iter_key_sources(iterable)
                    source_items = list(dict_keys) if dict_keys is not None else []
                for item in source_items:
                    if not _provenance_identity(item, ctx):
                        continue
                    for target in ast.walk(node.target):
                        if isinstance(target, ast.Name):
                            text = target.id
                            if text not in ctx.identity_paths:
                                ctx.identity_paths.add(text)
                                changed = True
    budget = _PROVENANCE_BUDGET
    changed = True
    while changed and budget:
        budget -= 1
        changed = False
        for node in ast.walk(tree):
            for target, source in _provenance_pairs(node):
                path = _identity_path(target)
                if path is None or path in ctx.identity_paths or path in ctx.plain_paths:
                    continue
                if isinstance(source, ast.Dict):
                    _provenance_container_paths(ctx, path, source)
                if isinstance(source, (ast.List, ast.Tuple, ast.Set)):
                    _provenance_container_paths(ctx, path, source)
                if _provenance_plain(source, ctx):
                    ctx.plain_paths.add(path)
                    changed = True
            if isinstance(node, ast.For):
                iterable = node.iter
                source_items: list[ast.expr] = []
                if isinstance(iterable, (ast.List, ast.Tuple, ast.Set)):
                    source_items = list(iterable.elts)
                elif isinstance(iterable, ast.Dict):
                    dict_keys = _dict_iter_key_sources(iterable)
                    source_items = list(dict_keys) if dict_keys is not None else []
                if source_items and all(_provenance_plain(item, ctx) for item in source_items):
                    for target in ast.walk(node.target):
                        if isinstance(target, ast.Name) and target.id not in ctx.plain_paths:
                            ctx.plain_paths.add(target.id)
                            changed = True
    return ctx, ctx.identity_paths, ctx.plain_paths


def _provenance_helper_actual_sources(
    tree: ast.Module,
    owner: ast.FunctionDef | ast.AsyncFunctionDef,
    receiver: ast.expr,
) -> list[ast.expr] | None:
    """helper 形参 derived receiver 的实际实参 source；不可归属返回 None。"""
    pairs = _provenance_helper_call_actuals(tree, owner, receiver)
    if pairs is None:
        return None
    return [actual for _call, actual in pairs]


def _provenance_helper_call_actuals(
    tree: ast.Module,
    owner: ast.FunctionDef | ast.AsyncFunctionDef,
    receiver: ast.expr,
) -> list[tuple[ast.Call, ast.expr]] | None:
    """helper 形参 derived receiver 的 (callsite, 实际实参) 对；不可归属返回 None。

    review-167：mutation 授权必须知道实际实参对应的真实 callsite scope，不能用
    tree-global plain/copy 路径集合或只返回裸表达式；本函数只做语法归属，数据/身份
    证明由调用方在 callsite scope 上重新计算。
    """
    sources: list[tuple[ast.Call, ast.expr]] = []
    found = False
    parameters = {argument.arg for argument in owner.args.posonlyargs + owner.args.args}
    parameters |= {argument.arg for argument in owner.args.kwonlyargs}
    if owner.args.vararg is not None:
        parameters.add(owner.args.vararg.arg)
    if owner.args.kwarg is not None:
        parameters.add(owner.args.kwarg.arg)
    aliases = _helper_parameter_alias_roots(owner, parameters)
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        skip_first = False
        if isinstance(call.func, ast.Name) and call.func.id == owner.name:
            skip_first = False
        elif isinstance(call.func, ast.Attribute) and call.func.attr == owner.name:
            skip_first = True
        else:
            continue
        mapping = _call_argument_bindings(owner, call, skip_first=skip_first)
        if mapping is None:
            return None
        resolved = _bound_source_exprs(receiver, mapping, tree, aliases)
        if resolved is None:
            return None
        sources.extend((call, actual) for actual in resolved)
        found = True
    return sources if found else []


def _helper_parameter_alias_roots(
    owner: ast.FunctionDef | ast.AsyncFunctionDef,
    parameters: set[str],
) -> dict[str, str]:
    """helper 内形参的 Name/Attribute alias -> 根形参名（bounded fixpoint）。

    只沿“局部名 = 形参名 / 形参属性链”的有界 shape 传播：alias、字段承载和
    helper 内部子路径（mod = module; mod.Path.resolve）都按实参 source 归因。
    其它可能吞掉形参的 shape 不在这里猜语义；调用方对不可归属保持 fail closed。
    """
    roots = {name: name for name in parameters}
    budget = 8
    changed = True
    while changed and budget:
        budget -= 1
        changed = False
        for node in _provenance_own_nodes(owner):
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            root = _attribute_root_name(value)
            if root is None or root not in roots:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in roots:
                    roots[target.id] = roots[root]
                    changed = True
    return {name: root for name, root in roots.items() if name not in parameters}


def _attribute_root_name(expr: ast.expr) -> str | None:
    """Name / Attribute 链的根 Name；其它 shape 返回 None。"""
    while isinstance(expr, ast.Attribute):
        expr = expr.value
    return expr.id if isinstance(expr, ast.Name) else None


def _environment_scalar_config_write(
    tree: ast.Module, imports: dict[str, _Import], target: ast.Subscript
) -> bool:
    """`os.environ[literal str] = literal str` 是受限 config data 写，不是 identity 写。

    只认 canonical os module / from-import environ / 有界 Name alias 上的 literal
    string key + literal string value；动态 key、非字符串 value、del/update 等
    namespace/mode 操作仍由上层 guard fail closed。bounded：不枚举模块外 caller。
    """
    roots = {
        local for local, entry in imports.items() if entry.module == "os" and entry.name is None
    }
    aliases = {
        local
        for local, entry in imports.items()
        if entry.module == "os" and entry.name == "environ"
    }
    if not roots and not aliases:
        return False
    if not (isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str)):
        return False
    budget = 8
    changed = True
    while changed and budget:
        budget -= 1
        changed = False
        for node in ast.walk(tree):
            for assign_target, value in _provenance_pairs(node):
                if not isinstance(assign_target, ast.Name):
                    continue
                if assign_target.id in aliases:
                    continue
                source = value
                if (
                    isinstance(source, ast.Name)
                    and source.id in aliases
                ) or (
                    isinstance(source, ast.Attribute)
                    and source.attr == "environ"
                    and isinstance(source.value, ast.Name)
                    and source.value.id in roots
                ):
                    aliases.add(assign_target.id)
                    changed = True
    namespace = target.value
    if isinstance(namespace, ast.Name):
        is_environment = namespace.id in aliases
    else:
        is_environment = (
            isinstance(namespace, ast.Attribute)
            and namespace.attr == "environ"
            and isinstance(namespace.value, ast.Name)
            and namespace.value.id in roots
        )
    if not is_environment:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for assign_target in node.targets:
                if assign_target is target:
                    return isinstance(node.value, ast.Constant) and isinstance(
                        node.value.value, str
                    )
        elif isinstance(node, ast.AnnAssign) and node.target is target and node.value is not None:
            return isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    return False


def _function_identity_pollution(scope: _Scope) -> str | None:
    """任何函数身份 slot 写/删、未知 setattr slot 或身份 namespace mapping 写都 Unsupported。

    覆盖 Name/import member/tuple/dict/field/getattr/helper return 承载的
    receiver：receiver 的值来源只要可能是函数对象、module globals/locals 或
    function __globals__/__dict__ 等 mutable namespace，就不再相信 “名字未
    rebind”。可证 plain data（literal / canonical json.loads raw data / 有界
    helper 实参归因 / 明确 copy 的顶层 key 写）保持安全；unknown mutable
    mapping 不默认安全。receiver_kind 的字面量标记本身不是豁免。
    """
    aliases = _identity_alias_closure(scope.tree)
    ctx, _identity_paths, _plain_paths = _provenance_sets(scope)
    # helper 形参 derived 的 writable receiver 按调用点实际实参 source 归属
    # （_bound_source_exprs + 本模块 data/identity/unknown 分类）；不可归属即
    # Unsupported，不因“逻辑在 helper 里”就跳过 namespace 检查。
    owner_of: dict[int, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for function in ctx.functions.values():
        for own in _provenance_own_nodes(function):
            owner_of[id(own)] = function
    parameter_names: dict[int, set[str]] = {}
    for function in ctx.functions.values():
        names = {
            argument.arg
            for argument in function.args.posonlyargs
            + function.args.args
            + function.args.kwonlyargs
        }
        if function.args.vararg is not None:
            names.add(function.args.vararg.arg)
        if function.args.kwarg is not None:
            names.add(function.args.kwarg.arg)
        parameter_names[id(function)] = names
    scoped_fields: _LocalObjectFacts | None = None
    registry_facts: _ImportRegistryFacts | None = None

    def _scoped_fields() -> _LocalObjectFacts:
        nonlocal scoped_fields
        if scoped_fields is None:
            scoped_fields = _LocalObjectFacts(
                scope,
                _ImportedMemberFacts(
                    scope.tree, scope.imports, _builtin_identity(scope)
                ),
            )
        return scoped_fields

    def _registry_receiver(receiver: ast.expr) -> bool:
        """import-resolution registry 由 F7 registry guard 负责，不在此重复拒绝。"""
        nonlocal registry_facts
        if registry_facts is None:
            registry_facts = _ImportRegistryFacts(scope.tree)
        return registry_facts.resolve(receiver) is not None

    for mutation in scope.inventory.mutations():
        target = mutation.node
        owner = owner_of.get(id(target))
        owner_params = parameter_names.get(id(owner)) if owner is not None else None
        if owner_params:
            owner_aliases = _helper_parameter_alias_roots(owner, set(owner_params))
            if isinstance(target, ast.Subscript):
                receiver_node: ast.expr | None = target.value
            elif isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute):
                receiver_node = target.func.value
            else:
                receiver_node = None
            if receiver_node is not None and any(
                isinstance(node, ast.Name)
                and (node.id in owner_params or node.id in owner_aliases)
                for node in ast.walk(receiver_node)
            ):
                # review-167: helper 形参 receiver 的 subscript/mutator 授权改为
                # caller-local 真实实参 + helper body 新内容 data 的 scope-aware 证明；
                # tree-global plain/copy 路径集合不再授权。
                authorized, reason = _scoped_fields()._helper_mutation_authorized(
                    owner, target
                )
                if not authorized:
                    return (
                        "helper parameter receiver has no proven plain-data provenance "
                        f"({reason}; may alias module/function identity namespace): "
                        f"{mutation.target}"
                    )
                continue
        if mutation.kind == "setattr":
            obj = target.args[0] if isinstance(target, ast.Call) and target.args else None
            if (
                obj is not None
                and _provenance_plain(obj, ctx)
                and not _provenance_identity(obj, ctx)
            ):
                continue
            return f"setattr write may replace function identity: {mutation.target}"
        if isinstance(target, ast.Subscript):
            receiver = target.value
            if _environment_scalar_config_write(scope.tree, scope.imports, target):
                continue
            if _identity_receiver(receiver, aliases) or _provenance_identity(receiver, ctx):
                return (
                    f"function identity namespace is written via mapping: {mutation.target}"
                )
            # review-167: direct field / plain / top-level copy / F7 registry
            # ownership 全部 scope-aware；tree-global plain_paths/copy_paths 不再授权。
            if _registry_receiver(receiver):
                continue
            if _scoped_fields()._field_mutation_receiver(receiver, target) is not None:
                continue
            if _scoped_fields()._mutation_receiver_copy(receiver, target):
                continue
            if _scoped_fields()._mutator_receiver_data(receiver, target):
                continue
            return (
                "mutable mapping write has no proven plain-data provenance "
                f"(receiver may alias module/function identity namespace): "
                f"{mutation.target}"
            )
        elif isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute):
            receiver = target.func.value
            if _identity_receiver(receiver, aliases) or _provenance_identity(receiver, ctx):
                return f"function identity namespace is mutated: {mutation.target}"
            if mutation.name in _FUNCTION_IDENTITY_SLOTS and not _provenance_plain(
                receiver, ctx
            ):
                return (
                    f"function identity slot {mutation.name!r} is written/deleted: "
                    f"{mutation.target}"
                )
            method = target.func.attr
            if method in _MUTATING_METHODS:
                # review-166 default-deny：共享 catalog 的每个 mutator receiver 必须
                # 要么是 scope-aware 的 detached/plain/copy 自有数据（含已验证 bounded
                # pure record 集合与 canonical data factory），要么精确归属到唯一同一个
                # caller-owned field（由 _index_field_container_mutations mutate/taint
                # 该 field source union），要么由 F7 单独负责的 import registry。任何
                # 不可归属/多来源/条件/预算截断/普通表达式（getattr/IfExp/BoolOp/
                # list-index 等）都 fail close；不再用宽松 container/container:mixed
                # tag 或跨 scope 的 plain/copy 路径当第二授权。
                # lambda 形参/局部 alias 不是 FunctionDef helper 的既有实参归因；
                # 其运行期可能承载 caller-owned field/module namespace，按 lambda-local
                # receiver fail close（不能借用同名 module/outer plain 绑定授权）。
                if _scoped_fields()._receiver_uses_lambda_local(receiver, target):
                    return (
                        "container mutator call has no proven plain-data provenance "
                        "(receiver may alias module/function identity namespace): "
                        f"{mutation.target}"
                    )
                if _registry_receiver(receiver):
                    continue
                if _scoped_fields()._mutator_receiver_data(receiver, target):
                    # review-167：plain-data 容器 receiver 的 mutator 写由
                    # _LocalObjectFacts 标记 plain 根（读侧 unknown:field），后续写/读不再
                    # 回落旧 index/旧字面量；canonical data factory（hashlib）保持既有 provenance。
                    continue
                if _scoped_fields()._field_mutation_receiver(receiver, target) is not None:
                    continue
                return (
                    "container mutator call has no proven plain-data provenance "
                    "(receiver may alias module/function identity namespace): "
                    f"{mutation.target}"
                )
        elif isinstance(target, ast.Attribute):
            if mutation.name in _FUNCTION_IDENTITY_SLOTS:
                return (
                    f"function identity slot {mutation.name!r} is written/deleted: "
                    f"{mutation.target}"
                )
            if _provenance_identity(target.value, ctx):
                return (
                    "member of a function/module identity object is written: "
                    f"{mutation.target}"
                )
        elif mutation.name in _FUNCTION_IDENTITY_SLOTS:
            return (
                f"function identity slot {mutation.name!r} is written/deleted: "
                f"{mutation.target}"
            )
    # AugAssign 不是普通名字 rebind：`m |= x` / `m += x` 等就地 operator 会改写
    # lvalue 当前指向的对象。inventory 只把 Name 目标记成 binding，不看它运行期
    # 实际指向（helper 返回的 globals()/__globals__、unknown shared mapping 都在
    # 此列）。按 target 的真实值来源判定：identity -> Unsupported；已证 copy 的
    # 顶层合并不改原 namespace；literal/json/纯数据 -> 安全；其余 fail closed。
    for node in ast.walk(scope.tree):
        if not isinstance(node, ast.AugAssign):
            continue
        target = node.target
        receiver: ast.expr = target if isinstance(target, ast.Name) else target.value
        owner = owner_of.get(id(node))
        owner_params = parameter_names.get(id(owner)) if owner is not None else None
        if owner_params:
            owner_aliases = _helper_parameter_alias_roots(owner, set(owner_params))
            if any(
                isinstance(item, ast.Name)
                and (item.id in owner_params or item.id in owner_aliases)
                for item in ast.walk(receiver)
            ):
                authorized, reason = _scoped_fields()._helper_augassign_authorized(
                    owner, node
                )
                if not authorized:
                    return (
                        "in-place operator target helper actual has no proven "
                        f"plain-data provenance ({reason}): {ast.unparse(target)}"
                    )
                continue
        if _provenance_identity(target, ctx):
            return (
                "in-place operator rewrites module/function identity namespace: "
                f"{ast.unparse(target)}"
            )
        if _scoped_fields()._mutation_receiver_copy(target, node):
            continue
        if isinstance(target, ast.Subscript) and _scoped_fields()._field_mutation_receiver(
            target.value, node
        ) is not None:
            continue
        if _scoped_fields()._mutator_receiver_data(target, node):
            continue
        return (
            "in-place operator target has no proven plain-data provenance "
            "(may alias module/function identity namespace): "
            f"{ast.unparse(target)}"
        )
    # 结构兜底：inventory 未记录的目标形态（如嵌套 subscript/attribute 链）。
    for node in ast.walk(scope.tree):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        elif isinstance(node, ast.Delete):
            targets = list(node.targets)
        for target in targets:
            slot = _identity_target_slot(target)
            if slot is not None:
                verb = "deleted" if isinstance(node, ast.Delete) else "written"
                return f"function identity slot {slot!r} is {verb}: {ast.unparse(target)}"
    return None


def _rooted_identity_mutated(
    scope: _Scope, name: str, owner: ast.AST | None = None
) -> bool:
    """name 的属性/下标 store（如 _connect.__code__=...）也污染该名字的运行期身份。"""
    owner_scope = _scope_id_of(scope, owner)
    for mutation in scope.inventory.mutations():
        base = mutation.base or ""
        if not (
            base == name
            or base.startswith(name + ".")
            or base.startswith(name + "[")
        ):
            continue
        if owner_scope is not None and owner_scope not in (
            mutation.scope_id,
            mutation.affected_scope_id,
        ):
            continue
        if mutation.name in _FUNCTION_IDENTITY_SLOTS or mutation.kind == "setattr":
            return True
    return False


def _name_events(
    scope: _Scope, name: str, owner: ast.AST | None = None, *, value_only: bool = True
) -> tuple:
    return scope.inventory.bindings(name, _scope_id_of(scope, owner), value_only=value_only)


_SEQUENCE_MUTATION_KINDS = frozenset(
    {"append", "extend", "insert", "remove", "reverse", "sort"}
)


def _rebinding_mutations(scope: _Scope, name: str) -> tuple:
    """name-filtered mutation facts that can rebind/rewrite the name itself.

    shared ``mutations(name=...)`` always returns name=None facts (native
    namespace dynamic-key writes).  sequence mutators (append/extend/insert/
    remove/reverse/sort) only change list contents of their receiver base; they
    never rebind a name, so they must not be read as “name was rebound."""
    return tuple(
        mutation
        for mutation in scope.inventory.mutations(name=name)
        if mutation.kind not in _SEQUENCE_MUTATION_KINDS
    )

def _name_mutated(scope: _Scope, name: str, owner: ast.AST | None = None) -> bool:
    """inventory mutation 事实：任何 namespace 写入（含 unknown key）都算污染。"""
    owner_scope = _scope_id_of(scope, owner)
    for mutation in _rebinding_mutations(scope, name):
        if mutation.name is not None and mutation.name != name:
            continue
        if mutation.name is None and not mutation.native:
            # 普通对象/局部 mapping 的未知 key 写入不能重绑一个本地名字。
            continue
        if owner_scope not in (mutation.scope_id, mutation.affected_scope_id):
            continue
        return True
    return False


def _name_tainted(scope: _Scope, name: str, owner: ast.AST | None = None) -> bool:
    """名字被 rebind/conditional/alias/native patch/unproven 污染就不是证明。"""
    events = _name_events(scope, name, owner)
    if len(events) != 1:
        return True
    event = events[0]
    if event.conditional or event.unproven:
        return True
    if event.kind in {"import", "import_from"} and event.import_source is None:
        return True
    if _name_mutated(scope, name, owner):
        return True
    if _rooted_identity_mutated(scope, name, owner):
        return True
    owner_scope = _scope_id_of(scope, owner)
    if owner_scope is not None:
        dangerous = {
            "dynamic_execution",
            "dynamic_import",
            "fast_locals_not_rebinding",
            "unproven_object_namespace",
            "conditional_binding_unresolved",
            "star_import",
        }
        if any(item.reason in dangerous for item in scope.inventory.unproven(owner_scope)):
            return True
    return False


def _local_value_nodes(
    scope: _Scope, owner: ast.FunctionDef | ast.AsyncFunctionDef | None, name: str
) -> list[ast.expr] | None:
    """inventory 的唯一非条件 value binding；rebind/conditional/unproven 返回 None。"""
    if owner is None:
        return None
    all_events = _name_events(scope, name, owner, value_only=False)
    if any(event.kind in {"aug_assign", "delete"} for event in all_events):
        return None
    events = _name_events(scope, name, owner)
    if len(events) != 1:
        return None
    event = events[0]
    if event.unproven or event.value_node is None:
        return None
    # bounded：同一函数/循环内的条件赋值在这里作为候选值事实使用；分支支配
    # 由调用点的结构化 SQL 分类兜底，不把 conditional 直接当安全 bool。
    if _name_mutated(scope, name, owner):
        return None
    return [event.value_node]


def _module_import_event(scope: _Scope, local: str, module: str, name: str | None) -> bool:
    """literal import 唯一绑定（module 或函数内 import 均可），且未被 rebind/patch。"""
    events = [
        event
        for inventory_scope in scope.inventory.scopes()
        for event in scope.inventory.bindings(local, inventory_scope.scope_id)
    ]
    if len(events) != 1:
        return False
    event = events[0]
    if event.kind not in {"import", "import_from"}:
        return False
    if event.import_source != module or event.imported_name != name:
        return False
    if event.conditional or event.unproven:
        return False
    for mutation in _rebinding_mutations(scope, local):
        if mutation.name in {None, local} and mutation.native:
            return False
    return not _rooted_identity_mutated(scope, local)


def _import_patched(scope: _Scope, *locals_: str) -> bool:
    return any(_name_tainted(scope, name) for name in locals_)


_NATIVE_MEMBERS = frozenset(
    {
        "date",
        "datetime",
        "fromisoformat",
        "isoformat",
        "strptime",
        "today",
        "now",
        "utcnow",
        "connect",
        "Connection",
        "Path",
    }
)


def _is_native_slot(expr: ast.expr, names: set[str]) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in names
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "vars"
        and len(expr.args) == 1
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id in names
    ):
        return True
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "getattr"
        and len(expr.args) >= 2
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id in names
        and isinstance(expr.args[1], ast.Constant)
        and expr.args[1].value == "__dict__"
    ):
        return True
    return (
        isinstance(expr, ast.Attribute)
        and expr.attr == "__dict__"
        and isinstance(expr.value, ast.Name)
        and expr.value.id in names
    )


def _call_argument_bindings(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    call: ast.Call,
    *,
    skip_first: bool = False,
) -> dict[str, ast.expr] | None:
    """把一次调用按形参位置/keyword/default 映射成实际实参 source。

    只接受可静态枚举的形状：positional、keyword、literal dict 的 ** 展开、函数
    default。Starred 实参、未知 ** 展开、重复/未知 keyword、缺必填参数一律 None
    （调用方必须按 Unsupported 处理，不得用位置 index 猜语义）。
    """
    positional = [argument.arg for argument in function.args.posonlyargs + function.args.args]
    keyword_only = [argument.arg for argument in function.args.kwonlyargs]
    kwarg_name = function.args.kwarg.arg if function.args.kwarg is not None else None
    # *args 交织无法按声明位置归属实参 source，保持 fail closed。
    if function.args.vararg is not None:
        return None
    if skip_first:
        if not positional:
            return None
        positional = positional[1:]
    defaults = function.args.defaults
    positional_defaults: dict[str, ast.expr] = {}
    if defaults:
        default_names = positional[len(positional) - len(defaults) :]
        for name, default in zip(default_names, defaults, strict=False):
            positional_defaults[name] = default
    keyword_defaults = {
        name: default
        for name, default in zip(keyword_only, function.args.kw_defaults, strict=False)
        if default is not None
    }
    bindable = positional + keyword_only
    bound: dict[str, ast.expr] = {}
    extra_keywords: dict[str, ast.expr] = {}
    for position, argument in enumerate(call.args):
        if isinstance(argument, ast.Starred) or position >= len(positional):
            return None
        name = positional[position]
        if name in bound:
            return None
        bound[name] = argument
    for keyword in call.keywords:
        if keyword.arg is None:
            if not isinstance(keyword.value, ast.Dict):
                return None
            for key, value in zip(keyword.value.keys, keyword.value.values, strict=False):
                if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                    return None
                if value is None or key.value in bound or key.value in extra_keywords:
                    return None
                if key.value in bindable:
                    bound[key.value] = value
                elif kwarg_name is not None:
                    extra_keywords[key.value] = value
                else:
                    return None
            continue
        if keyword.arg in bound or keyword.arg in extra_keywords:
            return None
        if keyword.arg in bindable:
            bound[keyword.arg] = keyword.value
        elif kwarg_name is not None:
            extra_keywords[keyword.arg] = keyword.value
        else:
            return None
    for name in bindable:
        if name in bound:
            continue
        default = positional_defaults.get(name) or keyword_defaults.get(name)
        if default is None:
            return None
        bound[name] = default
    if kwarg_name is not None:
        # **kwargs 容器按 keyword key 映射到 actual source（含 literal dict ** 展开）。
        bound[kwarg_name] = ast.Dict(
            keys=[ast.Constant(value=key) for key in extra_keywords],
            values=list(extra_keywords.values()),
        )
    elif extra_keywords:
        return None
    return bound


def _bound_literal_sources(
    expr: ast.expr, mapping: dict[str, ast.expr], tree: ast.Module
) -> list[str] | None:
    """在形参绑定 map 上把表达式解释成可能的 literal 字符串；不可证则 None。"""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return [expr.value]
    if isinstance(expr, ast.Name):
        if expr.id in mapping:
            return _bound_literal_sources(mapping[expr.id], mapping, tree)
        values: list[str] = []
        for item in ast.walk(tree):
            if isinstance(item, (ast.Assign, ast.AnnAssign)):
                targets = item.targets if isinstance(item, ast.Assign) else [item.target]
                if any(isinstance(target, ast.Name) and target.id == expr.id for target in targets):
                    if not (
                        isinstance(item.value, ast.Constant)
                        and isinstance(item.value.value, str)
                    ):
                        return None
                    values.append(item.value.value)
        return values or None
    if isinstance(expr, ast.Subscript):
        keys = _bound_literal_sources(expr.slice, mapping, tree)
        if keys is None:
            return None
        if isinstance(expr.value, ast.Name) and expr.value.id in mapping:
            base = mapping[expr.value.id]
            if isinstance(base, ast.Dict):
                result: list[str] = []
                for key, value in zip(base.keys, base.values, strict=False):
                    if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                        return None
                    if key.value in keys:
                        got = _bound_literal_sources(value, mapping, tree)
                        if got is None:
                            return None
                        result.extend(got)
                return result or None
        return None
    if isinstance(expr, ast.IfExp):
        left = _bound_literal_sources(expr.body, mapping, tree)
        right = _bound_literal_sources(expr.orelse, mapping, tree)
        if left is None or right is None:
            return None
        return left + right
    return None


def _bound_source_exprs(
    expr: ast.expr,
    mapping: dict[str, ast.expr],
    tree: ast.Module,
    aliases: dict[str, str] | None = None,
) -> list[ast.expr] | None:
    """在形参绑定 map 上把表达式解释成实际实参 source 表达式；不可证则 None。

    aliases 是 helper 内形参 alias -> 根形参名；Attribute 链按根形参实参
    重建 source（module.Path.resolve 之类深 member 也归因到真实实参）。
    """
    if isinstance(expr, ast.Name):
        actual = mapping.get(expr.id)
        if actual is not None:
            return [actual]
        root = (aliases or {}).get(expr.id)
        if root is not None and root in mapping:
            return [mapping[root]]
        return None
    if isinstance(expr, ast.Attribute):
        bases = _bound_source_exprs(expr.value, mapping, tree, aliases)
        if bases is None:
            return None
        return [ast.Attribute(value=base, attr=expr.attr, ctx=expr.ctx) for base in bases]
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "get"
        and expr.args
    ):
        # dict.get(literal_key[, default])：同 literal key 读取 + 真实 default source。
        bases = _bound_source_exprs(expr.func.value, mapping, tree, aliases)
        keys = _bound_literal_sources(expr.args[0], mapping, tree)
        if bases is None or keys is None:
            return None
        default_expr = expr.args[1] if len(expr.args) > 1 else None
        result: list[ast.expr] = []
        for base in bases:
            if not isinstance(base, ast.Dict):
                return None
            matched = False
            for key, value in zip(base.keys, base.values, strict=False):
                if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                    return None
                if key.value in keys:
                    result.append(value)
                    matched = True
            if not matched:
                if default_expr is None:
                    return None
                result.append(default_expr)
        return result or None
    if isinstance(expr, ast.Subscript):
        bases = _bound_source_exprs(expr.value, mapping, tree, aliases)
        if bases is None:
            return None
        keys = _bound_literal_sources(expr.slice, mapping, tree)
        if keys is None:
            return None
        result: list[ast.expr] = []
        for base in bases:
            if not isinstance(base, ast.Dict):
                return None
            matched = False
            for key, value in zip(base.keys, base.values, strict=False):
                if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                    return None
                if key.value in keys:
                    result.append(value)
                    matched = True
            if not matched:
                return None
        return result
    if isinstance(expr, ast.IfExp):
        left = _bound_source_exprs(expr.body, mapping, tree, aliases)
        right = _bound_source_exprs(expr.orelse, mapping, tree, aliases)
        if left is None or right is None:
            return None
        return left + right
    return None


def _native_patched_tree(
    tree: ast.Module,
    inventory: BindingInventory,
    imports: dict[str, _Import],
    module_names: set[str],
    members: frozenset[str] = _NATIVE_MEMBERS,
    force_closure: bool = False,
    cache: dict[_NativePatchedCacheKey, bool] | None = None,
) -> bool:
    """同一次 proof 内按 _Scope snapshot + 豁免上下文复用 native 判断。

    cache 只由持有相应 AST/inventory snapshot 的 _Scope 传入；raw 异构调用
    （不同 inventory/source）不共用。键含 module_names/members/force_closure 与
    _readonly_chain_call_ids/_file_export_call_ids，candidate 临时豁免阶段的结果
    不会在 restore/final 阶段被重放。每 _Scope 有界：超限后继续计算但不新增条目。
    """
    if cache is None:
        return _compute_native_patched_tree(
            tree, inventory, imports, module_names, members, force_closure
        )
    chain_ids, export_ids, write_connect_ids = _exemption_context(tree)
    key: _NativePatchedCacheKey = (
        frozenset(module_names),
        frozenset(members),
        force_closure,
        chain_ids,
        export_ids,
        write_connect_ids,
    )
    cached = cache.get(key)
    if cached is not None:
        return cached
    result = _compute_native_patched_tree(
        tree, inventory, imports, module_names, members, force_closure
    )
    if len(cache) < _NATIVE_PATCHED_CACHE_BUDGET:
        cache[key] = result
    return result


def _compute_native_patched_tree(
    tree: ast.Module,
    inventory: BindingInventory,
    imports: dict[str, _Import],
    module_names: set[str],
    members: frozenset[str] = _NATIVE_MEMBERS,
    force_closure: bool = False,
) -> bool:
    """真实 native source：只从 literal import 的名字及其 vars()/__dict__ alias 出发。"""
    # 已证 readonly query chain 的具体 call 节点（SQL 文本事实逐值证明为
    # select/readonly_pragma、单句、main only；receiver 只读性仍 caller-owned）。
    # 只有 prove_strict_select_cursor/_readonly_chain_facts 全部事实成立时才登记，
    # 任何未知 binding/hole 都不会进入这个集合（fail closed）。
    # 两个独立的有界豁免集合：query chain 的临时/最终事实 + 文件 artifact 的已证事实。
    # 二者不共享写入路径，避免 chain 临时计算覆盖/清除 export 已证 IDs。
    chain_exempt = frozenset(
        getattr(tree, "_readonly_chain_call_ids", frozenset())
    ) | frozenset(getattr(tree, "_file_export_call_ids", frozenset()))
    # 只豁免由 prove_schema_init_fresh_store 逐节点证明过的 fresh destination
    # duckdb.connect 调用；不按模块名/成员名整体放行 connect。
    chain_exempt = chain_exempt | frozenset(
        getattr(tree, "_write_connect_call_ids", frozenset())
    )
    names = {
        local
        for local, entry in imports.items()
        if entry.module in module_names or (entry.name and entry.module in module_names)
    }
    if not names and not force_closure:
        return False
    aliases: set[str] = set()
    source_slots = {f"vars({name})" for name in names} | {f"{name}.__dict__" for name in names}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif (isinstance(node, ast.AnnAssign) and node.value is not None) or isinstance(
                node, ast.NamedExpr
            ):
                targets, value = [node.target], node.value
            if value is None:
                continue
            rooted = (
                (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id == "vars"
                    and len(value.args) == 1
                    and isinstance(value.args[0], ast.Name)
                    and value.args[0].id in names
                )
                or (
                    isinstance(value, ast.Attribute)
                    and value.attr == "__dict__"
                    and isinstance(value.value, ast.Name)
                    and value.value.id in names
                )
                or (isinstance(value, ast.Name) and value.id in aliases)
            )
            if not rooted:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in aliases:
                    aliases.add(target.id)
                    changed = True
    # Bounded file-local taint: an expression may still denote a native module
    # namespace/mapping if it is vars()/__dict__/getattr(x, "__dict__"), a container
    # holding one, a field/attribute path, or a helper return that carries one.
    # Anything not proven to be a fresh plain data map stays "not plain" so a dynamic
    # key or protected member write through it cannot be waved through by receiver name.
    local_functions = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    # 结构已证的 quoted identifier helper：其 body 是按字节模板验证过的字符串拼接，
    # 内部对未注解参数的 .replace 等纯字符串操作不构成 native namespace 写。
    quoted_helper_names: set[str] = set(_quoted_identifier_helpers(tree))
    containers: set[str] = set()
    extra_slots: set[str] = set()
    tainted: set[str] = set(aliases)
    helper_returns: set[str] = set()

    def _value_tainted(expr: ast.expr | None) -> bool:
        if expr is None:
            return False
        if _is_native_slot(expr, names):
            return True
        if ast.unparse(expr) in tainted:
            return True
        if isinstance(expr, ast.Subscript):
            # 明确 slice copy（ns[:]）产生新容器，改写 copy 本身不改原 namespace。
            if isinstance(expr.slice, ast.Slice):
                return False
            return _value_tainted(expr.value)
        if isinstance(expr, ast.Attribute):
            return _value_tainted(expr.value)
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Name) and expr.func.id in helper_returns:
                return True
            # 明确 outer copy（list(ns)/ns.copy()/sorted(ns)）是本地新容器；只有
            # copy 自身被改写才是安全的，共享元素另由 registry provenance 处理。
            if (
                isinstance(expr.func, ast.Name)
                and expr.func.id in {"list", "tuple", "set", "frozenset", "dict", "sorted", "reversed"}
                and len(expr.args) == 1
                and not expr.keywords
            ):
                return False
            if isinstance(expr.func, ast.Attribute) and expr.func.attr == "copy" and not expr.args:
                return False
            return any(_value_tainted(argument) for argument in expr.args)
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return any(_value_tainted(element) for element in expr.elts)
        if isinstance(expr, ast.Dict):
            return any(_value_tainted(value) for value in expr.values)
        if isinstance(expr, ast.Starred):
            return _value_tainted(expr.value)
        if isinstance(expr, ast.IfExp):
            return _value_tainted(expr.body) or _value_tainted(expr.orelse)
        if isinstance(expr, ast.BoolOp):
            return any(_value_tainted(value) for value in expr.values)
        return False

    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr, ast.AugAssign)):
                targets, value = [node.target], node.value
            if value is not None and _value_tainted(value):
                for target in targets:
                    text = ast.unparse(target)
                    if text not in tainted:
                        tainted.add(text)
                        if isinstance(target, ast.Name):
                            containers.add(target.id)
                        changed = True
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _CONTAINER_MUTATORS
                and any(_value_tainted(argument) for argument in node.args)
            ):
                text = ast.unparse(node.func.value)
                if text not in tainted:
                    tainted.add(text)
                    if isinstance(node.func.value, ast.Name):
                        containers.add(node.func.value.id)
                    changed = True
        for helper_name, helper in local_functions.items():
            if helper_name in helper_returns:
                continue
            for item in ast.walk(helper):
                if isinstance(item, ast.Return) and _value_tainted(item.value):
                    helper_returns.add(helper_name)
                    changed = True
                    break
    extra_slots.update(text for text in tainted if "." in text)
    slots = aliases | source_slots | extra_slots | tainted
    registry_facts: _ImportRegistryFacts | None = None
    for mutation in inventory.mutations():
        if mutation.base not in slots:
            continue
        # sys.path/meta_path 等 import-resolution registry 由 F7 guard（含 canonical
        # bootstrap 例外）负责；它不是 native module member 的 patch。
        node = mutation.node
        receiver: ast.expr | None = None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            receiver = node.func.value
        elif isinstance(node, ast.Attribute):
            receiver = node.value
        if receiver is not None:
            if registry_facts is None:
                registry_facts = _ImportRegistryFacts(tree)
            if registry_facts.resolve(receiver) is not None:
                continue
        if mutation.name is None or mutation.name in members:
            return True

    def plain_data_base(expr: ast.expr) -> bool:
        if _value_tainted(expr):
            return False
        if isinstance(expr, (ast.Dict, ast.List, ast.Set, ast.Tuple, ast.DictComp, ast.ListComp, ast.SetComp)):
            return True
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id in {"dict", "list", "set"}
        ):
            return True
        text = ast.unparse(expr)
        if text in slots:
            return False
        root = expr
        while isinstance(root, (ast.Subscript, ast.Attribute)):
            root = root.value
        root_text = root.id if isinstance(root, ast.Name) else text
        assigned: list[ast.expr] = []
        for item in ast.walk(tree):
            if isinstance(item, (ast.Assign, ast.AnnAssign)):
                item_targets = item.targets if isinstance(item, ast.Assign) else [item.target]
                if (
                    any(ast.unparse(target) == root_text for target in item_targets)
                    and item.value is not None
                ):
                    assigned.append(item.value)
        if not assigned:
            return False
        for value in assigned:
            if _value_tainted(value):
                return False
            if isinstance(value, (ast.Dict, ast.List, ast.Set, ast.Tuple, ast.DictComp, ast.ListComp, ast.SetComp)):
                continue
            if (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id in {"dict", "list", "set"}
            ):
                continue
            return False
        return True

    def _root_param(expr: ast.expr) -> str | None:
        while True:
            if isinstance(expr, (ast.Subscript, ast.Attribute)):
                expr = expr.value
                continue
            if (
                isinstance(expr, ast.Call)
                and isinstance(expr.func, ast.Attribute)
                and expr.func.attr == "get"
                and expr.args
            ):
                expr = expr.func.value
                continue
            break
        return expr.id if isinstance(expr, ast.Name) else None

    def _mentions_param(expr: ast.expr, param_names: set[str]) -> bool:
        return any(
            isinstance(node, ast.Name) and node.id in param_names for node in ast.walk(expr)
        )

    # 本地函数对象 alias：唯一真实 FunctionDef binding 才可用于实参归属；
    # 条件/重绑/未知函数值/factory 视为不可证明，对相关调用 fail closed。
    function_aliases: dict[str, str] = {}
    top_level_assigns: set[int] = set()
    for container in [tree, *local_functions.values()]:
        for statement in getattr(container, "body", []):
            if isinstance(statement, ast.Assign):
                top_level_assigns.add(id(statement))
    for item in ast.walk(tree):
        if not isinstance(item, ast.Assign) or len(item.targets) != 1:
            continue
        target = item.targets[0]
        value = item.value
        if not isinstance(target, ast.Name) or not isinstance(value, ast.Name):
            continue
        resolved = None
        if value.id in local_functions:
            resolved = value.id
        elif value.id in function_aliases:
            resolved = function_aliases[value.id]
        if resolved is None:
            continue
        occurrences = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(isinstance(candidate, ast.Name) and candidate.id == target.id for candidate in node.targets)
        ]
        if len(occurrences) == 1 and id(item) in top_level_assigns:
            function_aliases[target.id] = resolved
        else:
            function_aliases[target.id] = ""
    changed = True
    while changed:
        changed = False
        for item in ast.walk(tree):
            if not isinstance(item, ast.Assign) or len(item.targets) != 1:
                continue
            target = item.targets[0]
            value = item.value
            if (
                isinstance(target, ast.Name)
                and isinstance(value, ast.Name)
                and value.id in function_aliases
                and function_aliases[value.id]
                and target.id not in function_aliases
            ):
                function_aliases[target.id] = function_aliases[value.id]
                changed = True

    mutation_methods = {
        "update",
        "setdefault",
        "__setitem__",
        "__setattr__",
        "clear",
        "pop",
        "popitem",
    }
    # callable 来源不能沿 unique binding 证明 exact function object 时，调用一律
    # Unsupported；不做 prefix/name/constructor string 推断。只保留 direct/literal
    # alias 与真实 builtins/定义。
    parameter_names: set[str] = set()
    for helper in local_functions.values():
        for argument in helper.args.posonlyargs + helper.args.args + helper.args.kwonlyargs:
            parameter_names.add(argument.arg)
        if helper.args.vararg is not None:
            parameter_names.add(helper.args.vararg.arg)
        if helper.args.kwarg is not None:
            parameter_names.add(helper.args.kwarg.arg)
    unknown_callee_names: set[str] = set()
    for item in ast.walk(tree):
        value: ast.expr | None = None
        targets: list[ast.expr] = []
        if isinstance(item, ast.Assign):
            targets, value = list(item.targets), item.value
        elif isinstance(item, ast.NamedExpr):
            targets, value = [item.target], item.value
        if value is None:
            continue
        assigned_names: set[str] = set()
        for target in targets:
            for node in ast.walk(target):
                if isinstance(node, ast.Name):
                    assigned_names.add(node.id)
        if not assigned_names:
            continue
        risky = any(
            isinstance(node, ast.Name)
            and (node.id in local_functions or node.id in function_aliases)
            for node in ast.walk(value)
        ) or isinstance(
            value, (ast.IfExp, ast.Call, ast.Lambda, ast.Subscript, ast.Dict, ast.List, ast.Tuple)
        )
        if risky and not isinstance(value, ast.Name):
            unknown_callee_names.update(assigned_names)
        if isinstance(item, ast.NamedExpr):
            unknown_callee_names.update(assigned_names)
    for item in ast.walk(tree):
        if not isinstance(item, ast.Call):
            continue
        callee = item.func
        if isinstance(callee, ast.Name):
            if callee.id in unknown_callee_names and callee.id not in local_functions:
                return True
            if (
                callee.id in parameter_names
                and callee.id not in local_functions
                and callee.id not in _PURE_BUILTINS
            ):
                return True
        elif isinstance(callee, ast.Subscript):
            if any(
                isinstance(node, ast.Name) and node.id in local_functions
                for node in ast.walk(callee)
            ):
                return True
        elif isinstance(callee, ast.Call):
            if (
                isinstance(callee.func, ast.Name)
                and callee.func.id == "getattr"
                and len(callee.args) >= 2
                and isinstance(callee.args[0], ast.Name)
                and callee.args[0].id == "builtins"
            ):
                return True
        elif isinstance(callee, (ast.IfExp, ast.NamedExpr, ast.Lambda)):
            return True

    # 本地 helper 通过形参（含 **kwargs 容器 slot）写 member/容器时，按 callsite
    # positional/keyword/default/literal-dict-** 的实际 source 归属；不可证即
    # 调用侧明确 Unsupported，不得因 None 跳过 native 检查。
    for helper in local_functions.values():
        params = {
            argument.arg
            for argument in helper.args.posonlyargs + helper.args.args + helper.args.kwonlyargs
        }
        if helper.args.kwarg is not None:
            params.add(helper.args.kwarg.arg)
        sites: list[tuple[str, ast.expr, ast.expr | None, str | None]] = []
        for node in ast.walk(helper):
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Subscript) and _mentions_param(
                        target.value, params
                    ):
                        sites.append(("subscript", target.value, target.slice, None))
                    elif (
                        isinstance(target, ast.Attribute)
                        and target.attr in members
                        and _mentions_param(target.value, params)
                    ):
                        sites.append(("member", target.value, None, target.attr))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in mutation_methods
                and _mentions_param(node.func.value, params)
            ):
                sites.append(("mutate", node.func.value, None, node.func.attr))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in params
            ):
                sites.append(("callee", node.func, None, node.func.id))
        if not sites:
            continue
        is_method = bool(helper.args.posonlyargs or helper.args.args) and (
            helper.args.posonlyargs + helper.args.args
        )[0].arg in {"self", "cls"}
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Name) and call.func.id in function_aliases:
                mapped = function_aliases[call.func.id]
                if mapped == "":
                    # alias 条件/重绑/未知函数值：不能证明是否到达该 helper。
                    return True
                if mapped != helper.name:
                    continue
                call_first = False
            elif isinstance(call.func, ast.Name) and call.func.id == helper.name:
                call_first = False
            elif (
                isinstance(call.func, ast.Attribute)
                and call.func.attr == helper.name
                and is_method
            ):
                call_first = True
            else:
                continue
            mapping = _call_argument_bindings(helper, call, skip_first=call_first)
            if mapping is None:
                # dynamic ** 展开/冲突/*args 交织/未知 keyword：实参来源不可归属。
                return True
            for kind, base_expr, key_expr, _member in sites:
                sources = _bound_source_exprs(base_expr, mapping, tree)
                if sources is None:
                    return True
                if kind == "callee":
                    actual = sources[0] if len(sources) == 1 else None
                    if actual is None:
                        return True
                    if isinstance(actual, ast.Name) and (
                        actual.id in local_functions or actual.id in function_aliases
                    ):
                        target_helper = function_aliases.get(actual.id, actual.id)
                        if target_helper in local_functions:
                            return True
                        continue
                    if isinstance(actual, ast.Name) and actual.id in _PURE_BUILTINS:
                        continue
                    return True
                if kind in {"member", "mutate"}:
                    if any(not plain_data_base(source) for source in sources):
                        return True
                    continue
                keys = (
                    _bound_literal_sources(key_expr, mapping, tree)
                    if key_expr is not None
                    else None
                )
                if keys is None:
                    return True
                if any(key in members for key in keys) and any(
                    not plain_data_base(source) for source in sources
                ):
                    return True

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Subscript):
                    base_ok = (
                        (
                            isinstance(target.value, ast.Name)
                            and (target.value.id in slots or target.value.id in containers)
                        )
                        or (
                            isinstance(target.value, ast.Call)
                            and isinstance(target.value.func, ast.Name)
                            and target.value.func.id == "vars"
                            and target.value.args
                            and isinstance(target.value.args[0], ast.Name)
                            and target.value.args[0].id in names
                        )
                        or ast.unparse(target.value) in slots
                        or _value_tainted(target.value)
                    )
                    if not base_ok:
                        key = target.slice
                        dynamic_key = not isinstance(key, ast.Constant)
                        constant_member = (
                            isinstance(key, ast.Constant)
                            and isinstance(key.value, str)
                            and key.value in members
                        )
                        if (
                            constant_member
                            or (dynamic_key and isinstance(target.value, ast.Attribute))
                        ) and not plain_data_base(target.value):
                            return True
                        continue
                    key = target.slice
                    if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                        return True
                    if key.value in members:
                        return True
                if isinstance(target, ast.Attribute) and target.attr in members:
                    if isinstance(target.value, ast.Name) and (
                        target.value.id in slots
                        or target.value.id in names
                        or target.value.id in containers
                    ):
                        return True
                    if ast.unparse(target.value) in slots:
                        return True
                    if not plain_data_base(target.value):
                        return True
        if isinstance(node, ast.Call):
            for argument in node.args:
                if (
                    isinstance(argument, ast.Call)
                    and isinstance(argument.func, ast.Name)
                    and argument.func.id == "vars"
                    and len(argument.args) == 1
                    and isinstance(argument.args[0], ast.Name)
                    and argument.args[0].id in names
                ):
                    return True
                if (
                    isinstance(argument, ast.Attribute)
                    and argument.attr == "__dict__"
                    and isinstance(argument.value, ast.Name)
                    and argument.value.id in names
                ):
                    return True
                if isinstance(argument, ast.Name) and argument.id in aliases:
                    return True

    # native module/source 身份失效：按 call 型处理 setattr / bound __setattr__ /
    # __setitem__ / update。receiver 必须是真正 plain-data map 才放行；update 的
    # 参数票据按 literal/proven key 分析，未知 key 立即 Unsupported；不能把
    # len(args)>=2 当成所有 setter 的统一判据。
    setattr_aliases = {"setattr"}
    # 真正的 builtins module identity：literal import（含 as alias）、ImportFrom
    # builtins.setattr（含 as alias）与 Name alias 链，不用字符串相等判断。
    for local_name, entry in imports.items():
        if entry.module == "builtins" and entry.name == "setattr":
            setattr_aliases.add(local_name)
    builtins_refs = {"builtins"}
    for local_name, entry in imports.items():
        if entry.module == "builtins" and entry.name is None:
            builtins_refs.add(local_name)
    changed = True
    while changed:
        changed = False
        for item in ast.walk(tree):
            if not isinstance(item, ast.Assign):
                continue
            value = item.value
            if (
                len(item.targets) == 1
                and isinstance(item.targets[0], ast.Name)
                and isinstance(value, ast.Name)
                and value.id in builtins_refs
                and item.targets[0].id not in builtins_refs
            ):
                builtins_refs.add(item.targets[0].id)
                changed = True
            is_setattr = (isinstance(value, ast.Name) and value.id in setattr_aliases) or (
                isinstance(value, ast.Attribute)
                and value.attr == "setattr"
                and isinstance(value.value, ast.Name)
                and value.value.id in builtins_refs
            )
            if not is_setattr:
                continue
            for target in item.targets:
                if isinstance(target, ast.Name) and target.id not in setattr_aliases:
                    setattr_aliases.add(target.id)
                    changed = True

    bound_callables: dict[str, tuple[str, ast.expr]] = {}
    for item in ast.walk(tree):
        if not isinstance(item, ast.Assign):
            continue
        value = item.value
        if not (isinstance(value, ast.Attribute) and _value_tainted(value.value)):
            continue
        kind = {
            "__setattr__": "setattr",
            "__setitem__": "setitem",
            "update": "update",
            "setdefault": "setdefault",
        }.get(value.attr, "")
        if not kind:
            continue
        for target in item.targets:
            if isinstance(target, ast.Name):
                bound_callables[target.id] = (kind, value.value)
    changed = True
    while changed:
        changed = False
        for item in ast.walk(tree):
            if not isinstance(item, ast.Assign) or len(item.targets) != 1:
                continue
            target = item.targets[0]
            value = item.value
            if (
                isinstance(target, ast.Name)
                and isinstance(value, ast.Name)
                and value.id in bound_callables
                and target.id not in bound_callables
            ):
                bound_callables[target.id] = bound_callables[value.id]
                changed = True

    # plain data map 的 bound method（data.update/get/...）不是 native callable；
    # 允许其 alias 作为 callee，仍由 plain_data_base 约束 receiver 是 fresh data。
    plain_bound_aliases: set[str] = set()
    for item in ast.walk(tree):
        if not isinstance(item, ast.Assign) or len(item.targets) != 1:
            continue
        target, value = item.targets[0], item.value
        if not isinstance(target, ast.Name):
            continue
        if isinstance(value, ast.Attribute) and value.attr in {
            "update",
            "setdefault",
            "get",
            "pop",
            "popitem",
            "append",
            "add",
            "discard",
            "remove",
            "extend",
            "insert",
            "clear",
            "copy",
            "sort",
            "reverse",
            "keys",
            "values",
            "items",
            "__setitem__",
            "__setattr__",
            "__getitem__",
        } and plain_data_base(value.value):
            plain_bound_aliases.add(target.id)
    changed = True
    while changed:
        changed = False
        for item in ast.walk(tree):
            if not isinstance(item, ast.Assign) or len(item.targets) != 1:
                continue
            target, value = item.targets[0], item.value
            if (
                isinstance(target, ast.Name)
                and isinstance(value, ast.Name)
                and value.id in plain_bound_aliases
                and target.id not in plain_bound_aliases
            ):
                plain_bound_aliases.add(target.id)
                changed = True

    def _literal_keys(expr: ast.expr) -> list[str] | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return [expr.value]
        if isinstance(expr, ast.Name):
            keys: list[str] = []
            found = False
            for candidate in ast.walk(tree):
                if not isinstance(candidate, (ast.Assign, ast.AnnAssign)):
                    continue
                targets = (
                    candidate.targets
                    if isinstance(candidate, ast.Assign)
                    else [candidate.target]
                )
                if not any(
                    isinstance(target, ast.Name) and target.id == expr.id for target in targets
                ):
                    continue
                found = True
                source = candidate.value
                sub = _literal_keys(source) if source is not None else None
                if sub is None:
                    return None
                keys.extend(sub)
            return keys if found else None
        if isinstance(expr, ast.Dict):
            keys = []
            for key in expr.keys:
                if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                    return None
                keys.append(key.value)
            return keys
        return None

    def _unsafe_keys(keys: list[str] | None) -> bool:
        return keys is None or any(key in members for key in keys)

    native_ref_names = set(names) | set(builtins_refs)

    def _module_dict_ref(expr: ast.expr) -> bool:
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "vars"
            and len(expr.args) == 1
            and isinstance(expr.args[0], ast.Name)
            and expr.args[0].id in native_ref_names
        ):
            return True
        if (
            isinstance(expr, ast.Attribute)
            and expr.attr == "__dict__"
            and isinstance(expr.value, ast.Name)
            and expr.value.id in native_ref_names
        ):
            return True
        return (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "getattr"
            and len(expr.args) >= 2
            and isinstance(expr.args[0], ast.Name)
            and expr.args[0].id in native_ref_names
            and isinstance(expr.args[1], ast.Constant)
            and expr.args[1].value == "__dict__"
        )

    native_member_values: set[str] = set()
    changed = True
    while changed:
        changed = False
        for item in ast.walk(tree):
            if not isinstance(item, ast.Assign) or len(item.targets) != 1:
                continue
            target = item.targets[0]
            value = item.value
            if not isinstance(target, ast.Name):
                continue
            is_member = (
                isinstance(value, ast.Subscript) and _module_dict_ref(value.value)
            )
            if is_member and target.id not in native_member_values:
                native_member_values.add(target.id)
                changed = True

    # native module dict source-taint 固定点：module/builtins 的 Name alias、
    # 容器元素、vars()/__dict__/getattr(dict) 派生 dict source；dict 的任意
    # subscript/member choice 与 .get 都产出未证 native member callable，提取值
    # 沿 Assign/AnnAssign/Name alias 链继续 taint。plain literal dict 不是 source。
    local_class_defs = {
        node.name: node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
    }
    # 实例来源：Assign/AnnAssign/NamedExpr 全形式；同一名字既有本地类实例又有
    # 其它来源即 ambiguous（字段类型 unknown，后续 fail-closed 处理）。
    instance_values: dict[str, list[ast.expr]] = {}
    for item in ast.walk(tree):
        targets_list: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(item, ast.Assign):
            targets_list, value = list(item.targets), item.value
        elif isinstance(item, (ast.AnnAssign, ast.NamedExpr)) and item.value is not None:
            targets_list, value = [item.target], item.value
        else:
            continue
        for target in targets_list:
            if isinstance(target, ast.Name):
                instance_values.setdefault(target.id, []).append(value)

    # 可变 ModuleType / 动态 import 出来的 module 不是 plain data：构造、别名、
    # 字段传递整条链都按 module-like 看待，否则未知 receiver 的属性写入会绕过
    # native namespace 检查（task-141 反例：可变 ModuleType 被真实改写）。
    _MODULE_FACTORY_NAMES = frozenset({"types.ModuleType", "importlib.import_module"})
    module_like_names: set[str] = set()

    def _is_module_factory_call(expr: ast.expr) -> bool:
        return isinstance(expr, ast.Call) and _call_name(expr.func, imports) in _MODULE_FACTORY_NAMES

    module_like_functions: set[str] = set()

    def _module_like(expr: ast.expr | None) -> bool:
        if expr is None:
            return False
        if isinstance(expr, ast.Name):
            return expr.id in module_like_names
        if isinstance(expr, ast.Attribute):
            return expr.attr == "__dict__" or _module_like(expr.value)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            return expr.func.id in module_like_functions
        return _is_module_factory_call(expr)

    def _imported_call(expr: ast.expr) -> bool:
        """imported module/class 的构造/工厂调用本身不是 namespace 写。"""
        if not isinstance(expr, ast.Call):
            return False
        root: ast.expr = expr.func
        while isinstance(root, ast.Attribute):
            root = root.value
        return isinstance(root, ast.Name) and root.id in imports

    changed = True
    while changed:
        changed = False
        for item in ast.walk(tree):
            targets_list: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(item, ast.Assign):
                targets_list, value = list(item.targets), item.value
            elif isinstance(item, (ast.AnnAssign, ast.NamedExpr)) and item.value is not None:
                targets_list, value = [item.target], item.value
            if value is None:
                continue
            if _module_like(value):
                for target in targets_list:
                    if isinstance(target, ast.Name) and target.id not in module_like_names:
                        module_like_names.add(target.id)
                        changed = True
        for helper_name, helper in local_functions.items():
            if helper_name in module_like_functions:
                continue
            if any(
                isinstance(item, ast.Return) and _module_like(item.value)
                for item in ast.walk(helper)
            ):
                module_like_functions.add(helper_name)
                changed = True

    def _instance_class(expr: ast.expr, depth: int = 0) -> str:
        if depth > 4:
            return ""
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id in local_class_defs
        ):
            return expr.func.id
        if isinstance(expr, ast.Name):
            if expr.id in local_class_defs:
                return expr.id
            values = instance_values.get(expr.id)
            if not values:
                return ""
            classes = {_instance_class(value, depth + 1) for value in values}
            resolved = {name for name in classes if name}
            if not resolved:
                return ""
            if "" in classes or len(resolved) > 1:
                return "<ambiguous>"
            return next(iter(resolved))
        return ""

    parameter_class_map: dict[str, str] = {}
    parameter_classes: dict[str, set[str]] = {}
    for helper in local_functions.values():
        for argument in helper.args.posonlyargs + helper.args.args + helper.args.kwonlyargs:
            annotation = argument.annotation
            if isinstance(annotation, ast.Name) and annotation.id in local_class_defs:
                parameter_classes.setdefault(argument.arg, set()).add(annotation.id)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        helper = local_functions.get(node.func.id)
        if helper is None or helper.args.vararg or helper.args.kwarg or node.keywords:
            continue
        positional = helper.args.posonlyargs + helper.args.args
        skip = 1 if positional and positional[0].arg in {"self", "cls"} else 0
        if any(isinstance(argument, ast.Starred) for argument in node.args):
            continue
        for index, argument in enumerate(positional[skip:], start=skip):
            if index >= len(node.args):
                continue
            class_name = _instance_class(node.args[index])
            if class_name and class_name != "<ambiguous>":
                parameter_classes.setdefault(argument.arg, set()).add(class_name)
    for name, classes in parameter_classes.items():
        parameter_class_map[name] = next(iter(classes)) if len(classes) == 1 else "<ambiguous>"

    def _no_api_rebind(func: ast.expr) -> bool:
        """canonical import 之后不得有本地/属性重绑，否则同名 API 不可信。"""
        root: ast.expr = func
        while isinstance(root, ast.Attribute):
            root = root.value
        root_name = root.id if isinstance(root, ast.Name) else ""
        dotted = _dotted(func)
        for item in ast.walk(tree):
            if isinstance(item, (ast.Assign, ast.Delete)):
                targets = item.targets
            elif isinstance(item, (ast.AnnAssign, ast.AugAssign)):
                targets = [item.target]
            else:
                continue
            for target in targets:
                if root_name and isinstance(target, ast.Name) and target.id == root_name:
                    return False
                if isinstance(target, ast.Attribute) and _dotted(target) == dotted:
                    return False
        return True

    def _trusted_call(func: ast.expr, dotted: str) -> bool:
        """canonical module+member 全名 + no-rebind 才可给受信角色。"""
        return _call_name(func, imports) == dotted and _no_api_rebind(func)

    # trusted readonly chain 值类型：file-local 类唯一的 @property getter 返回
    # self.<field>，该 field 只在类内由已核验只读工厂 open_readonly_sqlite(...)
    # 赋 non-None 值，且类没有 settter：只有这类 receiver 的方法调用才可派生数据。
    verified_readers: set[str] = set()
    for class_name, klass in local_class_defs.items():
        if any(
            isinstance(member, ast.FunctionDef)
            and any(
                isinstance(decorator, ast.Attribute) and decorator.attr == "setter"
                for decorator in member.decorator_list
            )
            for member in klass.body
        ):
            continue
        for getter in klass.body:
            if not (
                isinstance(getter, ast.FunctionDef)
                and any(
                    isinstance(decorator, ast.Name) and decorator.id == "property"
                    for decorator in getter.decorator_list
                )
            ):
                continue
            returns = [node.value for node in ast.walk(getter) if isinstance(node, ast.Return)]
            if (
                len(returns) != 1
                or not isinstance(returns[0], ast.Attribute)
                or not isinstance(returns[0].value, ast.Name)
                or returns[0].value.id != "self"
            ):
                continue
            field = returns[0].attr
            factory_ok = False
            for member in klass.body:
                if not isinstance(member, ast.FunctionDef):
                    continue
                for node in ast.walk(member):
                    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                        continue
                    targets_list = node.targets if isinstance(node, ast.Assign) else [node.target]
                    value = node.value
                    if value is None or not isinstance(value, ast.Call):
                        continue
                    if not _trusted_call(
                        value.func, "app.core.storage.sqlite_store.open_readonly_sqlite"
                    ):
                        continue
                    for target in targets_list:
                        if (
                            isinstance(target, ast.Attribute)
                            and isinstance(target.value, ast.Name)
                            and target.value.id == "self"
                            and target.attr == field
                        ):
                            factory_ok = True
            if factory_ok:
                verified_readers.add(class_name)

    class_field_values_cache: dict[str, dict[str, list[ast.expr]]] = {}

    def _class_field_values(class_name: str) -> dict[str, list[ast.expr]]:
        if class_name in class_field_values_cache:
            return class_field_values_cache[class_name]
        klass = local_class_defs[class_name]
        values: dict[str, list[ast.expr]] = {}
        for statement in klass.body:
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(statement, ast.Assign):
                targets, value = list(statement.targets), statement.value
            elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
                targets, value = [statement.target], statement.value
            if value is None:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    values.setdefault(target.id, []).append(value)
        for item in ast.walk(klass):
            if not isinstance(item, ast.Assign) or len(item.targets) != 1:
                continue
            target = item.targets[0]
            if (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id in {"self", "cls"}
            ):
                values.setdefault(target.attr, []).append(item.value)
        class_field_values_cache[class_name] = values
        return values

    def _class_field_kind(class_name: str, field: str) -> str:
        if class_name not in local_class_defs:
            return ""
        values = _class_field_values(class_name).get(field)
        if not values:
            return ""
        kinds: set[str] = set()
        for value in values:
            if _is_module(value):
                kinds.add("module")
            elif _is_dict(value):
                kinds.add("dict")
            elif _is_member(value) or (
                isinstance(value, ast.Attribute) and _is_module(value.value)
            ) or (isinstance(value, ast.Name) and value.id in setattr_aliases):
                kinds.add("member")
            elif isinstance(
                value, (ast.Dict, ast.List, ast.Set, ast.Tuple, ast.DictComp, ast.ListComp, ast.SetComp)
            ) or (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id in {"dict", "list", "set"}
            ):
                kinds.add("plain")
            elif isinstance(value, ast.Constant):
                # file-local class 的字面量字段是普通数据（如 Row.name = "probe"），
                # 不是 module/member namespace；未知来源才保持 unknown。
                kinds.add("plain")
            else:
                kinds.add("unknown")
        if len(kinds) == 1 and "unknown" not in kinds:
            return next(iter(kinds))
        return "unknown"

    def _expr_instance_class(expr: ast.expr) -> str:
        return _instance_class(expr)

    def _field_kind_of(expr: ast.expr) -> str:
        if not isinstance(expr, ast.Attribute):
            return ""
        if isinstance(expr.value, ast.Name) and expr.value.id in local_class_defs:
            return _class_field_kind(expr.value.id, expr.attr)
        if isinstance(expr.value, ast.Name):
            mapped = parameter_class_map.get(expr.value.id, "")
            if mapped == "<ambiguous>":
                return "unknown"
            if mapped:
                return _class_field_kind(mapped, expr.attr)
        class_name = _expr_instance_class(expr.value)
        if class_name == "<ambiguous>":
            return "unknown"
        if class_name:
            return _class_field_kind(class_name, expr.attr)
        return ""

    def _is_native_member_value(expr: ast.expr) -> bool:
        return (
            _is_member(expr)
            or (isinstance(expr, ast.Attribute) and _is_module(expr.value))
            or (isinstance(expr, ast.Name) and expr.id in setattr_aliases)
        )

    copy_aliases: set[str] = set()
    for item in ast.walk(tree):
        if not isinstance(item, ast.Assign) or len(item.targets) != 1:
            continue
        target, value = item.targets[0], item.value
        if not isinstance(target, ast.Name):
            continue
        if (
            isinstance(value, ast.Attribute)
            and value.attr == "copy"
            and isinstance(value.value, ast.Name)
            and value.value.id in {"dict", "builtins"}
        ):
            copy_aliases.add(target.id)

    module_exprs: set[str] = set(native_ref_names)
    module_containers: set[str] = set()
    dict_exprs: set[str] = set()
    dict_containers: set[str] = set()
    member_exprs: set[str] = set()
    member_containers: set[str] = set()

    def _is_module(expr: ast.expr) -> bool:
        text = ast.unparse(expr)
        if text in module_exprs:
            return True
        if isinstance(expr, ast.Name) and expr.id in module_containers:
            return True
        if isinstance(expr, ast.Subscript):
            return ast.unparse(expr.value) in module_containers
        if isinstance(expr, ast.IfExp):
            return _is_module(expr.body) or _is_module(expr.orelse)
        if isinstance(expr, ast.BoolOp):
            return any(_is_module(value) for value in expr.values)
        field_kind = _field_kind_of(expr)
        if field_kind:
            return field_kind in {"module", "unknown"}
        return False

    def _is_dict(expr: ast.expr) -> bool:
        text = ast.unparse(expr)
        if text in dict_exprs:
            return True
        if isinstance(expr, ast.Name) and expr.id in dict_containers:
            return True
        if isinstance(expr, ast.Attribute) and expr.attr == "__dict__" and _is_module(expr.value):
            return True
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "vars"
            and len(expr.args) == 1
            and _is_module(expr.args[0])
        ):
            return True
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "getattr"
            and len(expr.args) == 2
            and isinstance(expr.args[1], ast.Constant)
            and expr.args[1].value == "__dict__"
            and _is_module(expr.args[0])
        ):
            return True
        if isinstance(expr, ast.Subscript):
            return ast.unparse(expr.value) in dict_containers
        if isinstance(expr, ast.Dict):
            return any(
                _is_dict(value) for key, value in zip(expr.keys, expr.values, strict=False)
                if value is not None and (key is None or _is_dict(value))
            ) or any(_is_dict(value) for value in expr.values)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "dict":
            if len(expr.args) == 1 and _is_dict(expr.args[0]):
                return True
            if any(
                keyword.arg is None and _is_dict(keyword.value)
                for keyword in expr.keywords
            ):
                return True
            if any(_is_dict(keyword.value) for keyword in expr.keywords):
                return True
        if isinstance(expr, ast.IfExp):
            return _is_dict(expr.body) or _is_dict(expr.orelse)
        if isinstance(expr, ast.BoolOp):
            return any(_is_dict(value) for value in expr.values)
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
            return _is_dict(expr.left) or _is_dict(expr.right)
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "copy"
        ):
            return _is_dict(expr.func.value) or any(
                _is_dict(argument) for argument in expr.args if not isinstance(argument, ast.Starred)
            )
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id in copy_aliases
            and expr.args
        ):
            return _is_dict(expr.args[0])
        field_kind = _field_kind_of(expr)
        if field_kind:
            return field_kind in {"dict", "unknown"}
        return False

    def _is_member(expr: ast.expr) -> bool:
        text = ast.unparse(expr)
        if text in member_exprs:
            return True
        if isinstance(expr, ast.Name) and expr.id in member_containers:
            return True
        if isinstance(expr, ast.Subscript):
            return (
                _is_dict(expr.value)
                or ast.unparse(expr.value) in member_containers
                or _is_member(expr.value)
            )
        if isinstance(expr, ast.Attribute):
            if _is_dict(expr.value) or _is_member(expr.value):
                return True
            field_kind = _field_kind_of(expr)
            return bool(field_kind) and field_kind != "plain"
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Attribute):
                if expr.func.attr in {"get", "pop", "setdefault", "__getitem__"}:
                    return (
                        _is_dict(expr.func.value)
                        or _is_member(expr.func.value)
                        or ast.unparse(expr.func.value) in member_containers
                    )
                return _is_member(expr.func.value)
            if (
                isinstance(expr.func, ast.Name)
                and expr.func.id == "getattr"
                and expr.args
            ):
                return (
                    _is_dict(expr.args[0])
                    or _is_member(expr.args[0])
                    or _is_module(expr.args[0])
                )
        field_kind = _field_kind_of(expr)
        return bool(field_kind) and field_kind != "plain"

    changed = True
    while changed:
        changed = False
        for item in ast.walk(tree):
            targets_list: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(item, ast.Assign):
                targets_list, value = list(item.targets), item.value
            elif isinstance(item, (ast.AnnAssign, ast.NamedExpr)) and item.value is not None:
                targets_list, value = [item.target], item.value
            else:
                continue
            if value is None:
                continue
            if isinstance(value, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
                elements = value.values if isinstance(value, ast.Dict) else value.elts
                container_kind = ""
                if any(_is_module(element) for element in elements):
                    container_kind = "module"
                elif any(_is_dict(element) for element in elements):
                    container_kind = "dict"
                elif any(_is_native_member_value(element) for element in elements):
                    container_kind = "member"
                if container_kind:
                    container_set = {
                        "module": module_containers,
                        "dict": dict_containers,
                        "member": member_containers,
                    }[container_kind]
                    for target in targets_list:
                        text = ast.unparse(target)
                        if text not in container_set:
                            container_set.add(text)
                            changed = True
            kind = ""
            if _is_module(value):
                kind = "module"
            elif _is_dict(value):
                kind = "dict"
            elif _is_member(value):
                kind = "member"
            if kind:
                target_set = {
                    "module": module_exprs,
                    "dict": dict_exprs,
                    "member": member_exprs,
                }[kind]
                for target in targets_list:
                    text = ast.unparse(target)
                    if text not in target_set:
                        target_set.add(text)
                        changed = True

    def _param_root(expr: ast.expr) -> str | None:
        current = expr
        while True:
            if isinstance(current, (ast.Subscript, ast.Attribute)):
                current = current.value
                continue
            if isinstance(current, ast.Call) and isinstance(current.func, ast.Attribute):
                current = current.func.value
                continue
            if (
                isinstance(current, ast.Call)
                and isinstance(current.func, ast.Name)
                and current.func.id in {"vars", "getattr"}
                and current.args
            ):
                current = current.args[0]
                continue
            break
        return current.id if isinstance(current, ast.Name) else None

    native_flow_helpers: dict[str, set[str]] = {}
    native_flow_origins: dict[str, dict[str, set[str]]] = {}
    for helper in local_functions.values():
        params = {
            argument.arg
            for argument in helper.args.posonlyargs + helper.args.args + helper.args.kwonlyargs
        }
        if helper.args.vararg is not None:
            params.add(helper.args.vararg.arg)
        if helper.args.kwarg is not None:
            params.add(helper.args.kwarg.arg)
        flows: set[str] = set()
        for item in ast.walk(helper):
            if isinstance(item, ast.Call):
                if _param_root(item.func) in params:
                    flows.add(_param_root(item.func))
                if (
                    isinstance(item.func, ast.Name)
                    and item.func.id in {"getattr", "setattr", "vars"}
                    and item.args
                    and _param_root(item.args[0]) in params
                ):
                    flows.add(_param_root(item.args[0]))
        origins: dict[str, set[str]] = {param: {param} for param in params}
        changed = True
        while changed:
            changed = False
            for item in ast.walk(helper):
                targets_list: list[ast.expr] = []
                value: ast.expr | None = None
                if isinstance(item, ast.Assign):
                    targets_list, value = list(item.targets), item.value
                elif isinstance(item, (ast.AnnAssign, ast.NamedExpr)) and item.value is not None:
                    targets_list, value = [item.target], item.value
                else:
                    continue
                found: set[str] = set()
                for node in ast.walk(value):
                    if isinstance(node, ast.Name) and node.id in origins:
                        found |= origins[node.id]
                    if ast.unparse(node) in origins:
                        found |= origins[ast.unparse(node)]
                if not found:
                    continue
                for target in targets_list:
                    text = ast.unparse(target)
                    existing = origins.setdefault(text, set())
                    if not found <= existing:
                        existing |= found
                        changed = True
                    if isinstance(target, ast.Name):
                        existing_name = origins.setdefault(target.id, set())
                        if not found <= existing_name:
                            existing_name |= found
                            changed = True
        native_flow_origins[helper.name] = origins
        for item in ast.walk(helper):
            if not isinstance(item, ast.Call) or not isinstance(item.func, ast.Subscript):
                continue
            for node in ast.walk(item.func):
                if isinstance(node, ast.Name) and node.id in origins:
                    flows |= origins[node.id]
                if ast.unparse(node) in origins:
                    flows |= origins[ast.unparse(node)]
        if flows:
            native_flow_helpers[helper.name] = flows

    local_class_defs = {
        node.name: node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
    }
    class_method_names: dict[str, set[str]] = {
        name: {member.name for member in klass.body if isinstance(member, ast.FunctionDef)}
        for name, klass in local_class_defs.items()
    }

    # 构造来源：class(...) 得到的 receiver 只有在 __new__ 可证返回同类实例时，
    # 才能把方法调用当本地方法体信任。Python __new__ 可返回 native dict/真实
    # globals()/helper forward 的 __globals__；此时运行期 receiver 不是该 class
    # 实例，本地 method body 不成立。只认 trivial super()/object().__new__(cls)；
    # 未知赋值、lambda 返回、globals/dict 返回一律按构造不可证保守拒绝。
    def _nominal_new_return(value: ast.expr | None) -> bool:
        if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Attribute):
            return False
        if value.func.attr != "__new__" or len(value.args) != 1 or value.keywords:
            return False
        argument = value.args[0]
        if not isinstance(argument, ast.Name) or argument.id != "cls":
            return False
        owner = value.func.value
        if isinstance(owner, ast.Name) and owner.id == "object":
            return True
        return (
            isinstance(owner, ast.Call)
            and isinstance(owner.func, ast.Name)
            and owner.func.id == "super"
            and not owner.args
            and not owner.keywords
        )

    def _new_method_returns_nominal(method: ast.FunctionDef) -> bool:
        positional = method.args.posonlyargs + method.args.args
        if (
            method.args.vararg is not None
            or method.args.kwarg is not None
            or method.args.kwonlyargs
            or not positional
            or positional[0].arg != "cls"
        ):
            return False
        returns = [
            node
            for node in _provenance_own_nodes(method)
            if isinstance(node, ast.Return)
        ]
        if not returns:
            return False
        return all(_nominal_new_return(node.value) for node in returns)

    def _new_expression_returns_nominal(value: ast.expr) -> bool:
        if isinstance(value, ast.Lambda):
            return _nominal_new_return(value.body)
        if isinstance(value, ast.Name) and value.id in local_functions:
            return _new_method_returns_nominal(local_functions[value.id])
        return False

    def _class_constructor_nominal(class_name: str, depth: int = 0) -> bool:
        """class 的构造是否可证仍返回该类实例（__new__ 未返回别的 native 对象）。"""
        if depth > 4:
            return False
        klass = local_class_defs.get(class_name)
        if klass is None:
            return False
        # class 声明期语义：decorator 与 metaclass/class keywords 都能在运行期把
        # 整个类对象替换成别的工厂（如 class _Meta(type): __call__ -> _EvilStore）。
        # 只审计 bare class：decorated / metaclass / 其它 class keyword 均不可证。
        if klass.decorator_list or klass.keywords:
            return False
        new_values: list[ast.expr] = []
        for member in klass.body:
            if isinstance(member, ast.FunctionDef) and member.name == "__new__":
                return _new_method_returns_nominal(member)
            if isinstance(member, (ast.Assign, ast.AnnAssign)):
                targets = (
                    member.targets if isinstance(member, ast.Assign) else [member.target]
                )
                if member.value is not None and any(
                    isinstance(target, ast.Name) and target.id == "__new__"
                    for target in targets
                ):
                    new_values.append(member.value)
        if new_values:
            return all(_new_expression_returns_nominal(value) for value in new_values)
        for base in klass.bases:
            if isinstance(base, ast.Name) and base.id in local_class_defs:
                if not _class_constructor_nominal(base.id, depth + 1):
                    return False
                continue
            # 外部/表达式基类可能覆盖 __new__；构造来源不可证时保守拒绝。
            return False
        return True

    method_owner: dict[str, str] = {}
    for class_name, method_names in class_method_names.items():
        for method_name in method_names:
            method_owner.setdefault(method_name, class_name)
    bound_method_aliases: dict[str, tuple[str, str]] = {}
    for item in ast.walk(tree):
        if not isinstance(item, ast.Assign) or len(item.targets) != 1:
            continue
        target, value = item.targets[0], item.value
        if not (
            isinstance(target, ast.Name)
            and isinstance(value, ast.Attribute)
            and isinstance(value.value, ast.Name)
            and _expr_instance_class(value.value) not in {"", "<ambiguous>"}
        ):
            continue
        class_name = _expr_instance_class(value.value)
        bound_method_aliases[target.id] = (
            (class_name, value.attr)
            if value.attr in class_method_names.get(class_name, set())
            else ("", "")
        )

    factory_returns: dict[str, str] = {}
    for helper in local_functions.values():
        return_values = [
            item.value
            for item in ast.walk(helper)
            if isinstance(item, ast.Return) and item.value is not None
        ]
        if (
            len(return_values) == 1
            and isinstance(return_values[0], ast.Name)
            and return_values[0].id in local_functions
        ):
            factory_returns[helper.name] = return_values[0].id

    def _has_none_guard(function: ast.FunctionDef, parameter: str) -> bool:
        for statement in function.body:
            if not isinstance(statement, ast.If):
                break
            test = statement.test
            if (
                isinstance(test, ast.Compare)
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Is)
                and isinstance(test.left, ast.Name)
                and test.left.id == parameter
                and len(test.comparators) == 1
                and isinstance(test.comparators[0], ast.Constant)
                and test.comparators[0].value is None
            ) and any(isinstance(node, ast.Return) for node in ast.walk(statement)):
                return True
        return False

    def _literal_data_value(expr: ast.expr, depth: int = 0) -> bool:
        if depth > 3:
            return False
        if isinstance(expr, ast.Constant):
            return True
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return all(_literal_data_value(element, depth + 1) for element in expr.elts)
        if isinstance(expr, ast.Dict):
            return all(_literal_data_value(value, depth + 1) for value in expr.values)
        if isinstance(expr, ast.Name):
            values = [
                statement.value
                for statement in ast.walk(tree)
                if isinstance(statement, (ast.Assign, ast.AnnAssign))
                and statement.value is not None
                and any(
                    isinstance(target, ast.Name) and target.id == expr.id
                    for target in (
                        statement.targets
                        if isinstance(statement, ast.Assign)
                        else [statement.target]
                    )
                )
            ]
            return bool(values) and all(
                _literal_data_value(value, depth + 1) for value in values
            )
        return False

    # 公共 value/source 契约：native source（module/dict/member）> trusted
    # readonly data > plain data > unknown。unknown 永远不是安全值。
    def _sql_text_head(expr: ast.expr) -> str | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, ast.JoinedStr):
            parts: list[str] = []
            for value in expr.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                else:
                    parts.append(" 1 ")
            return "".join(parts)
        return None

    def _reader_sql_only(
        method: ast.FunctionDef,
        methods: dict[str, ast.FunctionDef],
        safe: set[str],
    ) -> bool:
        for node in ast.walk(method):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
                targets_list = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets_list:
                    if (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "self"
                    ):
                        return False
            if isinstance(node, ast.Attribute) and node.attr == "__dict__":
                return False
        for node in ast.walk(method):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            attr = node.func.attr
            if attr in {"executemany", "executescript"}:
                return False
            if attr in {"execute", "execute_script"}:
                if not node.args:
                    return False
                argument = node.args[0]
                if isinstance(argument, ast.Name):
                    continue
                text = _sql_text_head(argument)
                if text is None:
                    return False
                fact = readonly_sql_fact(text)
                if fact is None or fact.kind not in {"select", "readonly_pragma"}:
                    return False
            elif attr in methods and attr not in safe:
                return False
        return True

    def _reader_data_shape(
        expr: ast.expr,
        sql_safe: set[str],
        data_safe: set[str],
        depth: int = 0,
    ) -> bool:
        if depth > 4:
            return False
        if isinstance(expr, ast.Constant):
            return True
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return all(
                _reader_data_shape(item, sql_safe, data_safe, depth + 1)
                for item in expr.elts
            )
        if isinstance(expr, ast.Dict):
            return all(
                _reader_data_shape(value, sql_safe, data_safe, depth + 1)
                for value in expr.values
            )
        if isinstance(expr, ast.IfExp):
            return _reader_data_shape(expr.body, sql_safe, data_safe, depth + 1) and (
                _reader_data_shape(expr.orelse, sql_safe, data_safe, depth + 1)
            )
        if isinstance(expr, ast.Subscript):
            return _reader_data_shape(expr.value, sql_safe, data_safe, depth + 1)
        if isinstance(expr, ast.ListComp):
            return _reader_data_shape(expr.elt, sql_safe, data_safe, depth + 1)
        if isinstance(expr, ast.Call):
            callee = expr.func
            if isinstance(callee, ast.Name) and callee.id in _PURE_BUILTINS:
                return all(
                    _reader_data_shape(argument, sql_safe, data_safe, depth + 1)
                    for argument in expr.args
                )
            if isinstance(callee, ast.Attribute):
                return callee.attr in sql_safe or callee.attr in data_safe
            return False
        return isinstance(expr, ast.Name)

    def _reader_data_only(
        method: ast.FunctionDef, sql_safe: set[str], data_safe: set[str]
    ) -> bool:
        for node in ast.walk(method):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
                targets_list = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets_list:
                    if (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "self"
                    ):
                        return False
        returns = [node.value for node in ast.walk(method) if isinstance(node, ast.Return)]
        return bool(returns) and all(
            value is not None and _reader_data_shape(value, sql_safe, data_safe)
            for value in returns
        )

    reader_data_methods: dict[str, set[str]] = {}
    for class_name in verified_readers:
        klass = local_class_defs[class_name]
        methods = {
            member.name: member
            for member in klass.body
            if isinstance(member, ast.FunctionDef)
        }
        sql_safe: set[str] = set()
        changed = True
        while changed:
            changed = False
            for name, method in methods.items():
                if name in sql_safe:
                    continue
                if _reader_sql_only(method, methods, sql_safe):
                    sql_safe.add(name)
                    changed = True
        data_safe: set[str] = set()
        changed = True
        while changed:
            changed = False
            for name, method in methods.items():
                if name in data_safe:
                    continue
                if _reader_data_only(method, sql_safe, data_safe):
                    data_safe.add(name)
                    changed = True
        reader_data_methods[class_name] = data_safe

    def _reader_class_of(expr: ast.expr) -> str:
        class_name = _expr_instance_class(expr)
        if class_name == "<ambiguous>":
            return ""
        if class_name in verified_readers:
            return class_name
        if isinstance(expr, ast.Name):
            mapped = parameter_class_map.get(expr.id, "")
            if mapped in verified_readers:
                return mapped
        return ""

    def _readonly_value(expr: ast.expr, depth: int = 0) -> bool:
        if depth > 4:
            return False
        if isinstance(expr, ast.Name):
            values = instance_values.get(expr.id)
            if values:
                return all(_readonly_value(value, depth + 1) for value in values)
            for node in ast.walk(tree):
                if not isinstance(node, ast.For):
                    continue
                if not (isinstance(node.target, ast.Name) and node.target.id == expr.id):
                    continue
                if _readonly_value(node.iter, depth + 1):
                    return True
            return False
        if isinstance(expr, ast.Subscript):
            return _readonly_value(expr.value, depth + 1)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
            class_name = _reader_class_of(expr.func.value)
            if not class_name:
                return False
            return expr.func.attr in reader_data_methods.get(class_name, set())
        return False

    def _data_class(class_name: str) -> bool:
        """file-local 纯 data record：canonical source + 实际 plain 字段 + inert。

        `_pure_record_definition` 已证明 decorator/base 的 canonical import 来源、
        class identity slot 未被改写、字段只有 literal/明确 annotation、所有显式
        方法（含 __post_init__/record method）都是惰性语句。这里再叠加真人字段
        kind 必须 plain；opaque/fake/带行为 class 仍是 INSTANCE/unknown。
        """
        if class_name in verified_readers:
            return False
        klass = local_class_defs.get(class_name)
        if klass is None:
            return False
        if not _pure_record_definition(klass, inventory, imports):
            return False
        for field in _class_field_values(class_name):
            if _class_field_kind(class_name, field) not in {"plain", ""}:
                return False
        return True

    def _value_role(expr: ast.expr, depth: int = 0) -> str:
        if depth > 4:
            return "unknown"
        if _is_module(expr):
            return "module"
        if _is_dict(expr):
            return "dict"
        if _is_member(expr):
            return "member"
        if _readonly_value(expr, depth):
            return "readonly"
        if isinstance(expr, ast.Constant):
            return "data"
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            roles = {_value_role(item, depth + 1) for item in expr.elts}
            return "data" if roles <= {"data", "readonly"} else "unknown"
        if isinstance(expr, ast.Dict):
            roles = {_value_role(value, depth + 1) for value in expr.values}
            return "data" if roles <= {"data", "readonly"} else "unknown"
        if isinstance(expr, ast.Name):
            values = instance_values.get(expr.id)
            if not values:
                return "unknown"
            roles = {_value_role(value, depth + 1) for value in values}
            if roles == {"data"}:
                return "data"
            if roles == {"readonly"}:
                return "readonly"
            return "unknown"
        if isinstance(expr, ast.Attribute):
            reader_class = _reader_class_of(expr.value)
            if reader_class:
                property_role = reader_property_roles.get((reader_class, expr.attr))
                if property_role:
                    return property_role
            return "data" if _field_kind_of(expr) == "plain" else "unknown"
        if isinstance(expr, ast.Subscript):
            return (
                "data"
                if _value_role(expr.value, depth + 1) in {"data", "readonly"}
                else "unknown"
            )
        if isinstance(expr, ast.IfExp):
            roles = {_value_role(expr.body, depth + 1), _value_role(expr.orelse, depth + 1)}
            return "data" if roles <= {"data", "readonly"} else "unknown"
        if isinstance(expr, ast.Call):
            callee = expr.func
            if isinstance(callee, ast.Name):
                if callee.id in local_class_defs:
                    return "data" if _data_class(callee.id) else "unknown"
                if callee.id in _PURE_BUILTINS:
                    roles = {_value_role(argument, depth + 1) for argument in expr.args}
                    return "data" if roles <= {"data", "readonly"} else "unknown"
                helper = local_functions.get(callee.id)
                if helper is not None:
                    returns = [
                        node.value
                        for node in ast.walk(helper)
                        if isinstance(node, ast.Return) and node.value is not None
                    ]
                    if returns and all(
                        _value_role(value, depth + 1) in {"data", "readonly"}
                        for value in returns
                    ):
                        return "data"
            if isinstance(callee, ast.Attribute):
                role = _call_role(expr, None, 1)
                if role in _SAFE_DATA_ROLES:
                    return "data"
            return "unknown"
        return "unknown"

    # ------------------------------------------------------------------ #
    # task-89: file-local return-role / native-effect graph（固定点）
    # 角色只描述“这个值是哪种数据能力”：DataFrame 是 raw data，不是 namespace。
    # 未知 callee / self.namespace / foreign owner 一律 unknown，不能凭方法名放行。
    # ------------------------------------------------------------------ #
    role_parents = _parents(tree)
    enclosing_class_by_node: dict[int, str] = {}
    enclosing_function_by_node: dict[int, ast.FunctionDef] = {}
    for class_name, klass in local_class_defs.items():
        for child in ast.walk(klass):
            enclosing_class_by_node.setdefault(id(child), class_name)
    for function_node in local_functions.values():
        for child in ast.walk(function_node):
            enclosing_function_by_node.setdefault(id(child), function_node)

    # 角色显式区分：DATA=不可变数据结果；CONN=只读 sqlite 连接 handle；
    # CURSOR=游标；DATAFRAME=受证只读查询的 DataFrame；INSTANCE=file-local 类实例；
    # CLASS=file-local class object。任何角色都不能同时代表“数据结果”和“DB handle”。
    _ROLE_DATA = "data"
    _ROLE_CONN = "conn"
    _ROLE_CURSOR = "cursor"
    _ROLE_DATAFRAME = "dataframe"
    _ROLE_INSTANCE = "instance"
    _ROLE_CLASS = "class"
    _ROLE_NONE = "none"
    _ROLE_UNKNOWN = "unknown"
    _ROLE_PATH = "path"
    _ROLE_MATCH = "match"
    _ROLE_LOGGER = "logger"
    _ROLE_PARSER = "parser"
    _ROLE_FILE = "file"
    _ROLE_HASH = "hash"
    _ROLE_FILEMETA = "filemeta"
    _ROLE_DUCKSTORE = "duckstore"
    _ROLE_DUCKCONN = "duckconn"
    _ROLE_SQLITESTORE = "sqlitestore"
    _ROLE_PATHSET = "pathset"
    _SAFE_DATA_ROLES = frozenset({_ROLE_DATA, _ROLE_DATAFRAME})
    # 资源对象角色：foreign/unknown callee 收到这些值时默认 Unsupported。
    _RESOURCE_ROLES = frozenset(
        {
            _ROLE_CONN,
            _ROLE_CURSOR,
            _ROLE_INSTANCE,
            _ROLE_CLASS,
            _ROLE_FILE,
            _ROLE_DUCKSTORE,
            _ROLE_DUCKCONN,
            _ROLE_SQLITESTORE,
            _ROLE_PATHSET,
        }
    )
    # typed 值角色：与 DATA 一样必须能穿过 Name/return/iterator 传播；
    # 任何一处漏掉都会让同一 provider 来源在不同分支变成 UNKNOWN（不一致即权限缺口）。
    _TYPED_VALUE_ROLES = frozenset(
        {
            _ROLE_PATH,
            _ROLE_MATCH,
            _ROLE_LOGGER,
            _ROLE_PARSER,
            _ROLE_FILE,
            _ROLE_HASH,
            _ROLE_FILEMETA,
            _ROLE_DUCKSTORE,
            _ROLE_DUCKCONN,
            _ROLE_SQLITESTORE,
            _ROLE_PATHSET,
        }
    )
    _CONN_METHODS = frozenset(
        {
            "execute",
            "executemany",
            "executescript",
            "execute_script",
            "cursor",
            "fetchone",
            "fetchall",
            "fetchmany",
            "fetchrow",
            "close",
        }
    )
    _DATAFRAME_FILE_METHODS = frozenset(
        {"to_parquet", "to_csv", "to_pickle", "to_excel", "to_json", "to_feather"}
    )
    _DATA_METHODS = frozenset(
        {
            "get",
            "items",
            "values",
            "keys",
            "copy",
            "strip",
            "lower",
            "upper",
            "split",
            "rsplit",
            "replace",
            "join",
            "format",
            "endswith",
            "startswith",
            "isoformat",
            "fromisoformat",
            "strftime",
            "date",
            "weekday",
            "groups",
            "group",
            "hexdigest",
            "append",
            "extend",
            "insert",
            "pop",
            "discard",
            "remove",
            "sort",
            "reverse",
            "clear",
            "resolve",
            "removesuffix",
            "removeprefix",
        }
    )

    reader_property_roles: dict[tuple[str, str], str] = {}
    for class_name in verified_readers:
        klass = local_class_defs[class_name]
        for member in klass.body:
            if not (
                isinstance(member, ast.FunctionDef)
                and any(
                    isinstance(decorator, ast.Name) and decorator.id == "property"
                    for decorator in member.decorator_list
                )
            ):
                continue
            returns = [node.value for node in ast.walk(member) if isinstance(node, ast.Return)]
            if len(returns) != 1 or not isinstance(returns[0], ast.Attribute):
                continue
            if not isinstance(returns[0].value, ast.Name) or returns[0].value.id != "self":
                continue
            field = returns[0].attr
            for candidate in klass.body:
                if not isinstance(candidate, ast.FunctionDef):
                    continue
                for node in ast.walk(candidate):
                    if not isinstance(node, ast.Assign):
                        continue
                    value = node.value
                    if not isinstance(value, ast.Call):
                        continue
                    if not _trusted_call(
                        value.func, "app.core.storage.sqlite_store.open_readonly_sqlite"
                    ):
                        continue
                    if any(
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "self"
                        and target.attr == field
                        for target in node.targets
                    ):
                        reader_property_roles[(class_name, member.name)] = _ROLE_CONN

    def _method_defs(class_name: str) -> dict[str, ast.FunctionDef]:
        klass = local_class_defs.get(class_name)
        if klass is None:
            return {}
        return {
            member.name: member
            for member in klass.body
            if isinstance(member, ast.FunctionDef)
        }

    def _enclosing_class_name(node: ast.AST) -> str:
        mapped = enclosing_class_by_node.get(id(node))
        if mapped:
            return mapped
        current = role_parents.get(id(node))
        while current is not None:
            if isinstance(current, ast.ClassDef):
                return current.name
            current = role_parents.get(id(current))
        return ""

    def _local_class_of(expr: ast.expr, owner: ast.AST | None) -> str:
        if isinstance(expr, ast.Name):
            if expr.id in {"self", "cls"}:
                class_name = _enclosing_class_name(expr)
                if class_name in local_class_defs:
                    return class_name
                return ""
            if owner is not None:
                for argument in (
                    owner.args.posonlyargs
                    + owner.args.args
                    + owner.args.kwonlyargs
                ):
                    if (
                        argument.arg == expr.id
                        and isinstance(argument.annotation, ast.Name)
                        and argument.annotation.id in local_class_defs
                    ):
                        return argument.annotation.id
            mapped = parameter_class_map.get(expr.id, "")
            if mapped and mapped != "<ambiguous>" and mapped in local_class_defs:
                return mapped
            loop_class = _loop_item_class_name(expr.id, owner)
            if loop_class:
                return loop_class
        class_name = _expr_instance_class(expr)
        if class_name and class_name != "<ambiguous>" and class_name in local_class_defs:
            return class_name
        return ""

    def _loop_item_class_name(name: str, owner: ast.AST | None) -> str:
        """for 循环 item 若是 file-local class 实例集合，解析唯一 class owner。"""
        if owner is None:
            return ""
        for node in ast.walk(owner):
            if not isinstance(node, ast.For) or not _owned_by_loop(node, owner):
                continue
            targets = {item.id for item in ast.walk(node.target) if isinstance(item, ast.Name)}
            if name not in targets:
                continue
            elements: list[ast.expr] = []
            if isinstance(node.iter, (ast.List, ast.Tuple)):
                elements = list(node.iter.elts)
            elif isinstance(node.iter, ast.Name):
                for value in instance_values.get(node.iter.id, []):
                    if isinstance(value, (ast.List, ast.Tuple)):
                        elements.extend(value.elts)
            classes = {_expr_instance_class(element) for element in elements}
            classes.discard("")
            classes.discard("<ambiguous>")
            if len(classes) == 1:
                return next(iter(classes))
        return ""

    def _class_object_name(name: str, owner: ast.AST | None) -> bool:
        """file-local class object：同一 scope 内没有被非 class binding 重绑。"""
        if name not in local_class_defs:
            return False
        owner_id = (
            inventory.scope_id_of(owner)
            if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef))
            else inventory.module_scope_id
        )
        events = inventory.bindings(name, owner_id, value_only=True)
        return not any(event.kind != "class" for event in events)

    def _assigned_values(owner: ast.AST | None, name: str) -> list[ast.expr]:
        values: list[ast.expr] = []
        root: ast.AST = owner if owner is not None else tree
        for node in ast.walk(root):
            if isinstance(node, ast.Assign):
                if any(
                    isinstance(target, ast.Name) and target.id == name
                    for target in node.targets
                ):
                    values.append(node.value)
            elif (
                isinstance(node, (ast.AnnAssign, ast.NamedExpr))
                and isinstance(node.target, ast.Name)
                and node.target.id == name
                and node.value is not None
            ):
                values.append(node.value)
        return values

    # ------------------------------------------------------------------ #
    # task-89 下一阶段：receiver value-owner（provider 明确名字的 annotation/import
    # bindings + call/loop）。所有角色都落在同一 value-role 模型上供
    # _call_role / _expr_role / _native_effect_free 复用；不另建函数名放行集合。
    # ------------------------------------------------------------------ #
    _DATA_ANNOTATIONS = frozenset({"str", "int", "float", "bool", "bytes", "bytearray"})
    _CONTAINER_ANNOTATIONS = frozenset({"dict", "list", "tuple", "set", "frozenset"})
    _PATH_ANNOTATIONS = frozenset({"Path", "PurePath", "PosixPath", "PurePosixPath"})
    _MATCH_ANNOTATIONS = frozenset({"Match", "Pattern"})
    _LOGGER_ANNOTATIONS = frozenset({"Logger"})
    _PARSER_ANNOTATIONS = frozenset({"ArgumentParser"})
    _UNTRUSTED_ANNOTATIONS = frozenset({"Any", "object", "Generic"})
    _PROVIDER_MODULE_ROLES = {
        "hashlib": _ROLE_DATA,
        "re": _ROLE_MATCH,
        "logging": _ROLE_LOGGER,
        "argparse": _ROLE_PARSER,
        "pathlib": _ROLE_PATH,
        "datetime": _ROLE_DATA,
        "json": _ROLE_DATA,
        # canonical stdlib 数值模块：成员按显式 API 表给角色。
        "math": _ROLE_DATA,
        # canonical pyarrow parquet metadata（只读文件/数据元信息，不是文件或 DB 能力）
        "pyarrow.parquet": _ROLE_FILEMETA,
    }
    # 显式 provider API：import 名只是定位，逐成员给出 typed 返回/副作用契约；
    # 未列出的成员一律 Unsupported（不再按 import 名整体放行）。
    _PROVIDER_APIS: dict[str, dict[str, str]] = {
        "hashlib": {
            "sha256": _ROLE_HASH,
            "sha1": _ROLE_HASH,
            "sha512": _ROLE_HASH,
            "md5": _ROLE_HASH,
            "blake2b": _ROLE_HASH,
            "new": _ROLE_HASH,
        },
        "re": {
            "compile": _ROLE_MATCH,
            "match": _ROLE_MATCH,
            "search": _ROLE_MATCH,
            "fullmatch": _ROLE_MATCH,
            "escape": _ROLE_DATA,
            "findall": _ROLE_DATA,
            "finditer": _ROLE_DATA,
            "split": _ROLE_DATA,
            "sub": _ROLE_DATA,
            "subn": _ROLE_DATA,
            "purge": _ROLE_NONE,
        },
        "logging": {
            "getLogger": _ROLE_LOGGER,
            "basicConfig": _ROLE_NONE,
            "info": _ROLE_NONE,
            "warning": _ROLE_NONE,
            "error": _ROLE_NONE,
            "debug": _ROLE_NONE,
        },
        "argparse": {"ArgumentParser": _ROLE_PARSER},
        "pathlib": {
            "Path": _ROLE_PATH,
            "PurePath": _ROLE_PATH,
            "PosixPath": _ROLE_PATH,
            "PurePosixPath": _ROLE_PATH,
        },
        "datetime": {
            "now": _ROLE_DATA,
            "utcnow": _ROLE_DATA,
            "today": _ROLE_DATA,
            "fromisoformat": _ROLE_DATA,
            "fromtimestamp": _ROLE_DATA,
            "strptime": _ROLE_DATA,
            "combine": _ROLE_DATA,
            "date": _ROLE_DATA,
            "datetime": _ROLE_DATA,
            "timedelta": _ROLE_DATA,
        },
        "json": {"dumps": _ROLE_DATA, "loads": _ROLE_DATA},
        # canonical stdlib 数值 provider：纯数值比较，不写任何 native namespace。
        "math": {"isclose": _ROLE_DATA},
        "pyarrow.parquet": {"ParquetFile": _ROLE_FILEMETA},
    }
    # import 的 app/外部 API：显式 typed 契约；未列出的 import 调用一律 Unsupported。
    _FOREIGN_NAME_API: dict[str, str] = {
        "app.core.storage.sqlite_store.open_readonly_sqlite": _ROLE_CONN,
        "app.core.storage.update_lock.any_write_lock_active": _ROLE_DATA,
        "app.core.financial_period.cn_today": _ROLE_DATA,
        "app.core.storage.duckdb_store.DuckDBStore": _ROLE_DUCKSTORE,
        "app.core.storage.path_policy.DatabasePathSet": _ROLE_PATHSET,
        "app.core.storage.path_policy.require_formal_maintenance_paths": _ROLE_NONE,
        "app.core.storage.schema.init_duckdb_schema": _ROLE_NONE,
    }
    _FOREIGN_TYPE_ROLES: dict[str, str] = {
        "app.core.storage.duckdb_store.DuckDBStore": _ROLE_DUCKSTORE,
        "app.core.storage.sqlite_store.SQLiteStore": _ROLE_SQLITESTORE,
        "app.core.storage.path_policy.DatabasePathSet": _ROLE_PATHSET,
        # 真实 provider 类型：DuckDB 原生连接 handle（annotation 身份，不是
        # duckdb.connect/read_only/execute 的授权；SQL sink 仍由各自证明审计）。
        "duckdb.DuckDBPyConnection": _ROLE_DUCKCONN,
        "datetime.date": _ROLE_DATA,
        "datetime.datetime": _ROLE_DATA,
        "datetime.timedelta": _ROLE_DATA,
    }

    def _provider_of(expr: ast.expr) -> tuple[str, str]:
        """provider 明确名字：literal import 的模块名（含 alias）与其成员名。"""
        if isinstance(expr, ast.Name):
            entry = imports.get(expr.id)
            if entry is None:
                return "", ""
            if entry.module in _PROVIDER_MODULE_ROLES:
                return entry.module, entry.name or ""
            root = entry.module.split(".", 1)[0]
            if root in _PROVIDER_MODULE_ROLES:
                return root, entry.name or ""
            return "", ""
        if isinstance(expr, ast.Attribute):
            root: ast.expr = expr
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name) and isinstance(expr.value, ast.Name):
                entry = imports.get(root.id)
                if entry is not None:
                    if entry.module in _PROVIDER_MODULE_ROLES:
                        return entry.module, expr.attr
                    module_root = entry.module.split(".", 1)[0]
                    if module_root in _PROVIDER_MODULE_ROLES:
                        return module_root, expr.attr
        return "", ""

    def _provider_member_role(provider: str, member: str) -> str:
        return _PROVIDER_APIS.get(provider, {}).get(member, "")

    def _annotation_role(annotation: ast.expr | None) -> str:
        """provider 明确名字的 annotation 才给角色；Any/object/Generic[...] 一律不可信。"""
        if annotation is None:
            return ""
        for node in ast.walk(annotation):
            if isinstance(node, ast.Name) and node.id in _UNTRUSTED_ANNOTATIONS:
                return ""
        if isinstance(annotation, ast.Name):
            if annotation.id in _DATA_ANNOTATIONS or annotation.id in _CONTAINER_ANNOTATIONS:
                return _ROLE_DATA
            if annotation.id in _PATH_ANNOTATIONS:
                return _ROLE_PATH
            if annotation.id in _MATCH_ANNOTATIONS:
                return _ROLE_MATCH
            if annotation.id in _LOGGER_ANNOTATIONS:
                return _ROLE_LOGGER
            if annotation.id in _PARSER_ANNOTATIONS:
                return _ROLE_PARSER
            if annotation.id in local_class_defs:
                # file-local 类的参数 annotation 是实例，不是 class object。
                return _ROLE_INSTANCE
            entry = imports.get(annotation.id)
            if entry is not None and entry.name is not None:
                key = f"{entry.module}.{entry.name}"
                if key in _FOREIGN_TYPE_ROLES:
                    return _FOREIGN_TYPE_ROLES[key]
                if entry.module.split(".", 1)[0] == "datetime" and entry.name in {
                    "date",
                    "datetime",
                    "timedelta",
                }:
                    return _ROLE_DATA
            return ""
        if isinstance(annotation, ast.Attribute):
            provider, member = _provider_of(annotation)
            if provider:
                annotation_role = _provider_member_role(provider, member)
                if annotation_role:
                    return annotation_role
            return _FOREIGN_TYPE_ROLES.get(_call_name(annotation, imports), "")
        if isinstance(annotation, ast.Subscript):
            base = annotation.value
            if isinstance(base, ast.Name) and base.id in _CONTAINER_ANNOTATIONS:
                element = annotation.slice
                if isinstance(element, ast.Name) and element.id in local_class_defs:
                    return _ROLE_INSTANCE
                return _ROLE_DATA
            return ""
        if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
            roles = {_annotation_role(annotation.left), _annotation_role(annotation.right)} - {""}
            if len(roles) == 1 and next(iter(roles)) in (
                _SAFE_DATA_ROLES | _TYPED_VALUE_ROLES
            ):
                # Optional[T] 只收窄为仍带同一 typed role；None 分支不新增角色。
                return next(iter(roles))
        return ""


    def _param_annotation(owner: ast.AST | None, name: str) -> ast.expr | None:
        if owner is None or not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return None
        arguments = (
            list(owner.args.posonlyargs) + list(owner.args.args) + list(owner.args.kwonlyargs)
        )
        if owner.args.vararg is not None:
            arguments.append(owner.args.vararg)
        if owner.args.kwarg is not None:
            arguments.append(owner.args.kwarg)
        for argument in arguments:
            if argument.arg == name:
                return argument.annotation
        return None

    def _owned_by_loop(node: ast.AST, owner: ast.AST | None) -> bool:
        if owner is None:
            return False
        current = role_parents.get(id(node))
        while current is not None and current is not owner:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return False
            current = role_parents.get(id(current))
        return current is owner

    def _loop_item_role(owner: ast.AST | None, name: str, depth: int = 0) -> str:
        """for 循环 item 从已知 iterable 继承 data/member 语义（同一 value-role）。"""
        if owner is None or depth > 4:
            return ""
        for node in ast.walk(owner):
            if not isinstance(node, ast.For) or not _owned_by_loop(node, owner):
                continue
            targets = {target.id for target in ast.walk(node.target) if isinstance(target, ast.Name)}
            if name not in targets:
                continue
            iterable = node.iter
            if isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Attribute):
                receiver_role = _expr_role(iterable.func.value, owner, depth + 1)
                if iterable.func.attr in {"items", "keys", "values"} and (
                    receiver_role in _SAFE_DATA_ROLES
                ):
                    return _ROLE_DATA
            if (
                isinstance(iterable, ast.Call)
                and isinstance(iterable.func, ast.Name)
                and iterable.func.id == "enumerate"
            ):
                return _ROLE_DATA
            iter_role = _expr_role(iterable, owner, depth + 1)
            if iter_role in _SAFE_DATA_ROLES | _TYPED_VALUE_ROLES:
                return iter_role
        # 推导式 target 与 for target 同一 value-role 语义。
        for node in ast.walk(owner):
            generators: list[ast.comprehension] = []
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                generators = list(node.generators)
            for generator in generators:
                targets = {
                    target.id for target in ast.walk(generator.target) if isinstance(target, ast.Name)
                }
                if name not in targets:
                    continue
                iterable = generator.iter
                if isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Attribute):
                    receiver_role = _expr_role(iterable.func.value, owner, depth + 1)
                    if iterable.func.attr in {"items", "keys", "values"} and (
                        receiver_role in _SAFE_DATA_ROLES
                    ):
                        return _ROLE_DATA
                iter_role = _expr_role(iterable, owner, depth + 1)
                if iter_role in _SAFE_DATA_ROLES | _TYPED_VALUE_ROLES:
                    return iter_role
        return ""

    def _guarded_param_role(owner: ast.AST | None, name: str) -> str:
        """isinstance(param, date/datetime/str/...) 运行期类型守卫可把 Any 收窄为 data。"""
        if owner is None:
            return ""
        for node in ast.walk(owner):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "isinstance"
                and len(node.args) == 2
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == name
            ):
                continue
            guard = node.args[1]
            role = _annotation_role(guard)
            if role == _ROLE_DATA:
                return _ROLE_DATA
        return ""

    def _actual_param_role(owner: ast.AST | None, name: str, depth: int = 0) -> str:
        """file-local helper 的形参从真实调用点 actual 继承 value-role（有界）。"""
        if owner is None or depth > 3:
            return ""
        helper_names = [key for key, value in local_functions.items() if value is owner]
        positional = list(owner.args.posonlyargs) + list(owner.args.args)
        owner_class = _enclosing_class_name(owner)
        owner_klass = local_class_defs.get(owner_class) if owner_class else None
        # owner 必须真是 class body 的直接成员：bare 自由函数首参数叫 self/cls 也不能
        # 自动 skip_first（不能只按形参名判定 receiver 绑定）。
        owner_is_class_member = (
            owner_klass is not None
            and isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef))
            and any(
                member is owner
                and isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                for member in owner_klass.body
            )
        )
        skip_first = bool(
            owner_is_class_member and positional and positional[0].arg in {"self", "cls"}
        )
        roles: set[str] = set()
        for helper_name in helper_names:
            for call in ast.walk(tree):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)):
                    continue
                if call.func.id != helper_name:
                    continue
                mapping = _call_argument_bindings(owner, call, skip_first=skip_first)
                if mapping is None:
                    return ""
                actual = mapping.get(name)
                if actual is None:
                    return ""
                roles.add(
                    _expr_role(actual, enclosing_function_by_node.get(id(call)), depth + 1)
                )
        # attribute method call（reader.columns(spec.table)）：owner 必须确知属于某个
        # file-local class，且调用点 receiver 的 class 与之一致；不能只按方法名同名吻合，
        # 也不能把 self/cls 绑定按位置实参处理（skip_first=True）。
        if owner_class and isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            decorators = list(owner.decorator_list)
            # 只允许 canonical bare @classmethod 或无装饰 method；@foo.classmethod
            # （ast.Attribute）、@staticmethod、@property、其它未知装饰、多装饰、functor
            # 一律 fail closed（receiver 是否占形参无法静态证明）。
            only_bare_classmethod = (
                len(decorators) == 1
                and isinstance(decorators[0], ast.Name)
                and decorators[0].id == "classmethod"
            )
            method_bindable = owner_is_class_member and (not decorators or only_bare_classmethod)
            for call in ast.walk(tree):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
                    continue
                if call.func.attr != owner.name:
                    continue
                call_owner = enclosing_function_by_node.get(id(call))
                receiver_class = _local_class_of(call.func.value, call_owner)
                if receiver_class != owner_class:
                    # 未知/ambiguous receiver、继承、monkeypatch、另一个没有同名方法的
                    # class：不能因为方法名相同就认为类型匹配 -> fail closed（不计入绑定）。
                    other_klass = local_class_defs.get(receiver_class) if receiver_class else None
                    if other_klass is not None and any(
                        isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and member.name == owner.name
                        for member in other_klass.body
                    ):
                        continue
                    return ""
                if not method_bindable:
                    return ""
                mapping = _call_argument_bindings(owner, call, skip_first=True)
                if mapping is None:
                    return ""
                actual = mapping.get(name)
                if actual is None:
                    return ""
                roles.add(_expr_role(actual, call_owner, depth + 1))
        if len(roles) == 1:
            only = next(iter(roles))
            if only in _SAFE_DATA_ROLES | _TYPED_VALUE_ROLES | {
                _ROLE_CONN,
                _ROLE_CURSOR,
                _ROLE_INSTANCE,
                _ROLE_CLASS,
            }:
                return only
        return ""

    def _with_binding_role(owner: ast.AST | None, name: str, depth: int = 0) -> str:
        """with ... as handle 的 binding 从 context call 的 typed role 继承。"""
        if owner is None or depth > 4:
            return ""
        for node in ast.walk(owner):
            if not isinstance(node, ast.With) or not _owned_by_loop(node, owner):
                continue
            for item in node.items:
                if not (isinstance(item.optional_vars, ast.Name) and item.optional_vars.id == name):
                    continue
                context = item.context_expr
                role = _call_role(context, owner, depth + 1) if isinstance(context, ast.Call) else ""
                if role in {_ROLE_FILE, _ROLE_CONN, _ROLE_DUCKCONN, _ROLE_CURSOR}:
                    return role
        return ""

    def _imported_entry_name(expr: ast.expr) -> str:
        if isinstance(expr, ast.Name) and expr.id in imports:
            entry = imports[expr.id]
            return f"{entry.module}.{entry.name}" if entry.name else entry.module
        return ""

    def _is_reflection(expr: ast.expr) -> bool:
        """__dict__/__class__ namespace/method lookup：不当普通 dict/data。"""
        return isinstance(expr, ast.Attribute) and expr.attr in {"__dict__", "__class__"}


    def _foreign_call_role(node: ast.expr) -> str:
        """显式 typed 的外部/import API；未列出/非 canonical/被重绑即 ""。"""
        name = _call_name(node, imports)
        if name not in _FOREIGN_NAME_API or not _no_api_rebind(node):
            return ""
        return _FOREIGN_NAME_API[name]

    def _provider_call_role(node: ast.expr) -> str:
        provider, member = _provider_of(node)
        if not provider:
            return ""
        return _provider_member_role(provider, member)

    def _merge_states(states: list[str]) -> str:
        """cap > unknown > data：容器/选择里出现 capability 即 join 为 cap。"""
        if any(state == "cap" for state in states):
            return "cap"
        if any(state == "unknown" for state in states):
            return "unknown"
        return "data"

    def _selected_state(
        container: ast.expr,
        key: ast.expr | None,
        owner: ast.AST | None,
        depth: int = 0,
        default: ast.expr | None = None,
    ) -> str | None:
        """literal/单绑定容器按 key 选出元素状态；不可枚举选择返回 None。"""
        if depth > 4:
            return "unknown"
        candidates: list[ast.expr] = []
        if isinstance(container, (ast.List, ast.Tuple)):
            candidates = list(container.elts)
        elif isinstance(container, ast.Dict):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                for item_key, item_value in zip(container.keys, container.values, strict=False):
                    if (
                        isinstance(item_key, ast.Constant)
                        and item_key.value == key.value
                    ):
                        return _state(item_value, owner, depth + 1)
                return _state(default, owner, depth + 1) if default is not None else "unknown"
            return _merge_states([_state(value, owner, depth + 1) for value in container.values])
        elif isinstance(container, ast.Name):
            values = _assigned_values(owner, container.id)
            if len(values) != 1 or not isinstance(values[0], (ast.List, ast.Tuple, ast.Dict)):
                return "unknown"
            return _selected_state(values[0], key, owner, depth + 1, default)
        elif isinstance(container, ast.Attribute):
            class_name = _local_class_of(container.value, owner)
            if not class_name:
                return "unknown"
            values = _class_field_values(class_name).get(container.attr) or []
            if len(values) != 1 or not isinstance(values[0], (ast.List, ast.Tuple, ast.Dict)):
                return "unknown"
            return _selected_state(values[0], key, owner, depth + 1, default)
        else:
            return None
        if isinstance(key, ast.Constant) and isinstance(key.value, int):
            if 0 <= key.value < len(candidates):
                return _state(candidates[key.value], owner, depth + 1)
            return _state(default, owner, depth + 1) if default is not None else "unknown"
        return _merge_states([_state(item, owner, depth + 1) for item in candidates])

    def _alias_names(name: str, depth: int = 0) -> set[str]:
        """alias graph：容器/字段的共享引用与 unpack target 归到同一 owner。"""
        if depth > 4:
            return {name}
        aliases: set[str] = {name}
        changed = True
        while changed:
            changed = False
            for node in ast.walk(tree):
                target: ast.expr | None = None
                value: ast.expr | None = None
                if isinstance(node, ast.Assign) and len(node.targets) == 1:
                    target, value = node.targets[0], node.value
                elif isinstance(node, ast.AnnAssign) and node.value is not None:
                    target, value = node.target, node.value
                if target is None or value is None:
                    continue
                target_text = ast.unparse(target)
                value_text = ast.unparse(value)
                if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, ast.Name):
                    if value.id in aliases:
                        for element in target.elts:
                            if isinstance(element, ast.Name) and element.id not in aliases:
                                aliases.add(element.id)
                                changed = True
                    continue
                if value_text in aliases and target_text not in aliases:
                    aliases.add(target_text)
                    changed = True
                if (
                    isinstance(value, (ast.Tuple, ast.List))
                    and any(ast.unparse(element) in aliases for element in value.elts)
                    and target_text not in aliases
                ):
                    aliases.add(target_text)
                    changed = True
                if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                    target_class = _local_class_of(target.value, None)
                    if target_class and f"{target_class}.{target.attr}" not in aliases:
                        aliases.add(f"{target_class}.{target.attr}")
                        changed = True
                if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
                    value_class = _local_class_of(value.value, None)
                    if value_class and f"{value_class}.{value.attr}" in aliases:
                        if target_text not in aliases:
                            aliases.add(target_text)
                            changed = True
                        kind = f"{value_class}.{value.attr}"
                        if kind not in aliases:
                            aliases.add(kind)
                            changed = True
        return aliases

    def _alias_matches(expr: ast.expr, aliases: set[str]) -> bool:
        text = ast.unparse(expr)
        if text in aliases:
            return True
        if isinstance(expr, ast.Attribute):
            class_name = _local_class_of(expr.value, None)
            if class_name and f"{class_name}.{expr.attr}" in aliases:
                return True
            if (
                isinstance(expr.value, ast.Name)
                and expr.value.id in local_class_defs
                and f"{expr.value.id}.{expr.attr}" in aliases
            ):
                return True
        return False

    def _helper_param_unsafe(
        helper: ast.FunctionDef, param: str, depth: int = 0
    ) -> bool:
        """本 scope helper 形参被改造成 capability/mutable container 或转发出去。"""
        if depth > 4:
            return True
        for node in ast.walk(helper):
            if (
                isinstance(node, ast.AugAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == param
                and _state(node.value, helper, depth + 1) != "data"
            ):
                return True
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Name)
                        and target.id == param
                        and _state(node.value, helper, depth + 1) != "data"
                    ):
                        return True
                    if (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == param
                        and _state(node.value, helper, depth + 1) != "data"
                    ):
                        return True
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if not (
                    isinstance(node.func.value, ast.Name) and node.func.value.id == param
                ):
                    continue
                if node.func.attr not in _CONTAINER_MUTATORS:
                    continue
                if any(isinstance(arg, ast.Starred) for arg in node.args):
                    return True
                if any(_state(arg, helper, depth + 1) != "data" for arg in node.args):
                    return True
            if isinstance(node, ast.Call):
                callee = node.func
                if (
                    isinstance(callee, ast.Attribute)
                    and isinstance(callee.value, ast.Name)
                    and callee.value.id == param
                    and callee.attr not in _DATA_METHODS
                ):
                    return True
                if (
                    isinstance(callee, ast.Name)
                    and callee.id not in local_functions
                    and callee.id not in _PURE_BUILTINS
                    and callee.id not in _BUILTIN_CALLABLE_NAMES
                    and any(
                        isinstance(arg, ast.Name) and arg.id == param
                        for arg in node.args
                    )
                ):
                    return True
        return False

    def _alias_mutation_scan(
        aliases: set[str], owner: ast.AST | None, depth: int = 0
    ) -> bool:
        """沿 alias graph 与 scope 看全部 mutation（含非 literal infix/AugAssign/unpack）。"""
        if depth > 4:
            return True
        expanded = _alias_names(next(iter(aliases))) if len(aliases) == 1 else set(aliases)
        for candidate in list(aliases):
            expanded |= _alias_names(candidate)
        scan_root: ast.AST = owner if owner is not None else tree
        for node in ast.walk(scan_root):
            if owner is not None and not _owned_by_loop(node, owner):
                continue
            if (
                isinstance(node, ast.AugAssign)
                and _alias_matches(node.target, expanded)
                and _state(node.value, owner, depth + 1) != "data"
            ):
                return True
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Subscript) and _alias_matches(
                        target.value, expanded
                    ):
                        if _state(node.value, owner, depth + 1) != "data":
                            return True
                    elif _alias_matches(target, expanded) and _state(
                        node.value, owner, depth + 1
                    ) != "data":
                        return True
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in _CONTAINER_MUTATORS:
                continue
            if not _alias_matches(node.func.value, expanded):
                continue
            if any(isinstance(arg, ast.Starred) for arg in node.args):
                return True
            if any(_state(arg, owner, depth + 1) != "data" for arg in node.args):
                return True
            if any(
                _state(keyword.value, owner, depth + 1) != "data"
                for keyword in node.keywords
            ):
                return True
            for arg in node.args:
                if isinstance(arg, ast.Name) and not _assigned_values(owner, arg.id) and arg.id not in imports and arg.id not in local_class_defs:
                    return True
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            helper = local_functions.get(node.func.id)
            if helper is None:
                continue
            params = [argument.arg for argument in helper.args.posonlyargs + helper.args.args]
            for index, arg in enumerate(node.args):
                if index >= len(params) or not isinstance(arg, ast.Name):
                    continue
                if arg.id in expanded and _helper_param_unsafe(helper, params[index], depth + 1):
                    return True
        return False

    def _state(expr: ast.expr, owner: ast.AST | None, depth: int = 0) -> str:
        """shared value-resolution：cap / unknown / data 三态（unknown 按 unresolved）。"""
        if depth > 4:
            return "unknown"
        if isinstance(expr, ast.Constant):
            # None 不是 resource；optional 参数/值按 data 处理，是否可为空由调用契约判定。
            return "data"
        if isinstance(expr, ast.JoinedStr):
            return _merge_states(
                [
                    _state(value.value, owner, depth + 1)
                    for value in expr.values
                    if isinstance(value, ast.FormattedValue)
                ]
            )
        if isinstance(expr, ast.Starred):
            return _state(expr.value, owner, depth + 1)
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return _merge_states([_state(element, owner, depth + 1) for element in expr.elts])
        if isinstance(expr, ast.Dict):
            return _merge_states(
                [_state(value, owner, depth + 1) for value in expr.values]
                + [_state(key, owner, depth + 1) for key in expr.keys if key is not None]
            )
        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            return "unknown"
        if isinstance(expr, ast.IfExp):
            return _merge_states(
                [_state(expr.body, owner, depth + 1), _state(expr.orelse, owner, depth + 1)]
            )
        if isinstance(expr, ast.BoolOp):
            return _merge_states([_state(value, owner, depth + 1) for value in expr.values])
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Add, ast.Mult)):
            left = _state(expr.left, owner, depth + 1)
            right = _state(expr.right, owner, depth + 1)
            if "cap" in {left, right}:
                return "cap"
            if "unknown" in {left, right}:
                return "unknown"
            return "data"
        if isinstance(expr, ast.Name):
            if expr.id in local_class_defs:
                return "cap"
            entry = imports.get(expr.id)
            if entry is not None and entry.name is None:
                return "cap"
            full_name = _imported_entry_name(expr)
            if full_name and full_name in _FOREIGN_TYPE_ROLES:
                return "cap"
            if _local_class_of(expr, owner):
                return "cap"
            role = _expr_role(expr, owner, depth + 1)
            states = [
                _state(value, owner, depth + 1)
                for value in _assigned_values(owner, expr.id)
            ]
            states.extend(
                _state(value, owner, depth + 1)
                for value in instance_values.get(expr.id) or []
            )
            if role in _RESOURCE_ROLES:
                return "cap"
            if _container_binding_mutated(expr.id, owner, depth + 1):
                return "unknown"
            if states:
                merged = _merge_states(states)
                if role in _SAFE_DATA_ROLES | _TYPED_VALUE_ROLES and merged == "unknown":
                    return "unknown"
                return merged
            if role in _SAFE_DATA_ROLES | _TYPED_VALUE_ROLES:
                return "data"
            # 无 binding/无 owner 来源的 Name 不是 data 证明（未知值可能是 resource）。
            return "unknown"
        if isinstance(expr, ast.Attribute):
            class_name = _local_class_of(expr.value, owner)
            if class_name:
                states = [
                    _state(value, owner, depth + 1)
                    for value in _class_field_values(class_name).get(expr.attr) or []
                ]
                role = _field_value_role(class_name, expr.attr, depth + 1)
                if role in _RESOURCE_ROLES:
                    return "cap"
                if _class_field_mutated(class_name, expr.attr, depth + 1):
                    return "unknown"
                if states:
                    return _merge_states(states)
                if role in _SAFE_DATA_ROLES | _TYPED_VALUE_ROLES:
                    return "data"
                klass = local_class_defs.get(class_name)
                if klass is not None and _class_field_data(klass, expr.attr):
                    # dataclass/AnnAssign 类字段是 owner-local 的真实数据定义（不是任意
                    # .validate 同名 API）：TableSpec.table 之类按数据值处理。
                    return "data"
                return "unknown"
            root: ast.expr = expr
            while isinstance(root, ast.Attribute):
                root = root.value
            role = _expr_role(expr, owner, depth + 1)
            if isinstance(root, ast.Name) and root.id in imports:
                return "cap" if role in _RESOURCE_ROLES else ("data" if role in _SAFE_DATA_ROLES | _TYPED_VALUE_ROLES else "unknown")
            return "cap" if role in _RESOURCE_ROLES else ("data" if role in _SAFE_DATA_ROLES | _TYPED_VALUE_ROLES else "unknown")
        if isinstance(expr, ast.Subscript):
            selected = _selected_state(expr.value, expr.slice, owner, depth + 1)
            if selected is not None:
                return selected
            base_state = _state(expr.value, owner, depth + 1)
            if base_state == "data":
                return "data"
            return "unknown" if base_state == "unknown" else "cap"
        if isinstance(expr, ast.Call):
            callee = expr.func
            if isinstance(callee, ast.Attribute) and callee.attr in {
                "get",
                "pop",
                "setdefault",
                "__getitem__",
            }:
                key = expr.args[0] if expr.args else None
                default = expr.args[1] if len(expr.args) > 1 else None
                selected = _selected_state(callee.value, key, owner, depth + 1, default)
                if selected is not None:
                    return selected
                return "unknown"
            role = _expr_role(expr, owner, depth + 1)
            if role in _RESOURCE_ROLES:
                instance_class = _expr_instance_class(expr)
                if instance_class:
                    return "cap" if instance_class in verified_readers else "data"
                return "cap"
            if role in _SAFE_DATA_ROLES | _TYPED_VALUE_ROLES:
                return "data"
            states = [
                _state(argument, owner, depth + 1)
                for argument in expr.args
                if not isinstance(argument, ast.Starred)
            ] + [_state(keyword.value, owner, depth + 1) for keyword in expr.keywords]
            # 未声明逃逸契约的 callee：实参全是 data 时结果按 data 处理（纯文本/数据
            # helper 的 BinOp/f-string 结果）；出现 capability/未证实参才按 unresolved。
            if any(state == "cap" for state in states):
                return "cap"
            if any(state == "unknown" for state in states):
                return "unknown"
            return "data"
        return "unknown"

    def _capability_argument(
        expr: ast.expr, owner: ast.AST | None, depth: int = 0
    ) -> bool:
        """capability = shared value-resolution 结果不是 raw data。"""
        return _state(expr, owner, depth) != "data"

    def _container_binding_mutated(
        name: str, owner: ast.AST | None, depth: int = 0
    ) -> bool:
        """沿 alias graph 与 scope 看容器 mutation（含非 literal infix/AugAssign）。"""
        return _alias_mutation_scan({name}, owner, depth)

    def _class_field_mutated(
        class_name: str, field: str, depth: int = 0
    ) -> bool:
        """file-local class 字段被 owner-scoped 的类内/类外写入才 taint。

        不能用整树 alias graph 的裸文本匹配：其它 scope 里同名字段/局部变量写入
        （例如把 TableSpec.table 读进 local var 后再赋值）不能搅混 owner 身份。
        """
        if depth > 4:
            return True
        klass = local_class_defs.get(class_name)
        if klass is None:
            return True
        for node in ast.walk(klass):
            value = getattr(node, "value", None)
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            else:
                continue
            for target in targets:
                root = target
                while isinstance(root, (ast.Subscript, ast.Starred)):
                    root = root.value
                if (
                    isinstance(root, ast.Attribute)
                    and root.attr == field
                    and isinstance(root.value, ast.Name)
                    and root.value.id in {"self", "cls"}
                    and (value is None or _state(value, None, depth + 1) != "data")
                ):
                    return True
        for node in ast.walk(tree):
            value = getattr(node, "value", None)
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.Delete)):
                targets = [node.target]
            for target in targets:
                root = target
                while isinstance(root, (ast.Subscript, ast.Starred)):
                    root = root.value
                if not (isinstance(root, ast.Attribute) and root.attr == field):
                    continue
                base = root.value
                owner_class = _local_class_of(base, None)
                class_object = isinstance(base, ast.Name) and base.id == class_name
                if (owner_class == class_name or class_object) and (
                    value is None or _state(value, None, depth + 1) != "data"
                ):
                    return True
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr not in _CONTAINER_MUTATORS:
                    continue
                root = node.func.value
                while isinstance(root, (ast.Subscript, ast.Starred)):
                    root = root.value
                if not (isinstance(root, ast.Attribute) and root.attr == field):
                    continue
                base = root.value
                if _local_class_of(base, None) == class_name or (
                    isinstance(base, ast.Name) and base.id == class_name
                ):
                    return True
        return False

    def _sqlite_store_path_ctor(node: ast.Call) -> bool:
        """真实 app.core.storage.sqlite_store.SQLiteStore(paths=<DatabasePathSet>)。

        只认 canonical constructor + 唯一 keyword paths 且实参是已证 PathSet
        locator；普通 str/dict/object/FakePaths.validate() 都不成立，也不把
        SQLiteStore 当任意 capability sink 或 readonly 工厂 fall through。
        """
        if _call_name(node.func, imports) != "app.core.storage.sqlite_store.SQLiteStore":
            return False
        if node.args or len(node.keywords) != 1:
            return False
        keyword = node.keywords[0]
        if keyword.arg != "paths" or isinstance(keyword.value, ast.Starred):
            return False
        owner = enclosing_function_by_node.get(id(node))
        return _expr_role(keyword.value, owner, 1) == _ROLE_PATHSET

    def _proven_argument_api(node: ast.Call) -> bool:
        if _sqlite_store_path_ctor(node):
            return True
        if isinstance(node.func, ast.Name):
            if node.func.id in _PURE_BUILTINS or node.func.id in _BUILTIN_CALLABLE_NAMES:
                return True
            if node.func.id in local_functions or node.func.id in local_class_defs:
                return True
            return bool(_foreign_call_role(node.func) or _provider_call_role(node.func))
        if isinstance(node.func, ast.Attribute):
            if _readonly_dataframe(node, enclosing_function_by_node.get(id(node)), 1):
                return True
            return bool(_foreign_call_role(node.func) or _provider_call_role(node.func))
        return False

    def _field_value_role(class_name: str, field: str, depth: int = 0) -> str:
        if depth > 5:
            return ""
        values = _class_field_values(class_name).get(field) or []
        roles: set[str] = set()
        for value in values:
            role = _expr_role(value, None, depth + 1)
            if role == _ROLE_NONE:
                continue
            roles.add(role)
        if len(roles) == 1:
            only = next(iter(roles))
            if only in {_ROLE_DATA, _ROLE_CONN, _ROLE_CURSOR, _ROLE_DATAFRAME}:
                return only
        # 字段来源与局部变量同一 value-role：dataclass/AnnAssign 的显式
        # annotation（不含 Any/object/Generic）可给出 provider 明确角色。
        klass = local_class_defs.get(class_name)
        if klass is not None:
            for statement in klass.body:
                if (
                    isinstance(statement, ast.AnnAssign)
                    and isinstance(statement.target, ast.Name)
                    and statement.target.id == field
                ):
                    annotation_role = _annotation_role(statement.annotation)
                    if annotation_role:
                        return annotation_role
            for member in klass.body:
                if not isinstance(member, ast.FunctionDef):
                    continue
                for argument in member.args.posonlyargs + member.args.args + member.args.kwonlyargs:
                    if argument.arg != field:
                        continue
                    annotation_role = _annotation_role(argument.annotation)
                    if annotation_role:
                        return annotation_role
        return ""

    def _attribute_role(expr: ast.Attribute, owner: ast.AST | None, depth: int = 0) -> str:
        if depth > 10:
            return _ROLE_UNKNOWN
        class_name = _local_class_of(expr.value, owner)
        if class_name:
            property_role = reader_property_roles.get((class_name, expr.attr))
            if property_role:
                return property_role
            method = _method_defs(class_name).get(expr.attr)
            if method is not None:
                return _return_role_of(method, depth + 1)
            field_role = _field_value_role(class_name, expr.attr, depth + 1)
            if field_role:
                return field_role
            if _field_kind_of(expr) == "plain":
                # file-local 类实例上的 plain dict/list 字段是数据容器，不是 namespace。
                return _ROLE_DATA
            # self.attr / self.namespace 未证 readonly cursor/conn/dataframe 时不能当数据。
            return _ROLE_UNKNOWN
        if _is_reflection(expr):
            return _ROLE_UNKNOWN
        receiver_role = _expr_role(expr.value, owner, depth + 1)
        if receiver_role == _ROLE_FILEMETA:
            # pyarrow ParquetFile 只暴露只读元信息/数据属性；文件句柄或 DB 能力都不从这里来。
            if expr.attr in {"metadata", "schema"}:
                return _ROLE_FILEMETA
            if expr.attr in {"num_rows", "num_columns", "num_row_groups"}:
                return _ROLE_DATA
            return _ROLE_UNKNOWN
        if receiver_role == _ROLE_PATHSET:
            # DatabasePathSet 只是路径 locator：字段仍是 Path/环境枚举，不是
            # 任意 DB 控制权限；未知成员不能按 data 放行。
            if expr.attr in {"duckdb_path", "sqlite_path", "run_root"}:
                return _ROLE_PATH
            if expr.attr == "env":
                return _ROLE_DATA
            return _ROLE_UNKNOWN
        if receiver_role == _ROLE_DATA:
            return _ROLE_DATA
        if receiver_role == _ROLE_PATH:
            if expr.attr in {"parent", "anchor"}:
                return _ROLE_PATH
            if expr.attr in {"name", "stem", "suffix", "suffixes"}:
                return _ROLE_DATA
            return _ROLE_UNKNOWN
        if _field_kind_of(expr) == "plain":
            # file-local 类的 plain dict/list 字段：属性访问仍是数据，不是 namespace。
            return _ROLE_DATA
        return _ROLE_UNKNOWN

    def _readonly_dataframe(expr: ast.Call, owner: ast.AST | None, depth: int = 0) -> bool:
        callee = expr.func
        if not isinstance(callee, ast.Attribute) or callee.attr != "read_sql_query":
            return False
        if not _trusted_call(callee, "pandas.read_sql_query"):
            return False
        if len(expr.args) < 2 or expr.keywords or isinstance(expr.args[1], ast.Starred):
            return False
        head = _sql_text_head(expr.args[0])
        if head is None:
            return False
        fact = readonly_sql_fact(head)
        if fact is None or fact.kind not in {"select", "readonly_pragma"}:
            return False
        return _expr_role(expr.args[1], owner, depth + 1) == _ROLE_CONN

    def _call_role(expr: ast.Call, owner: ast.AST | None, depth: int = 0) -> str:
        if depth > 10:
            return _ROLE_UNKNOWN
        callee = expr.func
        if isinstance(callee, ast.Name):
            if callee.id == "object":
                # object() 是 bare instance，不是 data；它不能作为 value-role 证据。
                return _ROLE_UNKNOWN
            if callee.id in _PURE_BUILTINS:
                if callee.id in {"str", "repr", "format", "len", "bool"}:
                    return _ROLE_DATA
                roles = {_expr_role(argument, owner, depth + 1) for argument in expr.args}
                return _ROLE_DATA if roles <= _SAFE_DATA_ROLES else _ROLE_UNKNOWN
            if callee.id in local_class_defs:
                # 已证 dataclass/NamedTuple 纯 data 类构造是 DATA，但构造实参必须
                # 全部是已证 data（不能把 connection/resource 藏进 data record）；
                # opaque class 仍是 INSTANCE，不做任意 class identity replacement。
                if (
                    _data_class(callee.id)
                    and all(
                        _expr_role(argument, owner, depth + 1)
                        in _SAFE_DATA_ROLES | {_ROLE_NONE}
                        for argument in expr.args
                    )
                    and all(
                        keyword.arg is not None
                        and _expr_role(keyword.value, owner, depth + 1)
                        in _SAFE_DATA_ROLES | {_ROLE_NONE}
                        for keyword in expr.keywords
                    )
                ):
                    return _ROLE_DATA
                return _ROLE_INSTANCE
            helper = local_functions.get(callee.id)
            if helper is not None:
                return _return_role_of(helper, depth + 1)
            foreign_role = _foreign_call_role(callee)
            if foreign_role:
                return foreign_role
            provider_role = _provider_call_role(callee)
            if provider_role:
                return provider_role
            if _sqlite_store_path_ctor(expr):
                return _ROLE_SQLITESTORE
            return _ROLE_UNKNOWN
        if not isinstance(callee, ast.Attribute):
            return _ROLE_UNKNOWN
        if _is_reflection(callee.value):
            return _ROLE_UNKNOWN
        if _readonly_dataframe(expr, owner, depth + 1):
            return _ROLE_DATAFRAME
        provider, member = _provider_of(callee)
        if provider:
            provider_role = _provider_member_role(provider, member)
            if provider_role:
                return provider_role
        class_name = _local_class_of(callee.value, owner)
        if class_name:
            method = _method_defs(class_name).get(callee.attr)
            if method is not None:
                return _return_role_of(method, depth + 1)
            return _ROLE_UNKNOWN
        receiver_role = _expr_role(callee.value, owner, depth + 1)
        if receiver_role == _ROLE_PATHSET:
            # 真实 owner 契约 app/core/storage/path_policy.py::DatabasePathSet.validate
            # 返回 DatabasePathSet；只认无参 validate()，其它同名方法不授角色。
            if callee.attr == "validate" and not expr.args and not expr.keywords:
                return _ROLE_PATHSET
            return _ROLE_UNKNOWN
        if receiver_role == _ROLE_CONN:
            if callee.attr in {"execute", "cursor"}:
                return _ROLE_CURSOR
            if callee.attr in {"close"}:
                return _ROLE_NONE
        if receiver_role == _ROLE_CURSOR:
            if callee.attr in {"fetchone", "fetchall", "fetchmany", "fetchrow"}:
                return _ROLE_DATA
            if callee.attr == "close":
                return _ROLE_NONE
        if receiver_role == _ROLE_DATAFRAME:
            if callee.attr in _DATAFRAME_FILE_METHODS:
                return _ROLE_NONE
            if callee.attr in {
                "head",
                "tail",
                "copy",
                "reset_index",
                "rename",
                "merge",
                "sort_values",
                "filter",
                "assign",
                "dropna",
                "fillna",
            }:
                return _ROLE_DATAFRAME
        if receiver_role == _ROLE_DATA and callee.attr in _DATA_METHODS:
            return _ROLE_DATA
        if receiver_role == _ROLE_FILE:
            if callee.attr in {"read", "readline", "readlines", "readinto"}:
                return _ROLE_DATA
            if callee.attr in {"write", "writelines", "flush", "close", "seek", "truncate"}:
                return _ROLE_NONE
        if receiver_role == _ROLE_HASH:
            if callee.attr == "update":
                return _ROLE_NONE
            if callee.attr in {"hexdigest", "digest"}:
                return _ROLE_DATA
            if callee.attr == "copy":
                return _ROLE_HASH
        if receiver_role == _ROLE_DUCKCONN and callee.attr in _CONN_METHODS:
            return _ROLE_CURSOR if callee.attr in {"execute", "cursor"} else _ROLE_NONE
        if receiver_role == _ROLE_DUCKSTORE:
            if callee.attr == "read_connection":
                return _ROLE_DUCKCONN
            if callee.attr in {"close"}:
                return _ROLE_NONE
            # 真实 DuckDBStore typed 接口：SQL 文本仍由 schema 证明逐条审计，
            # 这里只给返回角色/非 namespace 写身份，不等于 SQL 授权。
            if callee.attr == "read_query":
                return _ROLE_DATA
            if callee.attr == "_assert_simple_identifier":
                if len(expr.args) == 1 and not expr.keywords:
                    return _ROLE_DATA
                return _ROLE_UNKNOWN
            if callee.attr in {"transaction", "write_connection"}:
                return _ROLE_DUCKCONN
            if callee.attr == "execute_script":
                return _ROLE_NONE
        if receiver_role == _ROLE_SQLITESTORE:
            # 真实 SQLiteStore typed 接口；SQL 文本仍由具体证明逐条审计。
            if callee.attr in {"transaction", "connection"}:
                return _ROLE_CONN
            if callee.attr == "execute":
                return _ROLE_NONE
            if callee.attr == "query":
                return _ROLE_DATA
            if callee.attr == "db_path":
                return _ROLE_PATH
            if callee.attr == "paths":
                return _ROLE_PATHSET
        if receiver_role == _ROLE_PATH:
            if callee.attr in {"is_file", "is_dir", "exists", "stat"}:
                if expr.args or expr.keywords:
                    return _ROLE_UNKNOWN
                return _ROLE_DATA
            if callee.attr in {"read_text", "read_bytes"}:
                # Path.read_text/read_bytes 只有无位置参数、仅有 literal encoding/errors
                # 才是真实只读文本读取；未知 kwargs 不能因 receiver 是 Path 就放行。
                if expr.args:
                    return _ROLE_UNKNOWN
                for keyword in expr.keywords:
                    if keyword.arg not in {"encoding", "errors"} or not (
                        isinstance(keyword.value, ast.Constant)
                        and isinstance(keyword.value.value, str)
                    ):
                        return _ROLE_UNKNOWN
                return _ROLE_DATA
            if callee.attr == "open":
                # 只认 literal 只读 mode（默认 r）；open("w") 不是只读文件打开。
                mode = "r"
                if expr.args:
                    if len(expr.args) > 1 or not (
                        isinstance(expr.args[0], ast.Constant)
                        and isinstance(expr.args[0].value, str)
                    ):
                        return _ROLE_UNKNOWN
                    mode = expr.args[0].value
                if not mode or any(character not in "rbt" for character in mode):
                    return _ROLE_UNKNOWN
                for keyword in expr.keywords:
                    if keyword.arg not in {"encoding", "errors"} or not (
                        isinstance(keyword.value, ast.Constant)
                        and isinstance(keyword.value.value, str)
                    ):
                        return _ROLE_UNKNOWN
                return _ROLE_FILE
            if callee.attr in {"unlink", "mkdir", "touch", "rmdir", "rename", "replace"}:
                return _ROLE_NONE
            if callee.attr in {"iterdir", "glob", "rglob", "is_relative_to"}:
                return _ROLE_DATA
            if callee.attr in {
                "write_text",
                "write_bytes",
            }:
                return _ROLE_NONE
            if callee.attr in {
                "resolve",
                "absolute",
                "expanduser",
                "with_suffix",
                "with_name",
                "joinpath",
            }:
                return _ROLE_PATH
        if receiver_role == _ROLE_MATCH and callee.attr in {
            "groups",
            "group",
            "start",
            "end",
            "span",
        }:
            return _ROLE_DATA
        if receiver_role == _ROLE_MATCH:
            if callee.attr in {"match", "search", "fullmatch"}:
                return _ROLE_MATCH
            if callee.attr in {"findall", "finditer", "split", "sub", "subn"}:
                return _ROLE_DATA
        if receiver_role == _ROLE_LOGGER:
            if callee.attr in {"info", "warning", "error", "debug", "critical", "exception", "log"}:
                return _ROLE_NONE
            if callee.attr in {"isEnabledFor", "getEffectiveLevel"}:
                return _ROLE_DATA
        if receiver_role == _ROLE_PARSER:
            if callee.attr in {
                "add_argument",
                "add_argument_group",
                "add_mutually_exclusive_group",
                "add_subparsers",
                "add_parser",
                "set_defaults",
            }:
                return _ROLE_PARSER
            if callee.attr in {"parse_args", "parse_known_args"}:
                return _ROLE_DATA
            if callee.attr in {"print_help", "print_usage", "error", "exit"}:
                return _ROLE_NONE
        return _ROLE_UNKNOWN

    def _expr_role(expr: ast.expr, owner: ast.AST | None, depth: int = 0) -> str:
        if depth > 10:
            return _ROLE_UNKNOWN
        if _readonly_value(expr, depth):
            # reader 数据方法的返回是不可变数据结果，不是连接 handle。
            return _ROLE_DATA
        if isinstance(expr, ast.Constant):
            return _ROLE_NONE if expr.value is None else _ROLE_DATA
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            roles = {_expr_role(element, owner, depth + 1) for element in expr.elts}
            if roles <= _SAFE_DATA_ROLES | {_ROLE_NONE}:
                return _ROLE_DATA
            if len(roles) == 1 and next(iter(roles)) in _TYPED_VALUE_ROLES | {
                _ROLE_INSTANCE,
                _ROLE_CLASS,
                _ROLE_CONN,
                _ROLE_CURSOR,
            }:
                return next(iter(roles))
            return _ROLE_UNKNOWN
        if isinstance(expr, ast.Dict):
            roles = {_expr_role(value, owner, depth + 1) for value in expr.values}
            if roles <= _SAFE_DATA_ROLES | {_ROLE_NONE}:
                return _ROLE_DATA
            return _ROLE_UNKNOWN
        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            element = expr.value if isinstance(expr, ast.DictComp) else expr.elt
            return (
                _ROLE_DATA
                if _expr_role(element, owner, depth + 1) in _SAFE_DATA_ROLES | {_ROLE_NONE}
                else _ROLE_UNKNOWN
            )
        if isinstance(expr, ast.JoinedStr):
            roles: set[str] = set()
            for value in expr.values:
                if isinstance(value, ast.Constant):
                    roles.add(_ROLE_DATA)
                elif isinstance(value, ast.FormattedValue):
                    roles.add(_expr_role(value.value, owner, depth + 1))
                else:
                    roles.add(_ROLE_UNKNOWN)
            return _ROLE_DATA if roles <= _SAFE_DATA_ROLES else _ROLE_UNKNOWN
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            left = _expr_role(expr.left, owner, depth + 1)
            right = _expr_role(expr.right, owner, depth + 1)
            if {left, right} <= _SAFE_DATA_ROLES:
                return _ROLE_DATA
            return _ROLE_UNKNOWN
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
            if _expr_role(expr.left, owner, depth + 1) == _ROLE_PATH:
                return _ROLE_PATH
            return _ROLE_UNKNOWN
        if isinstance(expr, ast.BoolOp):
            roles = {_expr_role(value, owner, depth + 1) for value in expr.values}
            if roles <= _SAFE_DATA_ROLES:
                return _ROLE_DATA
            return _ROLE_UNKNOWN
        if isinstance(expr, ast.IfExp):
            roles = {
                _expr_role(expr.body, owner, depth + 1),
                _expr_role(expr.orelse, owner, depth + 1),
            }
            if len(roles) == 1 and next(iter(roles)) in _SAFE_DATA_ROLES:
                return next(iter(roles))
            if roles <= _SAFE_DATA_ROLES:
                return _ROLE_DATA
            return _ROLE_UNKNOWN
        if isinstance(expr, ast.Starred):
            return _expr_role(expr.value, owner, depth + 1)
        if isinstance(expr, ast.Subscript):
            base = _expr_role(expr.value, owner, depth + 1)
            if base in _SAFE_DATA_ROLES or base == _ROLE_CURSOR:
                return base
            return _ROLE_UNKNOWN
        if isinstance(expr, ast.Attribute):
            if _is_reflection(expr):
                return _ROLE_UNKNOWN
            return _attribute_role(expr, owner, depth + 1)
        if isinstance(expr, ast.Call):
            return _call_role(expr, owner, depth + 1)
        if isinstance(expr, ast.Name):
            if expr.id in module_like_names:
                return _ROLE_UNKNOWN
            if _class_object_name(expr.id, owner):
                return _ROLE_CLASS
            entry = imports.get(expr.id)
            if entry is not None and entry.name is not None:
                # from-import 的 typed 名字（date/Path/DuckDBStore...）本身有角色，
                # 否则 x.y 链在 attr 解析前就被当成 UNKNOWN。
                foreign_role = _FOREIGN_TYPE_ROLES.get(f"{entry.module}.{entry.name}", "")
                if foreign_role:
                    return foreign_role
                module_root = entry.module.split(".", 1)[0]
                if module_root in _PROVIDER_MODULE_ROLES:
                    provider_role = _provider_member_role(module_root, entry.name)
                    if provider_role:
                        return provider_role
            if owner is not None:
                binding_role = _with_binding_role(owner, expr.id, depth)
                if binding_role:
                    return binding_role
                annotation = _param_annotation(owner, expr.id)
                if annotation is not None:
                    annotation_role = _annotation_role(annotation)
                    if annotation_role:
                        return annotation_role
                    guarded_role = _guarded_param_role(owner, expr.id)
                    if guarded_role:
                        return guarded_role
                    actual_role = _actual_param_role(owner, expr.id, depth)
                    return actual_role if actual_role else _ROLE_UNKNOWN
                params = {
                    argument.arg
                    for argument in (
                        owner.args.posonlyargs
                        + owner.args.args
                        + owner.args.kwonlyargs
                    )
                }
                if owner.args.vararg is not None:
                    params.add(owner.args.vararg.arg)
                if owner.args.kwarg is not None:
                    params.add(owner.args.kwarg.arg)
                if expr.id in params:
                    if owner.args.kwarg is not None and expr.id == owner.args.kwarg.arg:
                        # **kwargs 不能一律当 DATA：必须看调用点 positional/keywords
                        # 展开后的元素；native module.__dict__ 展开仍是未证来源。
                        actual_role = _actual_param_role(owner, expr.id, depth)
                        return actual_role if actual_role == _ROLE_DATA else _ROLE_UNKNOWN
                    if owner.args.vararg is not None and expr.id == owner.args.vararg.arg:
                        # *args 的元素来源必须可由调用点枚举（vararg 形状无法静态归属即失败）。
                        actual_role = _actual_param_role(owner, expr.id, depth)
                        return actual_role if actual_role == _ROLE_DATA else _ROLE_UNKNOWN
                    guarded_role = _guarded_param_role(owner, expr.id)
                    if guarded_role:
                        return guarded_role
                    actual_role = _actual_param_role(owner, expr.id, depth)
                    return actual_role if actual_role else _ROLE_UNKNOWN
            values = _assigned_values(owner, expr.id)
            if not values:
                values = instance_values.get(expr.id) or []
            if not values and owner is not None:
                module_events = inventory.bindings(
                    expr.id, inventory.module_scope_id, value_only=True
                )
                if (
                    len(module_events) == 1
                    and module_events[0].value_node is not None
                    and not module_events[0].conditional
                    and not module_events[0].unproven
                ):
                    values = [module_events[0].value_node]
            if not values:
                loop_role = _loop_item_role(owner, expr.id, depth)
                if loop_role:
                    return loop_role
                return _ROLE_UNKNOWN
            roles = {_expr_role(value, owner, depth + 1) for value in values}
            if len(roles) == 1 and next(iter(roles)) in _SAFE_DATA_ROLES | {_ROLE_CURSOR}:
                return next(iter(roles))
            if len(roles) == 1 and next(iter(roles)) in _TYPED_VALUE_ROLES:
                return next(iter(roles))
            if roles <= _SAFE_DATA_ROLES:
                return _ROLE_DATA
            return _ROLE_UNKNOWN
        return _ROLE_UNKNOWN

    def _local_owner_attr(call: ast.Call, receiver: ast.expr) -> bool:
        """self.<field> / local-class 实例字段：owner 是 file-local 类，字段来源另证。"""
        if (
            isinstance(receiver, ast.Attribute)
            and isinstance(receiver.value, ast.Name)
            and receiver.value.id in {"self", "cls"}
        ):
            class_name = _enclosing_class_name(call)
            return bool(class_name and receiver.attr in _class_field_values(class_name))
        class_name = _local_class_of(receiver, enclosing_function_by_node.get(id(call)))
        return bool(class_name)

    def _conn_capability_call(call: ast.Call, func: ast.Attribute) -> bool:
        """SQL conn/cursor 方法：owner 必须是本地 class 字段/实例；SQL 参数另审。"""
        if func.attr not in _CONN_METHODS:
            return False
        return _local_owner_attr(call, func.value)

    def _file_local_unknown_actual(actual: ast.expr, owner: ast.AST | None) -> bool:
        """当前文件内的 unknown factory 来源：Call 或本地绑定到 Call 的名字。"""
        if isinstance(actual, ast.Call):
            return True
        if isinstance(actual, ast.Name) and owner is not None:
            values = _assigned_values(owner, actual.id)
            if not values:
                values = instance_values.get(actual.id) or []
            return any(isinstance(value, ast.Call) for value in values)
        return False


    def _external_actual_boundary(actual: ast.expr, owner: ast.AST | None) -> bool:
        """unknown actual 只有确属文件外 context 才允许：owner 形参且文件内无调用点。"""
        if not isinstance(actual, ast.Name) or not isinstance(
            owner, (ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            return False
        parameters = {
            argument.arg
            for argument in owner.args.posonlyargs
            + owner.args.args
            + owner.args.kwonlyargs
        }
        if actual.id not in parameters:
            return False
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == owner.name
            ):
                return False
        return True


    def _helper_actuals_ok(
        target: ast.FunctionDef | ast.AsyncFunctionDef,
        call: ast.Call,
        owner: ast.AST | None,
        *,
        skip_first: bool,
        depth: int = 0,
    ) -> bool:
        """file-local text helper 的 call-site actual 必须是已证数据值。

        annotation=str 不能让 custom class 的 .replace/.lower/.get 自动合法：形参被
        当作字符串/数据方法 receiver（或交给已证 quote helper）时，actual 只要被证明
        是 local class/instance、class object、reader/connection 等非数据资源即 Unsupported。
        调用形状不可静态归属或 actual 来源在文件外时按既有 file-local 边界处理。
        """
        if depth > 3:
            return False
        parameters = (
            list(target.args.posonlyargs)
            + list(target.args.args)
            + list(target.args.kwonlyargs)
        )
        if skip_first and parameters:
            parameters = parameters[1:]
        if not parameters:
            return True
        mapping = _call_argument_bindings(target, call, skip_first=skip_first)
        if mapping is None:
            # *args/未知 ** 展开等无法静态归属的调用形状属于 file-local 边界。
            return True
        # 只对 SQL text/quote/escape/normalize 这类“把形参当文本”的 helper 建 call-site
        # 契约：形参被用作字符串/数据方法 receiver，或直接交给已证 quote helper。
        text_params: set[str] = set()
        parameter_names = {parameter.arg for parameter in parameters}
        for node in ast.walk(target):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr not in _DATA_METHODS:
                    continue
                root: ast.expr = node.func.value
                while isinstance(root, ast.Attribute):
                    root = root.value
                if isinstance(root, ast.Name) and root.id in parameter_names:
                    text_params.add(root.id)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in quoted_helper_names
                and len(node.args) == 1
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in parameter_names
            ):
                text_params.add(node.args[0].id)
        if not text_params:
            return True
        for parameter in parameters:
            if parameter.arg not in text_params:
                continue
            actual = mapping.get(parameter.arg)
            if actual is None:
                return False
            actual_role = _expr_role(actual, owner, depth + 1)
            if actual_role in _SAFE_DATA_ROLES:
                continue
            if actual_role != _ROLE_UNKNOWN:
                return False
        return True


    def _native_effect_free(function: ast.AST, depth: int = 0) -> bool:
        if depth > 6:
            return False
        for node in ast.walk(function):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
                targets = (
                    node.targets
                    if isinstance(node, (ast.Assign, ast.Delete))
                    else [node.target]
                )
                assigned = getattr(node, "value", None)
                for target in targets:
                    if isinstance(target, ast.Attribute):
                        if (
                            _is_module(target.value)
                            or _is_dict(target.value)
                            or _is_member(target.value)
                            or _is_native_member_value(target.value)
                            or _module_like(target.value)
                            or _value_tainted(target.value)
                        ):
                            return False
                        if (
                            isinstance(target.value, ast.Name)
                            and target.value.id in {"self", "cls"}
                            and assigned is not None
                            and (
                                _is_module(assigned)
                                or _is_dict(assigned)
                                or _is_member(assigned)
                                or _is_native_member_value(assigned)
                                or _module_like(assigned)
                                or _value_tainted(assigned)
                            )
                        ):
                            return False
                    elif isinstance(target, ast.Subscript):
                        base = target.value
                        if (
                            _is_module(base)
                            or _is_dict(base)
                            or _is_member(base)
                            or _module_dict_ref(base)
                            or _module_like(base)
                            or _value_tainted(base)
                        ):
                            return False
            if not isinstance(node, ast.Call):
                continue
            call_func = node.func
            if isinstance(call_func, (ast.Subscript, ast.Call)):
                return False
            function_owner = enclosing_function_by_node.get(id(node))
            capability_args = any(
                _capability_argument(argument, function_owner)
                for argument in node.args
                if not isinstance(argument, ast.Starred)
            ) or any(
                _capability_argument(keyword.value, function_owner) for keyword in node.keywords
            )
            if isinstance(call_func, ast.Name):
                if call_func.id in setattr_aliases or call_func.id in bound_callables:
                    return False
                target = local_functions.get(call_func.id)
                if target is not None:
                    if not _native_effect_free(target, depth + 1):
                        return False
                    continue
                if call_func.id in local_class_defs:
                    continue
                if call_func.id in _PURE_BUILTINS or call_func.id in _BUILTIN_CALLABLE_NAMES:
                    continue
                if call_func.id in imports or call_func.id in function_aliases:
                    # 外部 API 必须显式 typed：argument contract + return/effect。
                    if not (_foreign_call_role(call_func) or _provider_call_role(call_func)):
                        return False
                    if capability_args and not _proven_argument_api(node):
                        return False
                    continue
                return False
            if not isinstance(call_func, ast.Attribute):
                return False
            if call_func.attr in {
                "__setattr__",
                "__setitem__",
                "__getattribute__",
                "__call__",
                "setattr",
            }:
                return False
            if _is_reflection(call_func):
                return False
            receiver = call_func.value
            if _is_reflection(receiver):
                return False
            if _conn_capability_call(node, call_func):
                continue
            imported_root = receiver
            while isinstance(imported_root, ast.Attribute):
                imported_root = imported_root.value
            if isinstance(imported_root, ast.Name) and imported_root.id in imports:
                # import 模块/member 链上的调用必须取得真实 typed return/effect：
                # 未声明成员只有在 from-import 且无 capability 实参时才按普通外部调用，
                # 否则不能凭 import 名整体放行。
                imported_entry = imports[imported_root.id]
                call_role = _call_role(node, function_owner, 1)
                if capability_args and not _proven_argument_api(node):
                    return False
                if imported_entry.name is None:
                    # 普通 module 对象上的未知成员（pyarrow/qt 等）：没有 capability
                    # 实参时只可能是外部调用，不是本模块 namespace 写；有 capability
                    # 实参必须由 _proven_argument_api 的 canonical 契约放行。
                    continue
                if call_role == _ROLE_UNKNOWN and not _proven_argument_api(node):
                    # from-import 成员不是 canonical provider/foreign API 时不能当
                    # typed fabricator（防止 any import member 放行）。
                    return False
                continue
            if _is_native_slot(receiver, names):
                continue
            if isinstance(receiver, ast.Call):
                inner = receiver.func
                if (
                    isinstance(inner, ast.Attribute)
                    and isinstance(inner.value, ast.Name)
                    and inner.value.id in {"self", "cls"}
                ):
                    inner_class = _enclosing_class_name(receiver)
                    inner_target = (
                        _method_defs(inner_class).get(inner.attr) if inner_class else None
                    )
                    if inner_target is not None and _native_effect_free(inner_target, depth + 1):
                        continue
                    return False
            if isinstance(receiver, ast.Name) and receiver.id in {"self", "cls"}:
                class_name = _enclosing_class_name(node)
                if not class_name:
                    return False
                target = _method_defs(class_name).get(call_func.attr)
                if target is None:
                    if _call_role(node, function_owner, 1) == _ROLE_UNKNOWN:
                        return False
                    continue
                if not _native_effect_free(target, depth + 1):
                    return False
                continue
            if (
                _is_member(receiver)
                or _module_dict_ref(receiver)
                or _module_like(receiver)
                or _value_tainted(receiver)
            ):
                return False
            class_name = _local_class_of(receiver, function_owner)
            if class_name:
                target = _method_defs(class_name).get(call_func.attr)
                if target is None:
                    if _call_role(node, function_owner, 1) == _ROLE_UNKNOWN:
                        return False
                    continue
                if not _native_effect_free(target, depth + 1):
                    return False
                continue
            if capability_args and not _proven_argument_api(node):
                return False
            # 未知/非本地 receiver 的 Attribute callee 不做“默认无副作用”假设：
            # 必须由同一 value-role 模型给出 typed 返回/effect；未分类即保守失败。
            if _call_role(node, function_owner, 1) == _ROLE_UNKNOWN:
                return False
        return True

    _return_role_cache: dict[int, str] = {}
    _return_role_computing: set[int] = set()

    def _return_role_of(function: ast.FunctionDef, depth: int = 0) -> str:
        key = id(function)
        if key in _return_role_cache:
            return _return_role_cache[key]
        if depth > 10 or key in _return_role_computing:
            return _ROLE_UNKNOWN
        _return_role_computing.add(key)
        try:
            connector_role = _local_connector_role(function)
            if connector_role:
                role = connector_role
            elif not _native_effect_free(function, depth + 1):
                role = _ROLE_UNKNOWN
            else:
                returns = [
                    node.value for node in ast.walk(function) if isinstance(node, ast.Return)
                ]
                if not returns:
                    role = _ROLE_NONE
                else:
                    class_name = _enclosing_class_name(function)
                    klass = local_class_defs.get(class_name) if class_name else None
                    class_member = klass is not None and any(
                        member is function for member in klass.body
                    )
                    params = {
                        argument.arg
                        for argument in function.args.posonlyargs
                        + function.args.args
                        + function.args.kwonlyargs
                    }
                    direct_param_return = any(
                        isinstance(value, ast.Name)
                        and value.id in params
                        and _param_annotation(function, value.id) is None
                        for value in returns
                        if value is not None
                    )
                    # 未证 reader 类方法直接 return 未注解参数：callsite actual
                    # 不能把该返回值升级为 data（foreign reader result 洞）。
                    unproven_direct_param_return = bool(
                        direct_param_return
                        and class_member
                        and class_name not in verified_readers
                    )
                    roles: set[str] = set()
                    for value in returns:
                        if value is None:
                            continue
                        value_role = _expr_role(value, function, 1)
                        if value_role != _ROLE_NONE:
                            roles.add(value_role)
                    if unproven_direct_param_return:
                        role = _ROLE_UNKNOWN
                    elif not roles:
                        role = _ROLE_NONE
                    elif len(roles) == 1 and next(iter(roles)) in (
                        _SAFE_DATA_ROLES
                        | _TYPED_VALUE_ROLES
                        | {_ROLE_CONN, _ROLE_CURSOR, _ROLE_INSTANCE, _ROLE_CLASS}
                    ):
                        role = next(iter(roles))
                    elif roles <= _SAFE_DATA_ROLES:
                        role = _ROLE_DATA
                    else:
                        role = _ROLE_UNKNOWN
        finally:
            _return_role_computing.discard(key)
        _return_role_cache[key] = role
        return role

    def _method_native_evidence(function: ast.FunctionDef, depth: int = 0) -> bool:
        """方法 body 内的真实 native namespace 改写证据（不做全量 effect 证明）。"""
        if depth > 3:
            return True
        for node in ast.walk(function):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Attribute):
                        if (
                            _is_module(target.value)
                            or _is_dict(target.value)
                            or _is_member(target.value)
                            or _module_like(target.value)
                            or _value_tainted(target.value)
                        ):
                            return True
                    elif isinstance(target, ast.Subscript):
                        base = target.value
                        if (
                            _is_module(base)
                            or _is_dict(base)
                            or _is_member(base)
                            or _module_dict_ref(base)
                            or _module_like(base)
                            or _value_tainted(base)
                        ):
                            return True
            if not isinstance(node, ast.Call):
                continue
            call_func = node.func
            if isinstance(call_func, (ast.Subscript, ast.Call)):
                return True
            if isinstance(call_func, ast.Attribute) and call_func.attr in {
                "__setattr__",
                "__setitem__",
                "__getattribute__",
                "setattr",
            }:
                return True
            if _is_reflection(call_func) or (
                isinstance(call_func, ast.Attribute) and _is_reflection(call_func.value)
            ):
                return True
            if isinstance(call_func, ast.Attribute) and (
                _module_like(call_func.value) or _value_tainted(call_func.value)
            ):
                return True
        return False

    def _parameter_names(function: ast.AST | None) -> set[str]:
        """函数的全部形参名；非函数返回空集。"""
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return set()
        names = {
            argument.arg
            for argument in function.args.posonlyargs
            + function.args.args
            + function.args.kwonlyargs
        }
        if function.args.vararg is not None:
            names.add(function.args.vararg.arg)
        if function.args.kwarg is not None:
            names.add(function.args.kwarg.arg)
        return names

    def _enclosing_function_node(node: ast.AST | None) -> ast.AST | None:
        """按真实父子链找 owner function（不依赖同名方法会互相覆盖的 name map）。"""
        current = role_parents.get(id(node)) if node is not None else None
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return current
            current = role_parents.get(id(current))
        return None

    def _typed_provider_annotation(annotation: ast.expr | None) -> bool:
        """annotation 指明具体 class/provider（Name/Attribute/union）才算 typed。"""
        if annotation is None:
            return False
        if isinstance(annotation, ast.Constant):
            return False
        if isinstance(annotation, ast.Name):
            return annotation.id not in {
                "Any",
                "object",
                "str",
                "int",
                "float",
                "bool",
                "bytes",
                "dict",
                "list",
                "tuple",
                "set",
                "frozenset",
            }
        if isinstance(annotation, ast.Attribute):
            return True
        if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
            return _typed_provider_annotation(
                annotation.left
            ) or _typed_provider_annotation(annotation.right)
        return False

    def _factory_return_role(
        function: ast.FunctionDef | ast.AsyncFunctionDef, depth: int = 0
    ) -> str:
        """local factory 的真实 return role；single-return canonical factory 也给 conn。"""
        if depth > 3:
            return _ROLE_UNKNOWN
        role = _return_role_of(function, depth + 1)
        if role != _ROLE_UNKNOWN:
            return role
        returns = [node.value for node in ast.walk(function) if isinstance(node, ast.Return)]
        if len(returns) != 1 or returns[0] is None:
            return _ROLE_UNKNOWN
        value = returns[0]
        value_role = _expr_role(value, function, depth + 1)
        if value_role != _ROLE_UNKNOWN:
            return value_role
        if not isinstance(value, ast.Call):
            return _ROLE_UNKNOWN
        inner_role = _call_role(value, function, depth + 1)
        if inner_role != _ROLE_UNKNOWN:
            return inner_role
        callee = value.func
        if isinstance(callee, ast.Attribute):
            root: ast.expr = callee.value
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name):
                entry = imports.get(root.id)
                if (
                    entry is not None
                    and callee.attr == "connect"
                    and entry.module.split(".", 1)[0] in {"duckdb", "sqlite3"}
                ):
                    return _ROLE_CONN
        return _ROLE_UNKNOWN

    def _local_connector_role(function: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        """单 return canonical duckdb.connect 的 file-local connector -> 连接 handle。

        只识别结构，不证明 read_only 语义：fresh destination/read_only 仍由
        prove_schema_init_fresh_store 单独证明；这里不给 connect/read_only 授权。
        """
        statements = [
            statement
            for statement in function.body
            if not (
                isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Constant)
            )
        ]
        returns = [node for node in statements if isinstance(node, ast.Return)]
        if len(returns) != 1 or not isinstance(returns[0].value, ast.Call):
            return ""
        for statement in statements:
            if isinstance(statement, ast.Return):
                continue
            if isinstance(statement, ast.Assign) and all(
                isinstance(target, ast.Name) for target in statement.targets
            ):
                continue
            return ""
        connect = returns[0].value
        if _call_name(connect.func, imports) != "duckdb.connect":
            return ""
        parameters = [
            argument.arg
            for argument in function.args.posonlyargs + function.args.args
        ]
        if not parameters:
            return ""
        first = connect.args[0] if connect.args else None
        if isinstance(first, ast.Call) and isinstance(first.func, ast.Name):
            first = first.args[0] if first.args else None
        if not (isinstance(first, ast.Name) and first.id in parameters):
            return ""
        for keyword in connect.keywords:
            if keyword.arg == "read_only":
                if isinstance(keyword.value, ast.Constant) and isinstance(
                    keyword.value.value, bool
                ):
                    continue
                if isinstance(keyword.value, ast.Name) and keyword.value.id in parameters:
                    continue
                return ""
            if keyword.arg == "config":
                if isinstance(keyword.value, (ast.Dict, ast.Name)):
                    continue
                return ""
            return ""
        return _ROLE_DUCKCONN

    def _interface_creation(
        expr: ast.expr, call: ast.AST | None, depth: int = 0
    ) -> bool:
        """caller/typed factory 表达式产出的接口对象（含 with 上下文）。

        只有真实 return role/owner 能证明的 creation 才按接口放行：local class
        constructor、local factory 的 typed return、canonical provider API 或
        duckdb/sqlite connect 工厂。unknown local/foreign factory 不默认 safe。
        """
        if depth > 3:
            return False
        if isinstance(expr, (ast.Name, ast.Attribute)):
            return _argument_interface(expr, call, depth + 1)
        if not isinstance(expr, ast.Call):
            return False
        callee = expr.func
        owner = _enclosing_function_node(call)
        allowed = _RESOURCE_ROLES | {_ROLE_PATH, _ROLE_DATAFRAME}
        if isinstance(callee, ast.Name):
            if callee.id in local_class_defs:
                return True
            if callee.id in local_functions:
                return _factory_return_role(local_functions[callee.id]) in allowed
            if callee.id in imports:
                role = _foreign_call_role(callee) or _provider_call_role(callee)
                return bool(role) and role in allowed
            if callee.id in _PURE_BUILTINS or callee.id in _BUILTIN_CALLABLE_NAMES:
                return _call_role(expr, owner, 1) in _RESOURCE_ROLES | {_ROLE_PATH}
            return False
        if isinstance(callee, ast.Attribute):
            class_name = _local_class_of(callee.value, owner)
            if class_name:
                method = _method_defs(class_name).get(callee.attr)
                if method is None:
                    return False
                return _factory_return_role(method) in allowed
            role = _provider_call_role(expr) or _foreign_call_role(expr)
            if role and role in allowed:
                return True
            if (
                callee.attr == "parse_args"
                and isinstance(callee.value, (ast.Name, ast.Call))
            ):
                receivers = (
                    _assigned_values(owner, callee.value.id)
                    if isinstance(callee.value, ast.Name)
                    else [callee.value]
                )
                for receiver_candidate in receivers:
                    if not (
                        isinstance(receiver_candidate, ast.Call)
                        and isinstance(receiver_candidate.func, ast.Attribute)
                        and receiver_candidate.func.attr == "ArgumentParser"
                    ):
                        continue
                    argparse_root: ast.expr = receiver_candidate.func.value
                    while isinstance(argparse_root, ast.Attribute):
                        argparse_root = argparse_root.value
                    if isinstance(argparse_root, ast.Name):
                        argparse_entry = imports.get(argparse_root.id)
                        if (
                            argparse_entry is not None
                            and argparse_entry.module.split(".", 1)[0] == "argparse"
                        ):
                            # argparse.Namespace 是 canonical CLI 接口对象
                            return True
            root: ast.expr = callee.value
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name):
                entry = imports.get(root.id)
                if (
                    entry is not None
                    and callee.attr == "connect"
                    and entry.module.split(".", 1)[0] in {"duckdb", "sqlite3"}
                ):
                    return True
            return _argument_interface(callee.value, call, depth + 1)
        return False

    def _argument_interface(
        receiver: ast.expr | None, call: ast.AST | None, depth: int = 0
    ) -> bool:
        """caller-provided（形参/with/self 字段或属性）的接口对象。

        这类对象上的方法调用不构成本模块 namespace 写；它与“未知 local factory
        产出的对象”严格分开（后者只对 handle/conn 方法名由 _created_handle 放行）。
        """
        if receiver is None or depth > 3:
            return False
        owner = _enclosing_function_node(call)
        if isinstance(receiver, ast.Name):
            if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                receiver.id in _parameter_names(owner)
            ):
                if not _assigned_values(owner, receiver.id):
                    return True
                annotation = next(
                    (
                        argument.annotation
                        for argument in owner.args.posonlyargs
                        + owner.args.args
                        + owner.args.kwonlyargs
                        if argument.arg == receiver.id
                    ),
                    None,
                )
                if _typed_provider_annotation(annotation):
                    # typed provider 形参（即使函数体内重新赋成同一接口）仍是
                    # caller-owned 接口对象；非 typed annotation 才要求未重绑。
                    return True
            for value in _assigned_values(owner, receiver.id):
                if (
                    isinstance(value, ast.Name)
                    and value.id != receiver.id
                    and _argument_interface(value, call, depth + 1)
                ):
                    return True
                if isinstance(value, ast.Call) and _interface_creation(
                    value, call, depth + 1
                ):
                    # typed factory/constructor 创建出来的 handle/接口对象
                    # （open_readonly_sqlite、_Reader()、argparse Namespace 等）。
                    return True
            for node in ast.walk(owner) if owner is not None else ():
                if not isinstance(node, (ast.With, ast.AsyncWith)):
                    continue
                for item in node.items:
                    if not (
                        isinstance(item.optional_vars, ast.Name)
                        and item.optional_vars.id == receiver.id
                    ):
                        continue
                    if _interface_creation(item.context_expr, call, depth + 1):
                        return True
            return False
        if isinstance(receiver, ast.Attribute):
            if (
                isinstance(receiver.value, ast.Name)
                and receiver.value.id in {"self", "cls"}
            ):
                class_name = _enclosing_class_name(call) if call is not None else ""
                if not class_name:
                    return False
                member = _method_defs(class_name).get(receiver.attr)
                if member is not None:
                    return _native_effect_free(member, 1)
                for value in _class_field_values(class_name).get(receiver.attr) or []:
                    if isinstance(value, ast.Name) and any(
                        value.id in _parameter_names(method)
                        for method in _method_defs(class_name).values()
                    ):
                        return True
                    if _interface_creation(value, call, depth + 1):
                        return True
                return False
            return _argument_interface(receiver.value, call, depth + 1)
        if isinstance(receiver, ast.Call):
            if _conn_result_call(receiver):
                return True
            callee = receiver.func
            if (
                isinstance(callee, ast.Attribute)
                and callee.attr in _CONN_METHODS
                and (
                    _argument_interface(callee.value, call, depth + 1)
                    or _created_handle(callee.value, call)
                )
            ):
                return True
            return _interface_creation(receiver, call, depth + 1)
        return False

    def _created_handle(receiver: ast.expr | None, call: ast.AST | None) -> bool:
        """creation-owned handle：只对 conn/cursor 方法名放行（ephemeral handle）。"""
        if receiver is None:
            return False
        owner = _enclosing_function_node(call)
        if isinstance(receiver, ast.Name) and isinstance(
            owner, (ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            for value in _assigned_values(owner, receiver.id):
                if isinstance(value, ast.Call):
                    return _interface_creation(value, call, 1)
            return False
        if isinstance(receiver, ast.Call):
            return _interface_creation(receiver, call, 1)
        return False

    def _conn_result_call(receiver: ast.expr | None) -> bool:
        """self.<method>() 的 body 真实产生 conn/cursor（reader owner 按 body）。"""
        if not isinstance(receiver, ast.Call):
            return False
        func = receiver.func
        if not isinstance(func, ast.Attribute):
            return False
        class_name = _enclosing_class_name(receiver)
        if not class_name:
            return False
        if not _class_constructor_nominal(class_name):
            return False
        target = _method_defs(class_name).get(func.attr)
        if target is None:
            return False
        for node in ast.walk(target):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in _CONN_METHODS:
                continue
            if _conn_capability_call(node, node.func):
                return True
        returns = [node.value for node in ast.walk(target) if isinstance(node, ast.Return)]
        if len(returns) == 1 and returns[0] is not None:
            return _expr_role(returns[0], target, 1) in {_ROLE_CONN, _ROLE_CURSOR}
        return False
    def _literal_builtin_import_unshadowed(call: ast.Call) -> bool:
        """literal __import__ 必须是真实 builtin，而不是文件内被劫持的同名 binding。

        只沿 call 的真实词法父链检查（module/enclosing function/class body）：
        任何 def/import/assign/conditional/别名/rebind 都让 builtin identity 不可证；
        native namespace（globals()/vars()/builtins）上的 __import__ 显式或动态
        key 写入同样不可证。无关函数里的同名局部函数不在父链上，不会误伤本文件
        其它合法 literal import。
        """
        chain: list[str] = []
        node: ast.AST | None = role_parents.get(id(call))
        while node is not None:
            scope_id = inventory.scope_id_of(node)
            if scope_id is not None:
                chain.append(scope_id)
            node = role_parents.get(id(node))
        if not chain:
            return False
        for index, scope_id in enumerate(chain):
            scope = inventory.scope(scope_id)
            if scope.kind == "class" and index > 0:
                # class body 的命名空间只在类体自身执行时可见；方法/嵌套作用域
                # 的 Name 查找跳过 class scope，不能把类体内的定义当成劫持。
                continue
            if inventory.bindings("__import__", scope_id, value_only=False):
                return False
            # exec/eval 或 star import 可以不可枚举地改写当前词法作用域的
            # global namespace（exec("__import__ = fake") / from x import *），
            # 这种“无法证明的上层 globalns 修改”条件下 builtin identity 不成立。
            if any(
                item.reason in {"dynamic_execution", "star_import"}
                for item in inventory.unproven(scope_id)
            ):
                return False
        for mutation in inventory.mutations(name="__import__"):
            # globals()/vars()/builtins 这类 native namespace 对 __import__ 的显式
            # 或动态 key 写入都可能替换真实 builtin；普通 dict 的 "__import__" key
            # 不是 builtin 劫持，不能因此误伤合法文件。
            if mutation.native and mutation.name in {None, "__import__"}:
                return False
        return True

    def _literal_import_module(expr: ast.expr) -> str:
        """__import__("pkg").attr 链的精确 module 路径；非字面/带 kwargs 返回 ""。"""
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "__import__"
            and len(expr.args) >= 1
            and not expr.keywords
            and isinstance(expr.args[0], ast.Constant)
            and isinstance(expr.args[0].value, str)
        ):
            return expr.args[0].value
        if isinstance(expr, ast.Attribute):
            base = _literal_import_module(expr.value)
            return f"{base}.{expr.attr}" if base else ""
        return ""

    def _local_method_effect(call: ast.Call, func: ast.Attribute) -> bool | None:
        """True=无 native 副作用；False=本地 owner 有副作用；None=非本地 owner。"""
        receiver = func.value
        if _is_reflection(receiver):
            return False
        if _conn_capability_call(call, func):
            return True
        if func.attr in _CONN_METHODS and (
            _argument_interface(receiver, call)
            or _created_handle(receiver, call)
            or _conn_result_call(receiver)
        ):
            # 方法名不是 owner 证明：只有本地 class 字段/实例、caller-provided
            # 接口对象或 creation/argument field 的 handle 才能走 conn 名字。
            return True
        # 未知 receiver 的 .execute 继续落到下面的 value-role/owner 关闭。
        imported_root = receiver
        while isinstance(imported_root, ast.Attribute):
            imported_root = imported_root.value
        if isinstance(imported_root, ast.Name) and imported_root.id in imports:
            imported_owner = enclosing_function_by_node.get(id(call))
            capability_args = any(
                _capability_argument(argument, imported_owner)
                for argument in call.args
                if not isinstance(argument, ast.Starred)
            ) or any(
                _capability_argument(keyword.value, imported_owner)
                for keyword in call.keywords
            )
            imported_entry = imports[imported_root.id]
            call_role = _call_role(call, imported_owner, 1)
            if capability_args and not _proven_argument_api(call):
                return False
            # from-import 成员没有真实 typed 契约时不按 import 名放行；
            # 普通 module 对象上的未知成员仍需无 capability 实参。
            return imported_entry.name is None or call_role != _ROLE_UNKNOWN
        if (
            isinstance(imported_root, ast.Call)
            and isinstance(imported_root.func, ast.Name)
            and imported_root.func.id == "__import__"
        ):
            imported_owner = enclosing_function_by_node.get(id(call))
            capability_args = any(
                _capability_argument(argument, imported_owner)
                for argument in call.args
                if not isinstance(argument, ast.Starred)
            ) or any(
                _capability_argument(keyword.value, imported_owner)
                for keyword in call.keywords
            )
            # literal __import__ 不能单独豁免其所有方法：先解析精确 module 路径，
            # 只有 canonical provider 模块/成员给 typed 角色时才放行，且不接受
            # capability 实参。builtin identity 必须先被证明：文件内同名 def/
            # import/assign/conditional/rebind 或 native namespace 写入都会让
            # __import__("datetime") 实际调用 fake module，typed 角色不成立。
            if not _literal_builtin_import_unshadowed(imported_root):
                return False
            module_path = _literal_import_module(receiver)
            provider = module_path.split(".", 1)[0] if module_path else ""
            member = module_path.rsplit(".", 1)[-1] if "." in module_path else ""
            typed = (
                _PROVIDER_APIS.get(provider, {}).get(member, "")
                if member
                else _PROVIDER_MODULE_ROLES.get(provider, "")
            )
            return bool(typed) and not capability_args
        if _is_native_slot(receiver, names):
            return True
        if isinstance(receiver, ast.Name) and receiver.id in {"self", "cls"}:
            class_name = _enclosing_class_name(call)
            if not class_name:
                return False
            target = _method_defs(class_name).get(func.attr)
            if target is None:
                return False
            # 本地类方法 body 已在同一棵树的整树扫描里逐调用审计；这里不能再用
            # 弱化前的 _native_effect_free 把内部实现（self._cursor(...).fetchall()）
            # 当成 native namespace 写。owner 身份成立即交由整树调用图判。
            return None
        class_name = _local_class_of(receiver, enclosing_function_by_node.get(id(call)))
        if class_name:
            target = _method_defs(class_name).get(func.attr)
            if target is None:
                return False
            if not _class_constructor_nominal(class_name):
                # 构造来源不可证（__new__ 可返回 native dict/globals）：运行时
                # receiver 未必是该 class 实例，不能按本地 method body 放行。
                return False
            return None
        role = _call_role(call, enclosing_function_by_node.get(id(call)), 1)
        if role != _ROLE_UNKNOWN:
            # 同一 value-role 模型已证明语义（纯数据/provider/连接方法）→ 非 namespace 写。
            return None
        if _expr_role(
            receiver, enclosing_function_by_node.get(id(call)), 1
        ) in _TYPED_VALUE_ROLES:
            # typed receiver 上未分类的方法不是“接口对象万能方法”：
            # Path.open("w")、read_text(mode=...)、filemeta.get/read_text/execute
            # 都不能因为 receiver 有真实类型就被当作只读/接口放行。
            return False
        if _is_member(receiver) or _module_dict_ref(receiver):
            return False
        if _module_like(receiver) or _value_tainted(receiver):
            return False
        if func.attr in _DATA_METHODS:
            # 纯数据方法（join/get/replace/hexdigest/extend...）不写 module namespace；
            # receiver 的值/返回角色由 SQL 洞解析单独证明，这里只裁定 patch 风险。
            return None
        enclosing = enclosing_function_by_node.get(id(call))
        if enclosing is not None and enclosing.name in quoted_helper_names:
            # 结构模板helper（_quoted）已被逐字节证明，其纯字符串操作不可能是 native 改写。
            return None
        # DATA/CONN/PATH 等 receiver 角色只能按同一 value-role 模型的真实方法
        # 契约放行（上面的 _call_role 已判）；不能因 receiver 是 DATA 就默认
        # object()/foreign return 上的任意 .patch() 安全。
        if _argument_interface(receiver, call):
            # caller-provided/argument field 的接口对象（typed provider、with 绑定、
            # self 字段/属性）：其上方法调用不构成本模块 namespace 写。
            return None
        # whole-tree unknown Attribute callee：receiver 来源/返回角色均未证，
        # 不能默认“无副作用”；否则 global/plain function 中的 thing.patch() 会漏过。
        return False

    for _function_node in local_functions.values():
        _return_role_of(_function_node)



    for helper_name, flows in native_flow_helpers.items():
        helper = local_functions[helper_name]
        is_method = bool(helper.args.posonlyargs or helper.args.args) and (
            helper.args.posonlyargs + helper.args.args
        )[0].arg in {"self", "cls"}
        first_param = (
            (helper.args.posonlyargs + helper.args.args)[0].arg
            if helper.args.posonlyargs or helper.args.args
            else ""
        )
        # 只有把 param 当 callee（含下标取出的 callable）或 mutation sink 的 flow
        # 才需要 value/source 证明；纯属性方法调用（reader.rows(sql)）不能凭
        # receiver 名字证明，但也不会把 receiver 当 namespace 改写。
        strict_flows: set[str] = set()
        helper_params = {
            argument.arg
            for argument in helper.args.posonlyargs + helper.args.args + helper.args.kwonlyargs
        }
        if helper.args.vararg is not None:
            helper_params.add(helper.args.vararg.arg)
        if helper.args.kwarg is not None:
            helper_params.add(helper.args.kwarg.arg)
        for flow_node in ast.walk(helper):
            if not isinstance(flow_node, ast.Call):
                continue
            flow_func = flow_node.func
            if isinstance(flow_func, ast.Name) and flow_func.id in helper_params:
                strict_flows.add(flow_func.id)
            elif isinstance(flow_func, ast.Subscript):
                flow_root = _param_root(flow_func)
                if flow_root in helper_params:
                    strict_flows.add(flow_root)
            elif (
                isinstance(flow_func, ast.Attribute)
                and flow_func.attr in mutation_methods
            ):
                flow_root = _param_root(flow_func.value)
                if flow_root in helper_params:
                    strict_flows.add(flow_root)
            if (
                isinstance(flow_func, ast.Name)
                and flow_func.id in {"getattr", "setattr", "vars", "delattr"}
                and flow_node.args
            ):
                flow_root = _param_root(flow_node.args[0])
                if flow_root in helper_params:
                    strict_flows.add(flow_root)
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Name):
                if call.func.id == helper_name:
                    call_first = False
                elif call.func.id in function_aliases:
                    mapped = function_aliases[call.func.id]
                    if mapped == "":
                        return True
                    if mapped != helper_name:
                        continue
                    call_first = False
                elif call.func.id in bound_method_aliases:
                    class_name, method_name = bound_method_aliases[call.func.id]
                    owner = method_owner.get(helper_name)
                    if method_name == "":
                        return True
                    if method_name != helper_name:
                        continue
                    if owner is not None and class_name != owner:
                        continue
                    call_first = True
                else:
                    continue
            elif isinstance(call.func, ast.Call):
                inner = call.func
                if isinstance(inner.func, ast.Name) and inner.func.id in factory_returns:
                    if factory_returns[inner.func.id] != helper_name:
                        continue
                    call_first = False
                else:
                    # 无法证明 return type/factory owner 的 call-of-call wrapper。
                    return True
            elif (
                isinstance(call.func, ast.Attribute)
                and call.func.attr == helper_name
                and is_method
            ):
                call_first = True
            else:
                continue
            expanded: ast.Call | None = None
            if any(keyword.arg is None for keyword in call.keywords):
                keywords: list[ast.keyword] = []
                for keyword in call.keywords:
                    if keyword.arg is not None:
                        keywords.append(keyword)
                        continue
                    value = keyword.value
                    entries: list[tuple[ast.expr | None, ast.expr]] | None = None
                    if isinstance(value, ast.Dict):
                        entries = list(zip(value.keys, value.values, strict=False))
                    elif isinstance(value, ast.Name):
                        candidates = [
                            statement.value
                            for statement in ast.walk(tree)
                            if isinstance(statement, ast.Assign)
                            and len(statement.targets) == 1
                            and isinstance(statement.targets[0], ast.Name)
                            and statement.targets[0].id == value.id
                        ]
                        if len(candidates) == 1 and isinstance(candidates[0], ast.Dict):
                            entries = list(
                                zip(candidates[0].keys, candidates[0].values, strict=False)
                            )
                    if entries is None or any(
                        not (isinstance(key, ast.Constant) and isinstance(key.value, str))
                        for key, _ in entries
                    ):
                        return True
                    for key, entry_value in entries:
                        keywords.append(ast.keyword(arg=key.value, value=entry_value))
                expanded = ast.Call(func=call.func, args=list(call.args), keywords=keywords)
            mapping = _call_argument_bindings(helper, expanded or call, skip_first=call_first)
            if mapping is None:
                return True
            for parameter in flows:
                actual = mapping.get(parameter)
                if actual is None:
                    if call_first and parameter == first_param:
                        continue
                    return True
                if _is_module(actual) or _is_dict(actual) or _is_member(actual):
                    return True
                if isinstance(actual, ast.Constant) and actual.value is None:
                    if not (
                        _has_none_guard(helper, parameter)
                        or _function_rejects_none(helper, parameter)
                    ):
                        return True
                    continue
                if parameter in strict_flows and _expr_role(
                    actual, enclosing_function_by_node.get(id(call)), 1
                ) not in _SAFE_DATA_ROLES:
                    return True
                if (
                    helper.args.kwarg is not None
                    and parameter == helper.args.kwarg.arg
                    and isinstance(actual, ast.Dict)
                ):
                    origins_map = native_flow_origins.get(helper_name, {})
                    for get_call in ast.walk(helper):
                        if not (
                            isinstance(get_call, ast.Call)
                            and isinstance(get_call.func, ast.Attribute)
                            and get_call.func.attr == "get"
                            and get_call.args
                        ):
                            continue
                        receiver_origins: set[str] = set()
                        for node in ast.walk(get_call.func.value):
                            if isinstance(node, ast.Name) and node.id in origins_map:
                                receiver_origins |= origins_map[node.id]
                            if ast.unparse(node) in origins_map:
                                receiver_origins |= origins_map[ast.unparse(node)]
                        if parameter not in receiver_origins:
                            continue
                        keys = _bound_literal_sources(get_call.args[0], {}, tree)
                        if keys is None:
                            return True
                        default_expr = get_call.args[1] if len(get_call.args) > 1 else None
                        for key in keys:
                            matched = False
                            for dict_key, dict_value in zip(
                                actual.keys, actual.values, strict=False
                            ):
                                if (
                                    isinstance(dict_key, ast.Constant)
                                    and isinstance(dict_key.value, str)
                                    and dict_key.value == key
                                ):
                                    matched = True
                                    if (
                                        _is_module(dict_value)
                                        or _is_dict(dict_value)
                                        or _is_member(dict_value)
                                    ):
                                        return True
                            if not matched:
                                if default_expr is None:
                                    return True
                                if (
                                    _is_module(default_expr)
                                    or _is_dict(default_expr)
                                    or _is_member(default_expr)
                                ):
                                    return True

    for item in ast.walk(tree):
        if not isinstance(item, ast.Call):
            continue
        func = item.func
        has_star = any(isinstance(argument, ast.Starred) for argument in item.args)
        if isinstance(func, ast.Call):
            # call-of-call：return 对象的 factory owner 不可证，不能当 free value。
            return True
        if isinstance(func, ast.Subscript):
            # 下标取出的 callable 只认已证 member 容器（上面已拦截），其余 fail closed。
            return True
        if isinstance(func, ast.Name) and function_aliases.get(func.id) == "":
            return True
        if (
            isinstance(func, ast.Name)
            and func.id not in local_functions
            and func.id not in local_class_defs
            and func.id not in imports
            and func.id not in function_aliases
            and func.id not in _BUILTIN_CALLABLE_NAMES
            and func.id not in setattr_aliases
            and func.id not in bound_callables
            and func.id not in plain_bound_aliases
            and func.id not in builtins_refs
            and func.id not in native_member_values
        ):
            # 裸 Name callee 来源未知：可能是 native callable 的 alias，fail closed。
            return True
        if isinstance(func, ast.Call) and any(
            _value_tainted(argument) or _is_dict(argument) or _is_member(argument)
            for argument in item.args
        ):
            # call-of-call 无法归因的安全来源，但实参已是 native source。
            return True
        if _is_member(func):
            return True
        if isinstance(func, ast.Attribute):
            # 已证的有界文件 artifact 调用点（_Reader.export / COPY）由
            # _file_export_facts 单独证明；它不是任意 local method effect。
            if id(item) in chain_exempt:
                continue
            local_effect = _local_method_effect(item, func)
            if local_effect is False:
                return True
        if isinstance(func, ast.Attribute) and func.attr == "setattr":
            if isinstance(func.value, ast.Name) and func.value.id in builtins_refs:
                if has_star or len(item.args) < 3:
                    return True
                if plain_data_base(item.args[0]):
                    continue
                return True
            # 地址/identity 未解析的 .setattr 不能当成非 native 放行。
            return True
        if (
            isinstance(func, ast.Call)
            and isinstance(func.func, ast.Name)
            and func.func.id == "getattr"
        ):
            # 动态 getattr 出来的 setter/任意 native function 一律不可证。
            return True
        if isinstance(func, ast.Subscript):
            base = func.value
            if _value_tainted(base) or _module_dict_ref(base):
                # native module/member 字典索引出来的 callable 不能当 free value。
                return True
        if isinstance(func, ast.Name) and func.id in native_member_values:
            return True
        if isinstance(func, ast.Subscript) and _value_tainted(func.value):
            return True
        if (
            isinstance(func, ast.Attribute)
            and func.attr in {"__setattr__", "__setitem__", "update", "setdefault"}
            and _value_tainted(func.value)
        ):
            return True
        if isinstance(func, ast.Name) and func.id in setattr_aliases:
            if has_star or len(item.args) < 3:
                return True
            if plain_data_base(item.args[0]):
                continue
            return True
        if isinstance(func, ast.Name) and func.id in bound_callables:
            kind, _bound = bound_callables[func.id]
            if has_star:
                return True
            if kind in {"setattr", "setitem"}:
                if len(item.args) < 2:
                    return True
                return True
            if not item.args:
                return True
            keys = _literal_keys(item.args[0])
            for keyword in item.keywords:
                if keyword.arg is None:
                    extra = _literal_keys(keyword.value)
                    keys = None if extra is None or keys is None else keys + extra
                elif keys is not None:
                    keys = keys + [keyword.arg]
            if _unsafe_keys(keys):
                return True
            continue
        if isinstance(func, ast.Attribute) and func.attr in {"__setattr__", "__setitem__"}:
            if has_star or len(item.args) < 2:
                return True
            if plain_data_base(func.value):
                continue
            return True
        if (
            isinstance(func, ast.Attribute)
            and func.attr in {"update", "setdefault"}
            and _value_tainted(func.value)
        ):
            if not item.args or has_star:
                return True
            keys = _literal_keys(item.args[0])
            for keyword in item.keywords:
                if keyword.arg is None:
                    extra = _literal_keys(keyword.value)
                    keys = None if extra is None or keys is None else keys + extra
                elif keys is not None:
                    keys = keys + [keyword.arg]
            if _unsafe_keys(keys):
                return True
            continue
        # 外部/未声明 typed 契约的 callee 收到 capability 实参（module/class/reader）时，
        # 可能把 native 身份转发给未知代码做改写：不默认“无副作用”。
        # capability 必须是递归的：Starred、**kwargs dict、容器内容、Name binding/
        # alias/field、comprehension/generator 都要穿透；无法枚举的内容按 unresolved。
        function_owner = enclosing_function_by_node.get(id(item))

        def _capability_actual(
            argument: ast.expr, owner: ast.AST | None, depth: int = 0
        ) -> bool:
            if depth > 4:
                return True
            if isinstance(argument, ast.Starred):
                return _capability_actual(argument.value, owner, depth + 1)
            if isinstance(argument, (ast.List, ast.Tuple, ast.Set)):
                return any(
                    _capability_actual(element, owner, depth + 1)
                    for element in argument.elts
                )
            if isinstance(argument, ast.Dict):
                if any(
                    key is not None and _capability_actual(key, owner, depth + 1)
                    for key in argument.keys
                ):
                    return True
                return any(
                    _capability_actual(value, owner, depth + 1)
                    for value in argument.values
                )
            if isinstance(
                argument, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
            ):
                # generator/comprehension 内容不可逐项枚举 → unresolved capability
                return True
            return _capability_argument(argument, owner, depth + 1)

        capability_actual = any(
            _capability_actual(argument, function_owner) for argument in item.args
        ) or any(
            _capability_actual(keyword.value, function_owner) for keyword in item.keywords
        )
        if (
            capability_actual
            and _call_role(item, function_owner, 1) == _ROLE_UNKNOWN
            and not _proven_argument_api(item)
            and id(item) not in chain_exempt
        ):
            return True
        if isinstance(func, ast.Attribute):
            method_class = _local_class_of(
                func.value, enclosing_function_by_node.get(id(item))
            )
            method_target = _method_defs(method_class).get(func.attr) if method_class else None
            if (
                method_target is not None
                and id(item) not in chain_exempt
                and not _helper_actuals_ok(
                    method_target,
                    item,
                    enclosing_function_by_node.get(id(item)),
                    skip_first=True,
                )
            ):
                return True
            if _call_role(item, enclosing_function_by_node.get(id(item)), 1) != _ROLE_UNKNOWN:
                continue
        elif isinstance(func, ast.Name):
            helper_target = local_functions.get(func.id)
            if helper_target is not None and not _helper_actuals_ok(
                helper_target,
                item,
                enclosing_function_by_node.get(id(item)),
                skip_first=False,
            ):
                return True
            if (
                func.id in local_functions
                or func.id in local_class_defs
                or func.id in _PURE_BUILTINS
                or func.id in _BUILTIN_CALLABLE_NAMES
                or func.id in setattr_aliases
                or func.id in bound_callables
            ):
                continue
            if _call_name(func, imports) == "app.core.storage.sqlite_store.SQLiteStore":
                # 只允许真实 SQLiteStore(paths=<已证 PathSet>)；FakePaths.validate()/
                # str/dict/object 等其它实参形状按 unknown capability fail closed。
                if not _sqlite_store_path_ctor(item):
                    return True
                continue
            if func.id in imports and (
                _foreign_call_role(func) or _provider_call_role(func)
            ):
                # 显式 typed 的外部 API 已有参数/返回契约；未声明的外来 callee
                # 落到上面的 capability 实参检查，不能按 import 名整体放行。
                continue
        else:
            continue
    return False


def _native_patched_scope(
    scope: _Scope,
    module_names: set[str],
    members: frozenset[str] = _NATIVE_MEMBERS,
) -> bool:
    return _native_patched_tree(
        scope.tree,
        scope.inventory,
        scope.imports,
        module_names,
        members,
        cache=scope.native_cache,
    )


def _attribute_patched(scope: _Scope, base: str, attrs: set[str]) -> bool:
    return _native_patched_scope(scope, {base}, frozenset(attrs) | _NATIVE_MEMBERS)


def _native_child_patched(scope: _Scope, base: str, children: set[str]) -> bool:
    return _attribute_patched(scope, base, children)


def _sys_modules_mutated(scope: _Scope) -> bool:
    for mutation in scope.inventory.mutations():
        if "sys.modules" in mutation.namespace:
            return True
        if mutation.base == "sys" and mutation.name in {None, "modules"}:
            return True
    return False


# --------------------------------------------------------------------------- #
# task-157 F7：导入解析注册表不变式。
#
# 分析器审计的是 project_root 里字面模块源码；caller 在 import 之前改动
# sys.path / sys.meta_path / sys.path_hooks / sys.path_importer_cache /
# sys.modules 或 package.__path__，运行期 import 就可能解析到另一份未被审计的
# 模块（live canary：shadow app/core/storage/schema.py 真实执行 evil DDL）。
# registry 是运行期 import capability，不是普通 list/dict 数据：assignment/
# delete/subscript/slice/append/insert/extend/remove/sort/reverse/pop/clear/
# update/setdefault、sequence |= / += / __iadd__、getattr/vars/__dict__ 载体、
# tuple/dict/field 承载、bound mutator、unbound list.insert(sys.path,...) 以及
# file-local helper 实参全部纳入；只有“文件自身 root 的 bootstrap”和显式
# outer copy（copy 自身被改写）保持可证。
# --------------------------------------------------------------------------- #
_IMPORT_REGISTRY_MEMBERS = frozenset(
    {"path", "meta_path", "path_hooks", "path_importer_cache", "modules"}
)
_IMPORT_FINDER_MEMBERS = frozenset({"meta_path", "path_hooks", "path_importer_cache"})
_IMPORT_REGISTRY_READ_METHODS = frozenset(
    {
        "count",
        "index",
        "copy",
        "get",
        "keys",
        "values",
        "items",
        "__len__",
        "__getitem__",
        "__iter__",
        "__contains__",
        "__eq__",
        "__ne__",
        "__repr__",
        "__str__",
        "__bool__",
        "__hash__",
    }
)
_IMPORT_REGISTRY_COPY_CALLS = frozenset(
    {"list", "tuple", "set", "frozenset", "dict", "sorted", "reversed"}
)
_IMPORT_REGISTRY_VIOLATION = "import-resolution registry is mutated"


def _expected_root_parent_index(module: str) -> int | None:
    r"""由真实 caller/module 标识推出 `parents[N]` 里 N 才是 project_root 的那个 N。

    readonly 证明的 caller 是 project_root 相对路径（`scripts/x.py`）或点分模块
    （`app.core.storage.schema`）；文件相对 project_root 的目录层数就是唯一
    正确的 parent index。Posix 绝对路径、Windows drive 绝对/ drive-relative
    （`C:/...`、`C:\...`、`C:relative`）、UNC（`\\server\share\...`）、
    `..`、未知/空模块一律 None，保持 bootstrap Unsupported，不从常量名猜
    （也不臆造绝对路径与 project_root 的对应关系；bounded 契约只覆盖相对模块）。
    """
    normalized = module.strip().replace("\\", "/")
    if not normalized or normalized.startswith("/"):
        return None
    # Windows drive（绝对或 drive-relative）与 UNC 形态在 real project_root 相对
    # 层级里没有定义；保守按 unknown 拒绝，不把 "C:" 当普通目录名数层数。
    if ":" in normalized.split("/", 1)[0]:
        return None
    if normalized.endswith(".py"):
        stem = normalized[: -len(".py")]
        if not stem or stem.startswith("/"):
            return None
        if any(part in {"", ".", ".."} for part in stem.split("/")):
            return None
        return stem.count("/")
    parts = normalized.split(".") if normalized else []
    if not parts or any(not part.isidentifier() for part in parts):
        return None
    return len(parts) - 1


def _canonical_bootstrap_symbols(tree: ast.Module, imports: dict[str, _Import]) -> bool:
    """bootstrap 例外只信未被 shadow/replace 的 canonical `Path`、`str` 与 `__file__`。

    `Path` 必须且只能由一次 `from pathlib import Path` 绑定；`str` 必须是未
    rebind/未 import 的内建；`__file__` 是模块调用文件锚，任何赋值/删除/映射写都
    使该例外失效（其余 guard 仍独立拒绝这类写）。bounded：只认这一种构造来源，
    不从别名/显式 Path(...) 调用字面量扩宽。
    """
    if "Path" not in imports or imports["Path"].module != "pathlib" or imports["Path"].name != "Path":
        return False
    path_bindings = [
        alias
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "pathlib" and node.level == 0
        for alias in node.names
        if (alias.asname or alias.name) == "Path"
    ]
    if len(path_bindings) != 1:
        return False
    binding = path_bindings[0]
    if binding.name != "Path" or binding.asname is not None:
        return False
    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            for alias in item.names:
                if (alias.asname or alias.name.split(".")[0]) in {"Path", "str", "builtins"}:
                    return False
        elif isinstance(item, ast.ImportFrom):
            for alias in item.names:
                if alias.asname is None and alias.name in {"str", "builtins"}:
                    return False
        elif isinstance(item, ast.Name) and isinstance(item.ctx, (ast.Store, ast.Del)):
            if item.id in {"Path", "str", "__file__"}:
                return False
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if item.name in {"Path", "str", "__file__"}:
                return False
        elif isinstance(item, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
            targets = (
                list(item.targets)
                if isinstance(item, ast.Assign)
                else ([item.target] if hasattr(item, "target") else list(item.targets))
            )
            if any(
                isinstance(target, ast.Attribute) and target.attr == "__file__"
                for target in targets
            ):
                return False
        elif (
            isinstance(item, ast.Subscript)
            and isinstance(item.slice, ast.Constant)
            and item.slice.value == "__file__"
        ) or (
            isinstance(item, ast.Call)
            and isinstance(item.func, ast.Name)
            and item.func.id in {"setattr", "delattr"}
            and len(item.args) >= 2
            and isinstance(item.args[1], ast.Constant)
            and item.args[1].value == "__file__"
        ):
            return False
    return True


def _unique_module_root_binding(tree: ast.Module, name: str) -> ast.expr | None:
    """bootstrap 的 root 辅助变量必须全树唯一绑定到 module body 的单次普通赋值。"""
    if not name.isidentifier():
        return None
    stores = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Name)
        and node.id == name
        and isinstance(node.ctx, (ast.Store, ast.Del))
    ]
    assignments = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == name
    ]
    if len(stores) != 1 or len(assignments) != 1 or assignments[0].targets[0] is not stores[0]:
        return None
    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            if any((alias.asname or alias.name.split(".")[0]) == name for alias in item.names):
                return None
        elif isinstance(item, ast.ImportFrom):
            if any((alias.asname or alias.name) == name for alias in item.names):
                return None
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if item.name == name:
                return None
        elif (
            isinstance(item, ast.Subscript)
            and isinstance(item.slice, ast.Constant)
            and item.slice.value == name
        ) or (
            isinstance(item, ast.Call)
            and isinstance(item.func, ast.Name)
            and item.func.id in {"setattr", "delattr"}
            and len(item.args) >= 2
            and isinstance(item.args[1], ast.Constant)
            and item.args[1].value == name
        ):
            return None
    return assignments[0].value


def _is_file_root_path_expr(expr: ast.expr | None, expected_parents: int) -> bool:
    """仅认 `Path(__file__).resolve().parents[N]` 且 N 等于真实 project_root 层数。"""
    if not isinstance(expr, ast.Subscript):
        return False
    if not isinstance(expr.slice, ast.Constant):
        return False
    if type(expr.slice.value) is not int or expr.slice.value != expected_parents:
        return False
    parent = expr.value
    if not (isinstance(parent, ast.Attribute) and parent.attr == "parents"):
        return False
    resolved = parent.value
    if not isinstance(resolved, ast.Call) or resolved.args or resolved.keywords:
        return False
    if not (isinstance(resolved.func, ast.Attribute) and resolved.func.attr == "resolve"):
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


class _ImportRegistryFacts:
    """有界不动点：sys alias / registry alias / __dict__ / copy / bound mutator。"""

    def __init__(self, tree: ast.Module) -> None:
        self.tree = tree
        self.imports = _imports(tree)
        self.sys_aliases = {
            local
            for local, entry in self.imports.items()
            if entry.module == "sys" and entry.name is None
        }
        self.importlib_aliases = {
            local
            for local, entry in self.imports.items()
            if entry.module == "importlib" and entry.name is None
        }
        self.reload_locals = {
            local
            for local, entry in self.imports.items()
            if entry.module == "importlib" and entry.name == "reload"
        }
        self.operator_aliases = {
            local
            for local, entry in self.imports.items()
            if entry.module == "operator" and entry.name is None
        }
        self.operator_rw_locals = {
            local
            for local, entry in self.imports.items()
            if entry.module == "operator"
            and entry.name in {"setitem", "delitem", "iadd", "ior", "imul"}
        }
        self.paths: dict[str, str] = {}
        self.copy_paths: set[str] = set()
        self.finder_forks: set[str] = set()
        self.bound_mutators: set[str] = set()
        self.registry_helpers: dict[str, str] = {}
        self.container_exprs: dict[str, ast.expr] = {}
        self._function_ids = {
            id(node)
            for function in ast.walk(tree)
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
            for node in ast.walk(function)
        }
        self._evolve()

    # -- value resolution ---------------------------------------------------
    def resolve(self, expr: ast.expr | None, depth: int = 0) -> str | None:
        """表达式若可能指向 import registry，返回 registry 种类；不可证返回 None。"""
        if expr is None or depth > 6:
            return None
        if isinstance(expr, ast.Name):
            if expr.id in self.paths:
                return self.paths[expr.id]
            if expr.id in self.finder_forks:
                return "finder_fork"
            if expr.id in self.copy_paths:
                return "copy"
            return None
        if isinstance(expr, ast.Attribute):
            if expr.attr == "__path__":
                return "package_path"
            path = _identity_path(expr)
            if path is not None and path in self.paths:
                return self.paths[path]
            base = self.resolve(expr.value, depth + 1)
            if base == "sys" and expr.attr in _IMPORT_REGISTRY_MEMBERS:
                return expr.attr
            if base == "sys" and expr.attr == "__dict__":
                return "sys_dict"
            if base in {"finder_element", "module_element"}:
                return "finder_element"
            if base == "sys_dict" and expr.attr in _IMPORT_REGISTRY_MEMBERS:
                return expr.attr
            if base in _IMPORT_FINDER_MEMBERS and expr.attr not in _IMPORT_REGISTRY_READ_METHODS:
                return f"bound:{base}"
            if base in {*_IMPORT_REGISTRY_MEMBERS, "sys_dict", "package_path"}:
                if expr.attr in _IMPORT_REGISTRY_READ_METHODS:
                    return f"bound_read:{base}"
                return f"bound:{base}"
            return None
        if isinstance(expr, ast.Subscript):
            path = _identity_path(expr)
            if path is not None and path in self.paths:
                return self.paths[path]
            base = self.resolve(expr.value, depth + 1)
            if base == "sys_dict":
                if isinstance(expr.slice, ast.Constant) and isinstance(expr.slice.value, str):
                    key = expr.slice.value
                    return key if key in _IMPORT_REGISTRY_MEMBERS else None
                return "registry_unknown_key"
            if base in _IMPORT_FINDER_MEMBERS:
                return "finder_element"
            if base in {"modules", "path_importer_cache"}:
                return "module_element"
            if base == "finder_fork":
                return "finder_element"
            if isinstance(expr.slice, ast.Constant) and isinstance(expr.slice.value, int):
                index = expr.slice.value
                if isinstance(expr.value, (ast.List, ast.Tuple)) and 0 <= index < len(
                    expr.value.elts
                ):
                    return self.resolve(expr.value.elts[index], depth + 1)
            if isinstance(expr.slice, ast.Constant) and isinstance(
                expr.slice.value, str
            ) and isinstance(expr.value, ast.Dict):
                for key, value in zip(expr.value.keys, expr.value.values, strict=False):
                    if (
                        isinstance(key, ast.Constant)
                        and key.value == expr.slice.value
                        and value is not None
                    ):
                        return self.resolve(value, depth + 1)
            if isinstance(expr.slice, ast.Slice):
                # ns[:] 是显式 outer shallow copy：顶层 mutation 不改原 registry
                # （共享元素仍由 registry provenance 处理）。
                if base in {
                    *_IMPORT_REGISTRY_MEMBERS,
                    "sys_dict",
                    "package_path",
                }:
                    return f"copy:{base}"
                return None
            base_path = _identity_path(expr.value)
            container = (
                self.container_exprs.get(base_path) if base_path is not None else None
            )
            if container is not None:
                if (
                    isinstance(container, (ast.List, ast.Tuple))
                    and isinstance(expr.slice, ast.Constant)
                    and isinstance(expr.slice.value, int)
                ):
                    index = expr.slice.value
                    if 0 <= index < len(container.elts):
                        return self.resolve(container.elts[index], depth + 1)
                elif (
                    isinstance(container, ast.Dict)
                    and isinstance(expr.slice, ast.Constant)
                    and isinstance(expr.slice.value, str)
                ):
                    for key, value in zip(container.keys, container.values, strict=False):
                        if (
                            isinstance(key, ast.Constant)
                            and key.value == expr.slice.value
                            and value is not None
                        ):
                            return self.resolve(value, depth + 1)
            return None
        if isinstance(expr, ast.Call):
            func = expr.func
            if isinstance(func, ast.Name):
                if func.id in _IMPORT_REGISTRY_COPY_CALLS and len(expr.args) == 1 and not expr.keywords:
                    inner = self.resolve(expr.args[0], depth + 1)
                    if inner in {*_IMPORT_REGISTRY_MEMBERS, "sys_dict", "package_path"}:
                        return f"copy:{inner}"
                    return None
                if func.id == "vars" and len(expr.args) == 1:
                    return "sys_dict" if self.resolve(expr.args[0], depth + 1) == "sys" else None
                if (
                    func.id == "getattr"
                    and len(expr.args) >= 2
                    and isinstance(expr.args[1], ast.Constant)
                    and isinstance(expr.args[1].value, str)
                ):
                    slot = expr.args[1].value
                    base = self.resolve(expr.args[0], depth + 1)
                    if slot == "__path__":
                        return "package_path"
                    if base == "sys" and slot in _IMPORT_REGISTRY_MEMBERS:
                        return slot
                    if base == "sys" and slot == "__dict__":
                        return "sys_dict"
                    if base == "sys_dict" and slot in _IMPORT_REGISTRY_MEMBERS:
                        return slot
                    if base in {"finder_element", "module_element"}:
                        return "finder_element"
                    return None
                if func.id in self.registry_helpers:
                    return self.registry_helpers[func.id]
                return None
            if isinstance(func, ast.Attribute):
                base = self.resolve(func.value, depth + 1)
                if func.attr == "copy" and not expr.args:
                    if base in {*_IMPORT_REGISTRY_MEMBERS, "sys_dict", "package_path"}:
                        return f"copy:{base}"
                    return None
                if func.attr == "get" and base == "sys_dict" and expr.args:
                    if isinstance(expr.args[0], ast.Constant) and isinstance(
                        expr.args[0].value, str
                    ):
                        key = expr.args[0].value
                        return key if key in _IMPORT_REGISTRY_MEMBERS else None
                    return "registry_unknown_key"
                if base == "sys" and func.attr in _IMPORT_REGISTRY_MEMBERS:
                    return func.attr
                return None
            return None
        if isinstance(expr, ast.IfExp):
            return self._merge(self.resolve(expr.body, depth + 1), self.resolve(expr.orelse, depth + 1))
        if isinstance(expr, ast.BoolOp):
            result: str | None = None
            for value in expr.values:
                result = self._merge(result, self.resolve(value, depth + 1))
            return result
        if isinstance(expr, ast.Starred):
            return self.resolve(expr.value, depth + 1)
        return None

    @staticmethod
    def _merge(first: str | None, second: str | None) -> str | None:
        if first is None:
            return second
        if second is None:
            return first
        if first == second:
            return first
        return "registry"

    # -- facts evolution ----------------------------------------------------
    def _evolve(self) -> None:
        for alias in self.sys_aliases:
            self.paths.setdefault(alias, "sys")
        for local, entry in self.imports.items():
            if entry.module == "sys" and entry.name in _IMPORT_REGISTRY_MEMBERS:
                self.paths.setdefault(local, entry.name)
            elif entry.module not in {"sys", "importlib"} and entry.name is None:
                self.paths.setdefault(local, "module")
        budget = 24
        while budget:
            budget -= 1
            changed = False
            for node in ast.walk(self.tree):
                for target, source in _provenance_pairs(node):
                    if isinstance(target, ast.Name) and isinstance(source, ast.Name) and (
                        source.id in self.sys_aliases and target.id not in self.sys_aliases
                    ):
                        self.sys_aliases.add(target.id)
                        self.paths.setdefault(target.id, "sys")
                        changed = True
                    path = _identity_path(target)
                    if path is None:
                        continue
                    if isinstance(source, (ast.List, ast.Tuple, ast.Dict)):
                        self.container_exprs.setdefault(path, source)
                    kind = self.resolve(source)
                    if kind is None:
                        continue
                    if kind in {*_IMPORT_REGISTRY_MEMBERS, "sys_dict", "package_path"}:
                        if self.paths.get(path) != kind:
                            self.paths[path] = kind
                            changed = True
                        self.copy_paths.discard(path)
                    elif kind == "finder_element":
                        if self.paths.get(path) != kind:
                            self.paths[path] = kind
                            changed = True
                    elif isinstance(kind, str) and kind.startswith("copy:"):
                        inner = kind.split(":", 1)[1]
                        if inner in _IMPORT_FINDER_MEMBERS and path not in self.finder_forks:
                            self.finder_forks.add(path)
                            changed = True
                        if path not in self.copy_paths:
                            self.copy_paths.add(path)
                            changed = True
                        self.paths.pop(path, None)
                    elif isinstance(kind, str) and kind.startswith("bound:") and not kind.startswith(
                        "bound_read:"
                    ):
                        if path not in self.bound_mutators:
                            self.bound_mutators.add(path)
                            changed = True
            for function in ast.walk(self.tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if function.name in self.registry_helpers:
                    continue
                for item in ast.walk(function):
                    if isinstance(item, ast.Return) and item.value is not None:
                        kind = self.resolve(item.value)
                        if kind in {*_IMPORT_REGISTRY_MEMBERS, "sys_dict", "package_path", "finder_element"}:
                            self.registry_helpers[function.name] = kind
                            changed = True
                            break
            if not changed:
                break
    # -- mutation judgement -------------------------------------------------
    def target_violation(self, target: ast.expr) -> str | None:
        if isinstance(target, (ast.Tuple, ast.List)):
            for item in target.elts:
                found = self.target_violation(
                    item.value if isinstance(item, ast.Starred) else item
                )
                if found is not None:
                    return found
            return None
        if isinstance(target, ast.Starred):
            return self.target_violation(target.value)
        if isinstance(target, ast.Attribute):
            if target.attr == "__path__":
                return "package __path__ is written"
            base = self.resolve(target.value)
            if base == "sys" and target.attr in _IMPORT_REGISTRY_MEMBERS:
                return f"sys.{target.attr} is written"
            if base == "sys_dict" and target.attr in _IMPORT_REGISTRY_MEMBERS:
                return f"sys.__dict__.{target.attr} is written"
            if base in {"finder_element", "module_element"}:
                return "shared finder/module object member is written"
            return None
        if isinstance(target, ast.Subscript):
            base = self.resolve(target.value)
            if base in _IMPORT_REGISTRY_MEMBERS:
                return f"import registry {base} entry/slice is written"
            if base == "sys_dict":
                if isinstance(target.slice, ast.Constant) and isinstance(
                    target.slice.value, str
                ):
                    key = target.slice.value
                    if key in _IMPORT_REGISTRY_MEMBERS:
                        return f"sys.__dict__[{key!r}] is written"
                    return None
                return "sys.__dict__ entry is written with unproven key"
            if base == "finder_element":
                return "shared finder object entry is written"
            return None
        return None

    def augassign_violation(self, target: ast.expr) -> str | None:
        if isinstance(target, ast.Name):
            kind = self.resolve(target)
            if kind in {*_IMPORT_REGISTRY_MEMBERS, "sys_dict", "finder_element", "package_path"}:
                return f"in-place operator rewrites import registry {kind}"
            return None
        return self.target_violation(target)

    def call_violation(self, call: ast.Call) -> str | None:
        func = call.func
        if isinstance(func, ast.Attribute):
            kind = self.resolve(func.value)
            method = func.attr
            if kind in {"sys_dict", "finder_element", "module_element", "package_path"}:
                if kind == "sys_dict" and method in _IMPORT_REGISTRY_READ_METHODS:
                    return None
                if kind == "package_path" and method in {
                    "count",
                    "index",
                    "copy",
                    "__len__",
                    "__getitem__",
                    "__iter__",
                    "__contains__",
                }:
                    return None
                return f"{kind} is mutated via .{method}()"
            if kind in _IMPORT_REGISTRY_MEMBERS:
                if method in _IMPORT_REGISTRY_READ_METHODS:
                    return None
                return f"import registry {kind} is mutated via .{method}()"
            if kind == "finder_fork" and method not in _IMPORT_REGISTRY_READ_METHODS:
                return f"shallow finder copy is mutated via .{method}()"
            if (
                isinstance(func.value, ast.Name)
                and func.value.id in {"list", "dict", "set", "frozenset"}
                and func.value.id not in self.imports
                and method not in _IMPORT_REGISTRY_READ_METHODS
                and call.args
            ):
                inner = self.resolve(call.args[0])
                if inner in {
                    *_IMPORT_REGISTRY_MEMBERS,
                    "sys_dict",
                    "finder_element",
                    "module_element",
                    "package_path",
                }:
                    return f"unbound {func.value.id}.{method}() rewrites import registry"
            if (
                isinstance(func.value, ast.Name)
                and func.value.id in self.operator_aliases
                and method in {"setitem", "delitem", "iadd", "ior", "imul"}
                and call.args
            ) or (
                isinstance(func.value, ast.Name)
                and func.value.id in self.operator_rw_locals
                and call.args
            ):
                inner = self.resolve(call.args[0])
                if inner in {*_IMPORT_REGISTRY_MEMBERS, "sys_dict", "finder_element", "package_path"}:
                    return "operator module rewrites import registry"
            if (
                method == "reload"
                and isinstance(func.value, ast.Name)
                and func.value.id in self.importlib_aliases
            ):
                return "module identity is reloaded"
            return None
        if isinstance(func, ast.Name):
            if func.id in self.bound_mutators:
                return "stored import-registry mutator is called"
            if func.id in self.reload_locals:
                return "module identity is reloaded"
            if func.id in {"setattr", "delattr"} and call.args:
                base = self.resolve(call.args[0])
                if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant) and isinstance(
                    call.args[1].value, str
                ):
                    slot = call.args[1].value
                    if slot == "__path__" or (
                        base in {"sys", "sys_dict", "package_path", "finder_element", "module_element"}
                        and slot in _IMPORT_REGISTRY_MEMBERS
                    ):
                        return f"setattr/delattr rewrites {slot}"
                    if base in {"package_path", "finder_element", "module_element"}:
                        return "setattr/delattr rewrites package/finder identity"
                    return None
                if base in {"sys", "sys_dict", "package_path", "finder_element", "module_element"}:
                    return "setattr/delattr rewrites import identity with unproven member"
            return None
        return None


def _import_registry_pollution(scope: _Scope) -> str | None:
    """caller/local helper 对 import 解析注册表的任何静默改动都返回拒绝原因。"""
    facts = _ImportRegistryFacts(scope.tree)
    owner_of: dict[int, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    parameter_names: dict[int, set[str]] = {}
    for function in (
        node
        for node in ast.walk(scope.tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ):
        for node in _provenance_own_nodes(function):
            owner_of[id(node)] = function
        names = {
            argument.arg
            for argument in function.args.posonlyargs
            + function.args.args
            + function.args.kwonlyargs
        }
        if function.args.vararg is not None:
            names.add(function.args.vararg.arg)
        if function.args.kwarg is not None:
            names.add(function.args.kwarg.arg)
        parameter_names[id(function)] = names

    def _helper_actuals(
        receiver: ast.expr, node: ast.AST, *, fail_closed: bool = False
    ) -> str | None:
        function = owner_of.get(id(node))
        if function is None:
            return None
        params = parameter_names.get(id(function), set())
        if not any(
            isinstance(item, ast.Name) and item.id in params for item in ast.walk(receiver)
        ):
            return None
        actuals = _provenance_helper_actual_sources(scope.tree, function, receiver)
        if actuals is None:
            if fail_closed:
                return (
                    "helper parameter actual source is not attributable "
                    "(may alias import registry)"
                )
            return None
        for actual in actuals:
            kind = facts.resolve(actual)
            if kind in {
                *_IMPORT_REGISTRY_MEMBERS,
                "sys_dict",
                "finder_element",
                "module_element",
                "package_path",
            }:
                return f"helper parameter actual is import registry ({kind})"
        return None

    # bootstrap 例外只锚定“真实 caller/module 相对 project_root 的层数 + canonical
    # Path/str/__file__”；parents[0]/上级/动态 index 或 fake 构造一律不豁免。
    expected_root_parents = _expected_root_parent_index(scope.module)
    # star import 等不可枚举 module source 可在运行期重绑 Path/str，bootstrap
    # 例外必须先消费 module source unproven，不能只信字面 import 语法。
    canonical_bootstrap = _canonical_bootstrap_symbols(
        scope.tree, scope.imports
    ) and not _module_source_unproven(scope.inventory, scope.inventory.module_scope_id)

    def _root_consistent_bootstrap(call: ast.Call) -> bool:
        if expected_root_parents is None or not canonical_bootstrap:
            return False
        if id(call) in facts._function_ids:
            return False
        if not isinstance(call.func, ast.Attribute):
            return False
        if facts.resolve(call.func.value) != "path":
            return False
        if call.keywords or any(isinstance(arg, ast.Starred) for arg in call.args):
            return False
        if call.func.attr == "insert":
            if len(call.args) != 2:
                return False
            index = call.args[0]
            if not (
                isinstance(index, ast.Constant)
                and type(index.value) is int
                and index.value == 0
            ):
                return False
            argument = call.args[1]
        elif call.func.attr == "append":
            if len(call.args) != 1:
                return False
            argument = call.args[0]
        else:
            return False
        if not (
            isinstance(argument, ast.Call)
            and isinstance(argument.func, ast.Name)
            and argument.func.id == "str"
            and len(argument.args) == 1
            and not argument.keywords
        ):
            return False
        root = argument.args[0]
        if not isinstance(root, ast.Name):
            return False
        binding = _unique_module_root_binding(scope.tree, root.id)
        return binding is not None and _is_file_root_path_expr(
            binding, expected_root_parents
        )

    for node in ast.walk(scope.tree):
        if isinstance(node, (ast.Assign, ast.Delete)):
            for target in node.targets:
                violation = facts.target_violation(target)
                if violation is not None:
                    return violation
                if isinstance(target, ast.Attribute):
                    violation = _helper_actuals(
                        target.value,
                        node,
                        fail_closed=target.attr in _IMPORT_REGISTRY_MEMBERS
                        or target.attr == "__path__",
                    )
                    if violation is not None:
                        return violation
                elif isinstance(target, ast.Subscript):
                    violation = _helper_actuals(target.value, node)
                    if violation is not None:
                        return violation
        elif isinstance(node, ast.AnnAssign):
            violation = facts.target_violation(node.target)
            if violation is not None:
                return violation
            if isinstance(node.target, ast.Attribute):
                violation = _helper_actuals(
                    node.target.value,
                    node,
                    fail_closed=node.target.attr in _IMPORT_REGISTRY_MEMBERS
                    or node.target.attr == "__path__",
                )
                if violation is not None:
                    return violation
            elif isinstance(node.target, ast.Subscript):
                violation = _helper_actuals(node.target.value, node)
                if violation is not None:
                    return violation
        elif isinstance(node, ast.AugAssign):
            violation = facts.augassign_violation(node.target)
            if violation is not None:
                return violation
            receiver = (
                node.target.value
                if isinstance(node.target, (ast.Attribute, ast.Subscript))
                else node.target
            )
            violation = _helper_actuals(receiver, node, fail_closed=True)
            if violation is not None:
                return violation
        elif isinstance(node, ast.For):
            if facts.resolve(node.iter) in _IMPORT_REGISTRY_MEMBERS:
                for target in ast.walk(node.target):
                    if isinstance(target, ast.Name):
                        facts.paths.setdefault(target.id, "registry")
        elif isinstance(node, ast.Call):
            if _root_consistent_bootstrap(node):
                continue
            violation = facts.call_violation(node)
            if violation is not None:
                return violation
            if isinstance(node.func, ast.Attribute) and (
                node.func.attr in _CONTAINER_MUTATORS
                or node.func.attr
                in {
                    "__setitem__",
                    "__delitem__",
                    "__iadd__",
                    "__ior__",
                    "__imul__",
                    "setdefault",
                }
            ):
                violation = _helper_actuals(
                    node.func.value, node, fail_closed=True
                )
                if violation is not None:
                    return violation
    return None


# --------------------------------------------------------------------------- #
# task-158 回修：canonical imported object / nested member write 防护。
#
# 审计对象是 project_root 里的字面模块源码；caller/helper 在 import 之后改写
# **已导入对象本身或它的深层 member**（pathlib.Path.resolve、
# pathlib.Path.__str__、os.path.realpath、Path.__new__ ...）时，运行期行为
# 不再是已审计源码——即使 `Path(__file__).resolve().parents[1]` 的语法与绑定
# 仍"看着合法"。身份不是名字：module namespace、from-import 的 class /
# function / path alias、getattr/vars/__dict__ selector、literal container
# 元素、helper 形参/返回值转发都归因到同一个 imported 对象；只按 AST 结构与
# import 事实求值，不白名单 resolve/Path 名字。
#
# 边界（bounded，不是完整 Python type system）：
# * 只拒绝**写**（Assign/AnnAssign/AugAssign/Del/For 目标、reflective
#   setattr/delattr、namespace mutator、copy selector 上的嵌套写）；
#   attribute 读/call 不受影响：Path(__file__) 仍是 path data instance，
#   json/pandas/duckdb 等已证返回值仍是 plain data；
# * copy 的**顶层** key/slice 写不改原 namespace/对象，保持安全；copy
#   selector 取出原 class/function 再改其 member 仍是 shared identity
#   mutation，必须拒绝；
# * os.environ 是受限 string config data namespace：literal str key/value
#   subscript 读写保持可证；environ 对象/attribute/handle 替换不是 string data；
# * sys.path/meta_path/... 等 registry 成员由 F7 registry guard 负责，这里不
#   重复判定，也不改写它的 root bootstrap 例外。
# --------------------------------------------------------------------------- #
_IMPORTED_ENV_NAMESPACES = frozenset({("os", "environ")})
_IMPORTED_MEMBER_MUTATORS = frozenset(
    {
        "update",
        "setdefault",
        "pop",
        "popitem",
        "clear",
        "__setitem__",
        "__delitem__",
        "__setattr__",
        "__delattr__",
        "append",
        "extend",
        "insert",
        "remove",
        "sort",
        "reverse",
    }
)
_IMPORTED_SETATTR_LOCALS = frozenset({"setattr", "delattr"})
_IMPORTED_MEMBER_BUDGET = 24
_IMPORTED_MEMBER_DEPTH = 8
_IMPORTED_MEMBER_VIOLATION = "canonical imported object/member is written"
_MIXED_DATA = "container:mixed"

# review-162: field container in-place mutation facts come from the shared
# BindingInventory catalog (_MUTATING_METHODS + mapping-call facts). readonly
# keeps only semantics, never a second method-name catalog: append/extend/insert
# ADD content (added value exprs enter the field source union), while
# remove/reverse/sort/pop/clear/... delete or reorder and taint the whole field.
_CONTAINER_ADD_CALL_METHODS = frozenset({"append", "extend", "insert"})
# review-166: mutator receiver 归属预算。预算截断/循环/多来源都不再是“跳过”，而是
# fail close；不得靠调大预算或增补 alias 形状来放行。
_MUTATOR_ALIAS_BUDGET = 16
_MUTATOR_DATA_DEPTH = 10
# unbound literal builtin dispatch shape: list.insert(h.rows, 0, pathlib) has the
# same semantics as h.rows.insert(0, pathlib); only the receiver shape is inferred
# here, the method catalog is still _MUTATING_METHODS.
_LITERAL_CONTAINER_BUILTINS = frozenset({"list", "dict", "set"})


class _ImportedMemberFacts:
    """有界不动点：import 对象/成员/namespace/copy 的 AST 来源归因。"""

    def __init__(
        self,
        tree: ast.Module,
        imports: dict[str, _Import],
        builtin_identity: _BuiltinIdentity | None = None,
    ) -> None:
        self.tree = tree
        self.imports = imports
        self.builtin_identity = builtin_identity or _BuiltinIdentity.from_tree(tree)
        self.categories: dict[str, str] = {}
        self.containers: dict[str, ast.expr] = {}
        self.helper_returns: dict[str, str] = {}
        self.reflective_setters: set[str] = set(_IMPORTED_SETATTR_LOCALS)
        for local, entry in imports.items():
            if entry.module == "builtins" and entry.name in _IMPORTED_SETATTR_LOCALS:
                self.reflective_setters.add(local)
            if entry.name is None:
                root = entry.module.split(".", 1)[0]
                bound = root if local == root else entry.module
                self.categories[local] = f"module:{bound}"
            else:
                category = self._member_category(entry.module, entry.name)
                if category is not None:
                    self.categories[local] = category
        self._evolve()

    @staticmethod
    def _member_category(module: str, chain: str) -> str | None:
        if module == "sys" and chain.split(".", 1)[0] in _IMPORT_REGISTRY_MEMBERS:
            return None
        if (module, chain) in _IMPORTED_ENV_NAMESPACES:
            return "env"
        return f"member:{module}:{chain}"

    @staticmethod
    def _split(category: str | None) -> tuple[str, str, str] | None:
        if category is None:
            return None
        kind, _, rest = category.partition(":")
        if kind not in {"module", "member", "ns"}:
            return None
        module, _, chain = rest.partition(":")
        return kind, module, chain

    def _builtin_canonical(self, name: str, node: ast.AST) -> bool:
        return self.builtin_identity.canonical(name, node)

    @staticmethod
    def write_identity(category: str | None) -> bool:
        """receiver 的 member 写是否改到 canonical imported 对象（copy 顶层除外）。"""
        if category is None:
            return False
        return not category.startswith("copy:")

    # -- value resolution ---------------------------------------------------
    def _combined_candidates(
        self, candidates: tuple[ast.expr, ...], depth: int
    ) -> str | None:
        """多个候选 source：任一 mutable identity 就必须 Unsupported。

        只有全部候选都是已证 copy / plain data（resolve None）时才保留 copy；
        不能用 first-non-None 让 copy 遮住共享 mutable identity（conditional /
        BoolOp 里 copy 与 imported member 混用时 member 胜出）。
        """
        copy_candidate: str | None = None
        for candidate in candidates:
            found = self.resolve(candidate, depth + 1)
            if found is None:
                continue
            if not self.write_identity(found):
                if copy_candidate is None:
                    copy_candidate = found
                continue
            return found
        return copy_candidate

    def resolve(self, expr: ast.expr | None, depth: int = 0) -> str | None:
        if expr is None or depth > _IMPORTED_MEMBER_DEPTH:
            return None
        if isinstance(expr, ast.Name):
            return self.categories.get(expr.id)
        if isinstance(expr, ast.Attribute):
            base = self.resolve(expr.value, depth + 1)
            if base is None:
                return None
            if expr.attr == "__dict__":
                return self._namespace_of(base)
            return self._attribute_of(base, expr.attr)
        if isinstance(expr, ast.Subscript):
            container = self._container(expr.value)
            if container is not None:
                return self._container_element(container, expr.slice, depth + 1)
            base = self.resolve(expr.value, depth + 1)
            return self._selection(base, expr.slice, depth + 1)
        if isinstance(expr, ast.Call):
            func = expr.func
            if isinstance(func, ast.Name):
                if (
                    func.id == "vars"
                    and len(expr.args) == 1
                    and not expr.keywords
                    and self._builtin_canonical("vars", expr)
                ):
                    return self._namespace_of(self.resolve(expr.args[0], depth + 1))
                if (
                    func.id in _COPY_CONSTRUCTOR_NAMES
                    and len(expr.args) == 1
                    and not expr.keywords
                    and self._builtin_canonical(func.id, expr)
                ):
                    return self._copy_of(self.resolve(expr.args[0], depth + 1))
                if (
                    func.id == "getattr"
                    and len(expr.args) >= 2
                    and not expr.keywords
                    and self._builtin_canonical("getattr", expr)
                ):
                    return self._getattr_category(expr, depth)
                return self.helper_returns.get(func.id)
            if isinstance(func, ast.Attribute):
                base = self.resolve(func.value, depth + 1)
                if func.attr == "copy" and not expr.args and not expr.keywords:
                    return self._copy_of(base)
                if func.attr == "get" and len(expr.args) == 1 and not expr.keywords:
                    return self._selection(base, expr.args[0], depth + 1)
                return None
            return None
        if isinstance(expr, ast.Starred):
            return self.resolve(expr.value, depth + 1)
        if isinstance(expr, ast.IfExp):
            return self._combined_candidates((expr.body, expr.orelse), depth)
        if isinstance(expr, ast.BoolOp):
            return self._combined_candidates(tuple(expr.values), depth)
        return None

    def _namespace_of(self, category: str | None) -> str | None:
        if category is None:
            return None
        if category == "env":
            return "env"
        parsed = self._split(category)
        if parsed is None:
            return None
        kind, module, chain = parsed
        if kind == "module":
            return f"ns:{module}:"
        return f"ns:{module}:{chain}"

    def _attribute_of(self, category: str, attr: str) -> str | None:
        parsed = self._split(category)
        if parsed is None:
            if category == "env":
                return "unknown:env"
            return None
        kind, module, chain = parsed
        if kind == "module":
            return self._member_category(module, attr)
        if kind == "member":
            return f"member:{module}:{chain}.{attr}"
        return f"unknown:ns:{module}:{chain}.{attr}"

    def _copy_of(self, category: str | None) -> str | None:
        if category is None or category == "env":
            return None
        if category.startswith("copy:"):
            return category
        if self._split(category) is not None or category.startswith("unknown:"):
            return f"copy:{category}"
        return None

    def _selection(
        self, category: str | None, key: ast.expr, depth: int
    ) -> str | None:
        if category is None or category == "env":
            return None
        if category.startswith("copy:"):
            return self._copy_element(category[len("copy:") :], key, depth)
        parsed = self._split(category)
        if parsed is None:
            return f"unknown:{category}"
        kind, module, chain = parsed
        if kind == "ns":
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                if chain:
                    return f"member:{module}:{chain}.{key.value}"
                return self._member_category(module, key.value)
            return f"unknown:{category}"
        return f"unknown:{category}"

    def _copy_element(self, inner: str, key: ast.expr, depth: int) -> str | None:
        parsed = self._split(inner)
        if parsed is None:
            return "unknown:copy"
        kind, module, chain = parsed
        if kind == "ns" and isinstance(key, ast.Constant) and isinstance(key.value, str):
            if chain:
                return f"member:{module}:{chain}.{key.value}"
            return self._member_category(module, key.value)
        return "unknown:copy"

    def _getattr_category(self, call: ast.Call, depth: int) -> str | None:
        base = self.resolve(call.args[0], depth + 1)
        slot = call.args[1]
        if isinstance(slot, ast.Constant) and isinstance(slot.value, str):
            if base is None:
                return None
            if slot.value == "__dict__":
                return self._namespace_of(base)
            if self._split(base) is not None:
                return self._attribute_of(base, slot.value)
            return "unknown:env" if base == "env" else None
        if base is not None:
            return f"unknown:{base}"
        return None

    def _container(self, expr: ast.expr) -> ast.expr | None:
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            return expr
        path = _identity_path(expr)
        if path is None:
            return None
        return self.containers.get(path)

    def _container_element(
        self, container: ast.expr, key: ast.expr, depth: int
    ) -> str | None:
        if isinstance(container, ast.Dict):
            if not (
                isinstance(key, ast.Constant) and isinstance(key.value, (str, int))
            ):
                return "unknown:container"
            for item_key, item_value in zip(
                container.keys, container.values, strict=False
            ):
                if (
                    isinstance(item_key, ast.Constant)
                    and item_key.value == key.value
                    and item_value is not None
                ):
                    return self.resolve(item_value, depth + 1)
            return "unknown:container"
        if (
            isinstance(container, (ast.List, ast.Tuple))
            and isinstance(key, ast.Constant)
            and type(key.value) is int
            and 0 <= key.value < len(container.elts)
        ):
            return self.resolve(container.elts[key.value], depth + 1)
        return "unknown:container"

    # -- facts evolution ----------------------------------------------------
    def _evolve(self) -> None:
        budget = _IMPORTED_MEMBER_BUDGET
        changed = True
        while changed and budget:
            budget -= 1
            changed = False
            for node in ast.walk(self.tree):
                for target, source in _provenance_pairs(node):
                    path = _identity_path(target)
                    if path is None:
                        continue
                    if isinstance(source, ast.Lambda) and isinstance(target, ast.Name):
                        category = self.resolve(source.body)
                        if category is not None and path not in self.helper_returns:
                            self.helper_returns[path] = category
                            changed = True
                        continue
                    if isinstance(source, ast.Name) and source.id in self.containers:
                        current = self.containers.get(path)
                        if current is not self.containers[source.id]:
                            self.containers[path] = self.containers[source.id]
                        continue
                    if isinstance(source, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
                        self.containers[path] = source
                        continue
                    category = self.resolve(source)
                    if category is not None and self.categories.get(path) != category:
                        self.categories[path] = category
                        changed = True
            for function in (
                node
                for node in ast.walk(self.tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            ):
                if function.name in self.helper_returns:
                    continue
                for item in ast.walk(function):
                    if isinstance(item, ast.Return) and item.value is not None:
                        category = self.resolve(item.value)
                        if category is not None:
                            self.helper_returns[function.name] = category
                            changed = True
                            break


def _store_target_leaves(target: ast.expr) -> list[ast.expr]:
    """递归展开 store target 的 Tuple/List/Starred 叶子（Attribute/Subscript/Name）。

    赋值、For、comprehension、With、Delete 与函数身份 fallback 共用同一形状遍历，
    不再只解一层 Tuple；未知/new target kind 原样作为叶子交给调用方判定。"""
    if isinstance(target, ast.Starred):
        return _store_target_leaves(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        leaves: list[ast.expr] = []
        for item in target.elts:
            leaves.extend(_store_target_leaves(item))
        return leaves
    return [target]


def _imported_object_member_write(scope: _Scope) -> str | None:
    """canonical imported 对象/深层 member 的写必须 fail closed（入口 preflight）。"""
    facts = _ImportedMemberFacts(scope.tree, scope.imports, _builtin_identity(scope))
    scoped_facts = _LocalObjectFacts(scope, facts)
    owner_of: dict[int, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    parameter_names: dict[int, set[str]] = {}
    method_class: dict[int, ast.ClassDef] = {}
    class_defs: dict[str, ast.ClassDef] = {}
    functions = [
        node
        for node in ast.walk(scope.tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    for container in ast.walk(scope.tree):
        if isinstance(container, ast.ClassDef):
            class_defs.setdefault(container.name, container)
            for item in container.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    method_class[id(item)] = container
    for function in functions:
        for node in _provenance_own_nodes(function):
            owner_of[id(node)] = function
        names = {
            argument.arg
            for argument in function.args.posonlyargs
            + function.args.args
            + function.args.kwonlyargs
        }
        if function.args.vararg is not None:
            names.add(function.args.vararg.arg)
        if function.args.kwarg is not None:
            names.add(function.args.kwarg.arg)
        parameter_names[id(function)] = names

    # receiver 不按字面参数名授权：只有 class body 里的实例方法/classmethod 的第一个
    # 位置形参是 receiver；staticmethod 与普通 helper 一律走既有实参归因。
    def _positional(function: ast.FunctionDef | ast.AsyncFunctionDef):
        return function.args.posonlyargs + function.args.args

    def _decorator_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        names: set[str] = set()
        for decorator in function.decorator_list:
            if isinstance(decorator, ast.Name):
                names.add(decorator.id)
            elif isinstance(decorator, ast.Attribute):
                names.add(decorator.attr)
        return names

    self_param_of: dict[int, str] = {}
    class_param_of: dict[int, str] = {}
    for function in functions:
        positional = _positional(function)
        if not positional or id(function) not in method_class:
            continue
        decorators = _decorator_names(function)
        if "staticmethod" in decorators:
            continue
        if "classmethod" in decorators:
            class_param_of[id(function)] = positional[0].arg
        else:
            self_param_of[id(function)] = positional[0].arg

    def _direct_receiver_roots(function, name: str) -> set[str]:
        """receiver 的直接 Name alias（h = self / h = cls），有界不动点。"""
        roots = {name}
        changed = True
        while changed:
            changed = False
            for node in _provenance_own_nodes(function):
                if isinstance(node, ast.Assign):
                    targets, value = list(node.targets), node.value
                elif isinstance(node, ast.AnnAssign) and node.value is not None:
                    targets, value = [node.target], node.value
                else:
                    continue
                if isinstance(value, ast.Name) and value.id in roots:
                    for target in targets:
                        if isinstance(target, ast.Name) and target.id not in roots:
                            roots.add(target.id)
                            changed = True
        return roots

    receiver_roots_of: dict[int, set[str]] = {}
    for function in functions:
        receiver = self_param_of.get(id(function)) or class_param_of.get(id(function))
        if receiver is not None:
            receiver_roots_of[id(function)] = _direct_receiver_roots(function, receiver)

    field_assignments_cache: dict[
        int,
        dict[str, list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, ast.expr]]],
    ] = {}

    def _field_target_name(target: ast.expr, receiver: str) -> str | None:
        if (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == receiver
        ):
            return target.attr
        return None

    def _class_field_assignments(klass: ast.ClassDef):
        """class 内所有 receiver.field = value / setattr(receiver, 'field', value) 来源。"""
        cached = field_assignments_cache.get(id(klass))
        if cached is not None:
            return cached
        result: dict[
            str, list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, ast.expr]]
        ] = {}
        for method in klass.body:
            if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            receiver = self_param_of.get(id(method)) or class_param_of.get(id(method))
            if receiver is None:
                continue
            for node in _provenance_own_nodes(method):
                if isinstance(node, ast.Assign):
                    targets, value = list(node.targets), node.value
                elif isinstance(node, ast.AnnAssign) and node.value is not None:
                    targets, value = [node.target], node.value
                elif (
                    isinstance(node, ast.Expr)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == "setattr"
                    and len(node.value.args) == 3
                    and isinstance(node.value.args[0], ast.Name)
                    and node.value.args[0].id == receiver
                    and isinstance(node.value.args[1], ast.Constant)
                    and isinstance(node.value.args[1].value, str)
                ):
                    result.setdefault(node.value.args[1].value, []).append(
                        (method, node.value.args[2])
                    )
                    continue
                else:
                    continue
                pairs: list[tuple[ast.expr, ast.expr]] = []
                if (
                    len(targets) == 1
                    and isinstance(targets[0], (ast.Tuple, ast.List))
                    and isinstance(value, (ast.Tuple, ast.List))
                    and len(targets[0].elts) == len(value.elts)
                ):
                    pairs = list(zip(targets[0].elts, value.elts, strict=False))
                else:
                    pairs = [(target, value) for target in targets]
                for target, source in pairs:
                    field = _field_target_name(target, receiver)
                    if field is not None:
                        result.setdefault(field, []).append((method, source))
        field_assignments_cache[id(klass)] = result
        return result

    construction_nominal_cache: dict[int, bool] = {}

    def _construction_is_nominal(klass: ast.ClassDef) -> bool:
        """class 构造仍返回该类实例（无 decorator/metaclass/base/__new__ 替换）。"""
        cached = construction_nominal_cache.get(id(klass))
        if cached is not None:
            return cached
        nominal = True
        if klass.decorator_list or klass.keywords or klass.bases:
            nominal = False
        if nominal:
            for member in klass.body:
                if (
                    isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and member.name == "__new__"
                ):
                    nominal = False
                    break
                if isinstance(member, (ast.Assign, ast.AnnAssign)):
                    targets = (
                        member.targets if isinstance(member, ast.Assign) else [member.target]
                    )
                    if member.value is not None and any(
                        isinstance(target, ast.Name) and target.id == "__new__"
                        for target in targets
                    ):
                        nominal = False
                        break
        if nominal:
            for node in ast.walk(scope.tree):
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    if any(
                        isinstance(target, ast.Name) and target.id == klass.name
                        for target in targets
                    ):
                        nominal = False
                        break
                if (
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == klass.name
                ):
                    nominal = False
                    break
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        local = alias.asname or alias.name.split(".", 1)[0]
                        if local == klass.name:
                            nominal = False
                            break
                    if not nominal:
                        break
        construction_nominal_cache[id(klass)] = nominal
        return nominal

    def _value_sources(function, value: ast.expr) -> list[ast.expr] | None:
        """字段 value 的真实来源；形参承载必须追到文件内 callsite 的真实实参。"""
        params = parameter_names.get(id(function), set())
        aliases = _helper_parameter_alias_roots(function, params)
        if not any(
            isinstance(item, ast.Name) and (item.id in params or item.id in aliases)
            for item in ast.walk(value)
        ):
            return [value]
        klass = method_class.get(id(function))
        if klass is not None and function.name == "__init__" and _positional(function):
            if not _construction_is_nominal(klass):
                return None
            sources: list[ast.expr] = []
            found = False
            for call in ast.walk(scope.tree):
                if not (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id == klass.name
                ):
                    continue
                # class 调用构造时 receiver 由解释器隐式绑定，实参对应 self 之后形参。
                mapping = _call_argument_bindings(function, call, skip_first=True)
                if mapping is None:
                    return None
                resolved = _bound_source_exprs(value, mapping, scope.tree, aliases)
                if resolved is None:
                    return None
                sources.extend(resolved)
                found = True
            # 文件内没有构造点：字段真实值未知，不能当 caller-owned plain 洗白。
            return sources if found else None
        actuals = _provenance_helper_actual_sources(scope.tree, function, value)
        if not actuals:
            return None
        return actuals

    field_values_cache: dict[tuple[int, str], list[ast.expr] | None] = {}

    def _field_value_exprs(function, field: str) -> list[ast.expr] | None:
        klass = method_class.get(id(function))
        if klass is None:
            return None
        key = (id(klass), field)
        if key in field_values_cache:
            return field_values_cache[key]
        field_values_cache[key] = None
        assignments = _class_field_assignments(klass).get(field)
        if not assignments:
            return None
        values: list[ast.expr] = []
        for owner, value in assignments:
            expanded = _value_sources(owner, value)
            if expanded is None:
                return None
            values.extend(expanded)
        result = values or None
        field_values_cache[key] = result
        return result

    marker = object()

    def _self_chain(expr: ast.expr, roots: set[str]):
        """receiver 必须是纯 receiver.attr/subscript(字面) 链；否则不按 self 归因。"""
        segments: list[tuple[str, str, ast.expr | None]] = []
        node = expr
        while True:
            if isinstance(node, ast.Attribute):
                segments.append(("attr", node.attr, None))
                node = node.value
            elif isinstance(node, ast.Subscript):
                segments.append(("item", "", node.slice))
                node = node.value
            elif isinstance(node, ast.Name) and node.id in roots:
                segments.reverse()
                return segments
            else:
                return None

    def _expand_self(function, expr: ast.expr):
        """receiver 展开成真实 value source；None 表示 self 字段来源不可归属。"""
        roots = receiver_roots_of.get(id(function))
        if roots is None:
            return (False, [])
        segments = _self_chain(expr, roots)
        if segments is None:
            return (False, [])
        candidates: list[object] = [marker]
        for kind, attr, slice_expr in segments:
            expanded: list[object] = []
            for candidate in candidates:
                if candidate is marker:
                    if kind != "attr":
                        return (True, None)
                    values = _field_value_exprs(function, attr)
                    if values is None:
                        return (True, None)
                    expanded.extend(values)
                elif kind == "attr":
                    expanded.append(
                        ast.Attribute(value=candidate, attr=attr, ctx=ast.Load())
                    )
                else:
                    expanded.append(
                        ast.Subscript(value=candidate, slice=slice_expr, ctx=ast.Load())
                    )
            if not expanded:
                return (True, None)
            candidates = expanded
        return (True, candidates)

    def _register_receiver_aliases() -> None:
        """self 字段局部 alias / method return alias 也归因，防止换 receiver 形态。"""
        for function in functions:
            if id(function) not in receiver_roots_of:
                continue
            for node in _provenance_own_nodes(function):
                target: ast.expr | None = None
                value: ast.expr | None = None
                if isinstance(node, ast.Assign) and len(node.targets) == 1:
                    target, value = node.targets[0], node.value
                elif isinstance(node, ast.AnnAssign) and node.value is not None:
                    target, value = node.target, node.value
                if not (isinstance(target, ast.Name) and value is not None):
                    continue
                rooted, candidates = _expand_self(function, value)
                if not rooted or candidates is None:
                    continue
                categories = [
                    facts.resolve(candidate)
                    for candidate in candidates
                    if candidate is not marker
                ]
                imported = next(
                    (
                        category
                        for category in categories
                        if category is not None and facts.write_identity(category)
                    ),
                    None,
                )
                if imported is not None:
                    facts.categories.setdefault(target.id, imported)
            for value in (
                node.value
                for node in _provenance_own_nodes(function)
                if isinstance(node, ast.Return) and node.value is not None
            ):
                rooted, candidates = _expand_self(function, value)
                if not rooted:
                    continue
                if candidates is None:
                    facts.helper_returns.setdefault(function.name, "unknown:self")
                    continue
                categories = [
                    facts.resolve(candidate)
                    for candidate in candidates
                    if candidate is not marker
                ]
                imported = next(
                    (
                        category
                        for category in categories
                        if category is not None and facts.write_identity(category)
                    ),
                    None,
                )
                if imported is not None:
                    facts.helper_returns.setdefault(function.name, imported)

    class_alias_of: dict[str, str] = {}
    for node in ast.walk(scope.tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Name)
            and node.value.id in class_defs
        ):
            class_alias_of[node.targets[0].id] = node.value.id
    unbound_method_aliases: set[str] = set()
    for node in ast.walk(scope.tree):
        if not (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Attribute)
        ):
            continue
        base = node.value.value
        if isinstance(base, ast.Name) and (
            base.id in class_defs or base.id in class_alias_of
        ):
            unbound_method_aliases.add(node.targets[0].id)

    module_bound_names = {
        node.name
        for node in scope.tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    for node in scope.tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            module_bound_names.update(
                target.id for target in targets if isinstance(target, ast.Name)
            )
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            module_bound_names.update(
                alias.asname or alias.name.split(".", 1)[0] for alias in node.names
            )

    unbound_cache: dict[int, str | None] = {}

    def _unbound_self_violation(function, self_name: str) -> str | None:
        """Class.method(imported_module, ...) 把 imported 对象当 self：必须拒绝。"""
        if id(function) in unbound_cache:
            return unbound_cache[id(function)]
        klass = method_class.get(id(function))
        class_name = klass.name if klass is not None else ""
        result: str | None = None
        for call in ast.walk(scope.tree):
            if not isinstance(call, ast.Call):
                continue
            callee = call.func
            unbound = False
            if isinstance(callee, ast.Name) and callee.id == function.name:
                # 只有该名字不是模块级 def/class/import/赋值时，裸名调用才可能是
                # “把 self 当普通实参”的 unbound class method 调用。
                unbound = function.name not in module_bound_names
            elif isinstance(callee, ast.Attribute) and callee.attr == function.name:
                base = callee.value
                if isinstance(base, ast.Name) and (
                    base.id in class_defs
                    or base.id in class_alias_of
                    or base.id in unbound_method_aliases
                ):
                    unbound = True
            if not unbound:
                continue
            mapping = _call_argument_bindings(function, call, skip_first=False)
            actual = mapping.get(self_name) if mapping is not None else None
            if actual is None:
                result = (
                    f"{class_name}.{function.name} is called unbound with an "
                    "unattributable self actual"
                )
                break
            if facts.write_identity(facts.resolve(actual)):
                result = (
                    f"{class_name}.{function.name}(...) unbound call passes imported "
                    f"object as self ({ast.unparse(actual)})"
                )
                break
            if isinstance(actual, ast.Name):
                call_owner = owner_of.get(id(call))
                if call_owner is not None and actual.id in parameter_names.get(
                    id(call_owner), set()
                ):
                    result = (
                        f"{class_name}.{function.name}(...) unbound call passes "
                        f"unknown external self {actual.id!r}"
                    )
                    break
        unbound_cache[id(function)] = result
        return result

    def _self_receiver_violation(
        function, receiver: ast.expr, candidates: list[object] | None
    ) -> str | None:
        self_name = self_param_of.get(id(function)) or class_param_of.get(
            id(function)
        )
        if self_name is None:
            return None
        if id(function) in self_param_of:
            unbound = _unbound_self_violation(function, self_name)
            if unbound is not None:
                return f"{ast.unparse(receiver)} ({unbound})"
        if candidates is None:
            return (
                f"{ast.unparse(receiver)} (self field provenance is not attributable: "
                "field value source is dynamic/parameter/helper/return alias)"
            )
        for candidate in candidates:
            if candidate is marker:
                return None
            if facts.write_identity(facts.resolve(candidate)):
                return (
                    f"{ast.unparse(receiver)} (self field resolves to imported "
                    f"object {ast.unparse(candidate)})"
                )
        return None

    _register_receiver_aliases()

    def _helper_param_identity(receiver: ast.expr, node: ast.AST) -> str | None:
        function = owner_of.get(id(node))
        if function is None:
            return None
        rooted, candidates = _expand_self(function, receiver)
        if rooted:
            return _self_receiver_violation(function, receiver, candidates)
        params = parameter_names.get(id(function), set())
        aliases = _helper_parameter_alias_roots(function, params)
        if not any(
            isinstance(item, ast.Name)
            and (item.id in params or item.id in aliases)
            for item in ast.walk(receiver)
        ):
            return None
        actuals = _provenance_helper_actual_sources(scope.tree, function, receiver)
        if actuals is None:
            return (
                f"{ast.unparse(receiver)} (helper actual source is not "
                "attributable: starred/dynamic/unsupported argument shape)"
            )
        if not actuals:
            # 文件内没有调用点：模型只覆盖本树 caller，bounded 不宣称外部安全。
            return None
        for actual in actuals:
            if facts.write_identity(facts.resolve(actual)):
                return f"{ast.unparse(receiver)} (helper actual {ast.unparse(actual)})"
        return None

    def _helper_call_bindings(
        function: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> list[dict[str, ast.expr]] | None:
        mappings: list[dict[str, ast.expr]] = []
        for call in ast.walk(scope.tree):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Name) and call.func.id == function.name:
                skip_first = False
            elif (
                isinstance(call.func, ast.Attribute)
                and call.func.attr == function.name
            ):
                skip_first = True
            else:
                continue
            mapping = _call_argument_bindings(function, call, skip_first=skip_first)
            if mapping is None:
                return None
            mappings.append(mapping)
        return mappings

    def _actual_is_data(expr: ast.expr) -> bool:
        category = scoped_facts._value(
            expr, scoped_facts._scope_key(expr), None, 0
        )
        if category is None or scoped_facts.flagged(category):
            return False
        if isinstance(expr, ast.Dict):
            for value in expr.values:
                if value is not None and not _actual_is_data(value):
                    return False
        elif isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            for element in expr.elts:
                if not _actual_is_data(element):
                    return False
        return True

    def _param_slot_bounded(receiver: ast.expr, node: ast.AST) -> bool:
        """helper 形参承载的容器 slot 写按真实 file-local 实参归因：全部实参为
        plain/container data 才允许；无可归属 callsite 时保持既有 bounded 外部语义。"""
        function = owner_of.get(id(node))
        if function is None:
            return False
        params = parameter_names.get(id(function), set())
        roots = {
            item.id
            for item in ast.walk(receiver)
            if isinstance(item, ast.Name) and item.id in params
        }
        if not roots:
            return False
        mappings = _helper_call_bindings(function)
        if mappings is None:
            return False
        if not mappings:
            return True
        for mapping in mappings:
            for root in roots:
                actual = mapping.get(root)
                if actual is None or not _actual_is_data(actual):
                    return False
        return True

    def _registry_owned(receiver: ast.expr) -> bool:
        """sys.path/meta_path/modules 等 import-registry 成员由 F7 registry guard
        单独负责；F8 不重复判定，也不把 canonical root bootstrap 误杀。"""
        root = _attribute_root_name(receiver)
        if root is None or facts.categories.get(root) != "module:sys":
            return False
        path = _identity_path(receiver)
        if path is None:
            return False
        return any(
            part in _IMPORT_REGISTRY_MEMBERS for part in path.split(".")[1:]
        )

    def _receiver_violation(
        receiver: ast.expr,
        node: ast.AST,
        *,
        slot: bool = False,
        attribute_write: bool = False,
    ) -> str | None:
        if facts.write_identity(facts.resolve(receiver)):
            return ast.unparse(receiver)
        found = _helper_param_identity(receiver, node)
        if found is not None:
            return found
        if _registry_owned(receiver):
            return None
        scoped = scoped_facts.category_of(receiver, node)
        if scoped is not None and scoped_facts.flagged(scoped):
            # bounded：file-local 实参证明的 helper param slot；未知 bare receiver
            # 的 mutator/slot 写按 caller-owned data；namespace attribute 写
            # （m.Path = ... / setattr(unknown, ...)）不授权，必须 fail closed。
            # review-167：scope-aware plain/copy 容器的 subscript slot 写由
            # _record_plain_subscript_mutation 把根标记 tainted，读侧会 unknown:field；
            # 这里仅对仍能被 scope-aware 证明为 plain data 的 receiver 放行该写本身。
            plain_receiver = scoped_facts._mutator_receiver_data(receiver, node)
            if (
                (slot and _param_slot_bounded(receiver, node))
                or (
                    plain_receiver
                    and (slot or (isinstance(node, ast.Call) and not attribute_write))
                )
                or (
                    isinstance(receiver, ast.Name)
                    and scoped.startswith("unknown:")
                    and ((isinstance(node, ast.Call) and not attribute_write) or slot)
                )
            ):
                return None
            return f"{ast.unparse(receiver)} (local object/value source is {scoped})"
        return None

    def _env_scalar_write(value: ast.expr | None, key: ast.expr) -> bool:
        return (
            isinstance(key, ast.Constant)
            and isinstance(key.value, str)
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        )

    def _target_violation(
        target: ast.expr, node: ast.AST, value: ast.expr | None
    ) -> str | None:
        for item in _store_target_leaves(target):
            if isinstance(item, ast.Attribute):
                found = _receiver_violation(item.value, node)
                if found is not None:
                    return f"imported object member {item.attr!r} is written: {found}"
                write_found = scoped_facts.write_target_violation(item, node)
                if write_found is not None:
                    return f"unproven writable field target: {write_found}"
            elif isinstance(item, ast.Subscript):
                if facts.resolve(item.value) == "env":
                    if not _env_scalar_write(value, item.slice):
                        return (
                            "environment namespace is written with non-string/"
                            f"unknown value: {ast.unparse(item)}"
                        )
                    continue
                found = _receiver_violation(item.value, node, slot=True)
                if found is not None:
                    return f"imported object entry is written: {found}"
                write_found = scoped_facts.write_target_violation(item, node)
                if write_found is not None:
                    return f"unproven writable field target: {write_found}"
        return None

    def _call_violation(call: ast.Call) -> str | None:
        func = call.func
        if isinstance(func, ast.Name) and func.id in facts.reflective_setters:
            if not call.args or any(isinstance(arg, ast.Starred) for arg in call.args):
                return f"reflective setter shape is not audited: {ast.unparse(call)}"
            found = _receiver_violation(call.args[0], call, attribute_write=True)
            if found is not None:
                return f"imported identity is rewritten via {func.id}(): {found}"
            attr_name: str | None = None
            if (
                len(call.args) >= 2
                and isinstance(call.args[1], ast.Constant)
                and isinstance(call.args[1].value, str)
            ):
                attr_name = call.args[1].value
            write_found = scoped_facts.attribute_write_violation(
                call.args[0], attr_name, call
            )
            if write_found is not None:
                return (
                    f"reflective field write target has no proven writable "
                    f"source: {write_found}"
                )
            return None
        if isinstance(func, ast.Attribute) and func.attr in _IMPORTED_MEMBER_MUTATORS:
            category = facts.resolve(func.value)
            if category == "env":
                return (
                    "environment namespace handle is mutated via "
                    f".{func.attr}(): {ast.unparse(call)}"
                )
            found = _receiver_violation(func.value, call)
            if found is not None:
                return f"imported object member is mutated via .{func.attr}(): {found}"
            return None
        if isinstance(func, ast.Name):
            category = facts.resolve(func)
            if (
                category is not None
                and category.startswith("member:")
                and category.rsplit(".", 1)[-1] in _IMPORTED_MEMBER_MUTATORS
            ):
                return f"stored imported member mutator is called: {ast.unparse(call)}"
        return None

    for node in ast.walk(scope.tree):
        if isinstance(node, ast.Assign):
            targets, value = list(node.targets), node.value
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets, value = [node.target], node.value
        elif isinstance(node, ast.Delete):
            targets, value = list(node.targets), None
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            targets, value = [node.target], None
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is None:
                    continue
                violation = _target_violation(item.optional_vars, node, None)
                if violation is not None:
                    return violation
            continue
        elif isinstance(
            node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
        ):
            # task-171 回修：comprehension generator 的隐式 Attribute/Subscript STORE
            # 与普通 Attribute/For target 走同一 scope-local receiver/来源判定，
            # 不能只扫 Assign/For/Call 而漏掉 comp target 写 imported/未知 namespace。
            for generator in node.generators:
                violation = _target_violation(generator.target, node, None)
                if violation is not None:
                    return violation
            continue
        elif isinstance(node, ast.Call):
            violation = _call_violation(node)
            if violation is not None:
                return violation
            continue
        else:
            continue
        for target in targets:
            violation = _target_violation(target, node, value)
            if violation is not None:
                return violation
    return None


class _LocalObjectFacts:
    """有界 object/value-path source 归因（module/function/class body/method 同一字段语义）。

    只用 AST/scope identity（函数/类节点 id）做 key：同名 local 变量或类在不同 scope
    不共享 cache。字段值来源 unknown 不默认 plain；deep member 写由调用方 fail closed。
    """

    def __init__(self, scope: _Scope, imported: _ImportedMemberFacts) -> None:
        self.scope = scope
        self.tree = scope.tree
        self.imported = imported
        self.parents = _parents(scope.tree)
        self._parent_scope: dict[object, object] = {}
        self._scope_locals: dict[object, set[str]] = {}
        self._global_names: dict[object, set[str]] = {}
        self._nonlocal_names: dict[object, set[str]] = {}
        self._local_imports: dict[object, dict[str, str]] = {}
        self._module_names: set[str] = set()
        self._method_receivers: dict[object, tuple[ast.ClassDef, str, bool]] = {}
        self._dynamic_fields: set[str] = set()
        self._decorated_fields: set[tuple[int, str]] = set()
        self._call_match_active: set[int] = set()
        self._classes_by_id = {
            id(node): node for node in ast.walk(scope.tree) if isinstance(node, ast.ClassDef)
        }
        self._functions_by_id = {
            id(node): node
            for node in ast.walk(scope.tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.bindings: dict[tuple[object, str], list[ast.expr]] = {}
        self.classes: dict[tuple[object, str], ast.ClassDef | None] = {}
        self.class_fields: dict[tuple[int, str], list[tuple[ast.AST, ast.expr]]] = {}
        self.instance_fields: dict[tuple[int, str], list[tuple[ast.AST, ast.expr]]] = {}
        self.objects: dict[str, tuple[ast.ClassDef, ast.Call]] = {}
        self._containers: dict[int, tuple[ast.expr, dict, object]] = {}
        self._nominal_cache: dict[int, bool] = {}
        self._precomputed_field_categories: dict[tuple[int, str], list[str]] = {}
        self._tainted_plain_nodes: set[int] = set()
        self._dynamic_object_classes: set[int] = set()
        self._pure_record_cache: dict[int, bool] = {}
        self._pctx: _ProvenanceContext | None = None
        self._comp_target_auth_active: set[int] = set()
        self._inventory_scope_ids: dict[object, str] = {}
        self._unproven_binding_cache: dict[tuple[object, str], bool] = {}
        self._descriptor_fields_cache: dict[int, set[str]] = {}
        self._descriptor_protocol_cache: dict[int, bool] = {}
        self._class_nodes_by_name: dict[str, list[ast.ClassDef]] = {}
        for item in self._classes_by_id.values():
            self._class_nodes_by_name.setdefault(item.name, []).append(item)
        self._build()

    def _own_scope_nodes(self, root: ast.AST):
        """root 自身 scope 的节点（不下降嵌套 def/class/lambda 的 body）。"""
        module_root = isinstance(root, ast.Module)
        for node in ast.walk(root):
            if node is root:
                yield node
                continue
            current = self.parents.get(id(node))
            while current is not None and not isinstance(
                current,
                (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef),
            ):
                current = self.parents.get(id(current))
            if current is root or (module_root and current is None):
                yield node

    @staticmethod
    def _target_names(target: ast.expr) -> set[str]:
        return {item.id for item in ast.walk(target) if isinstance(item, ast.Name)}

    @staticmethod
    def _binding_names(target: ast.expr) -> set[str]:
        """只把 Name/tuple/list/starred 解包目标算作 local binding；
        h.field = ... / h[k] = ... 不绑定 h。"""
        if isinstance(target, ast.Name):
            return {target.id}
        if isinstance(target, (ast.Tuple, ast.List)):
            names: set[str] = set()
            for item in target.elts:
                names |= _LocalObjectFacts._binding_names(item)
            return names
        if isinstance(target, ast.Starred):
            return _LocalObjectFacts._binding_names(target.value)
        return set()

    def _collect_scope_locals(self, root: ast.AST) -> set[str]:
        names: set[str] = set()
        if isinstance(root, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            arguments = root.args
            for argument in (
                list(arguments.posonlyargs) + list(arguments.args) + list(arguments.kwonlyargs)
            ):
                names.add(argument.arg)
            if arguments.vararg is not None:
                names.add(arguments.vararg.arg)
            if arguments.kwarg is not None:
                names.add(arguments.kwarg.arg)
        for node in self._own_scope_nodes(root):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    names |= self._binding_names(target)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                names |= self._binding_names(node.target)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        names |= self._binding_names(item.optional_vars)
            elif isinstance(node, ast.ExceptHandler) and node.name is not None:
                names.add(node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    names.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.NamedExpr):
                names |= self._binding_names(node.target)
        return names

    def _for_iter_plain(self, node: ast.For | ast.AsyncFor) -> bool:
        """for 迭代器是否已证 plain data（literal/canonical 只读纯构造器）。"""
        iterable = node.iter
        if isinstance(iterable, (ast.List, ast.Tuple, ast.Set)):
            return all(
                not isinstance(item, ast.Starred) and self._plain(item, None)
                for item in iterable.elts
            )
        if isinstance(iterable, ast.Dict):
            keys = _dict_iter_key_sources(iterable)
            return keys is not None and all(self._plain(key, None) for key in keys)
        if isinstance(iterable, ast.Name):
            return self._plain(iterable, None)
        if isinstance(iterable, ast.Call):
            func = iterable.func
            if isinstance(func, ast.Name) and func.id in _PURE_BUILTIN_CALLS:
                if self._shadowed_in_lexical_scope(func.id, iterable):
                    return False
                return all(self._plain(a, None) for a in iterable.args) and all(
                    keyword.arg is not None
                    and self._plain(keyword.value, None)
                    for keyword in iterable.keywords
                )
        return False

    @staticmethod
    def _literal_for_sources(
        node: ast.For | ast.AsyncFor,
    ) -> list[tuple[str, ast.expr]]:
        """literal 容器的 for target 值 source（仅递归 Name 解包；其余不扩权）。"""
        iterable = node.iter
        if isinstance(iterable, (ast.List, ast.Tuple, ast.Set)):
            items = list(iterable.elts)
        elif isinstance(iterable, ast.Dict):
            dict_keys = _dict_iter_key_sources(iterable)
            if dict_keys is None:
                return []
            items = list(dict_keys)
        else:
            return []
        if not items or any(isinstance(item, ast.Starred) for item in items):
            return []
        pairs: list[tuple[str, ast.expr]] = []

        def unpack(target: ast.expr, source: ast.expr) -> None:
            if isinstance(target, ast.Name):
                pairs.append((target.id, source))
                return
            if isinstance(target, ast.Starred):
                return
            if (
                isinstance(target, (ast.Tuple, ast.List))
                and isinstance(source, (ast.Tuple, ast.List))
                and len(target.elts) == len(source.elts)
                and not any(isinstance(item, ast.Starred) for item in target.elts)
                and not any(isinstance(item, ast.Starred) for item in source.elts)
            ):
                for item_target, item_source in zip(
                    target.elts, source.elts, strict=True
                ):
                    unpack(item_target, item_source)

        for item in items:
            unpack(node.target, item)
        return pairs

    @staticmethod
    def _binding_event_unproven(event) -> bool:
        """单个 BindingInventory 事件是否让当前 binding 不可证为 plain。"""
        kind = event.kind
        if not event.value_binding:
            return kind == "delete"
        if kind in ("assign", "ann_assign", "walrus", "aug_assign"):
            return False
        if kind in ("for", "async_for"):
            node = event.node
            if not isinstance(node, (ast.For, ast.AsyncFor)):
                return True
            # for 是否 plain 由调用方按当前 scope 的 plain 证据再判；这里先带出节点。
            return True
        return True

    def _scope_binding_unproven(self, key: object, name: str) -> bool:
        """该 lexical scope 对 name 的当前 binding 是否不可证（for/with/except/
        comprehension/match/param/delete 等真实重绑，旧 Assign 的 plain 值不能继续
        冒充当前 plain 绑定）。for 的 literal/canonical 只读数据迭代器保留 plain。"""
        cache_key = (key, name)
        cached = self._unproven_binding_cache.get(cache_key)
        if cached is not None:
            return cached
        result = False
        scope_id = self._inventory_scope_ids.get(key)
        if scope_id is not None:
            events = self.scope.inventory.bindings(name, scope_id)
            if events:
                result = any(
                    (
                        not self._for_iter_plain(event.node)
                        if event.kind in ("for", "async_for")
                        and isinstance(event.node, (ast.For, ast.AsyncFor))
                        else self._binding_event_unproven(event)
                    )
                    for event in events
                )
        self._unproven_binding_cache[cache_key] = result
        return result

    def _nearest_local_scope(self, scope_key: object, name: str) -> object | None:
        key: object | None = self._parent_scope.get(scope_key)
        seen: set[object] = set()
        while key is not None and key not in seen:
            seen.add(key)
            if key[0] in ("f", "l"):
                if name in self._global_names.get(key, ()):
                    key = ("m", 0)
                    continue
                if name in self._nonlocal_names.get(key, ()):
                    key = self._parent_scope.get(key)
                    continue
                if name in self._scope_locals.get(key, ()):
                    return key
            key = self._parent_scope.get(key)
        return None

    def _binding_scope_key(self, node: ast.AST, root: str) -> object:
        key = self._scope_key(node)
        if key[0] in ("f", "l"):
            if root in self._global_names.get(key, ()):
                return ("m", 0)
            if root in self._nonlocal_names.get(key, ()):
                target = self._nearest_local_scope(key, root)
                return target if target is not None else ("z", id(key))
            return key
        if key[0] == "c" and root in self._global_names.get(key, ()):
            return ("m", 0)
        return key

    @staticmethod
    def _namespace_base(expr: ast.expr) -> bool:
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "vars"
            and len(expr.args) == 1
        ):
            return True
        return isinstance(expr, ast.Attribute) and expr.attr == "__dict__"

    def _collect_dynamic_fields(self) -> set[str]:
        """vars(obj)/obj.__dict__/setattr 的 literal-key 写是未知 namespace 来源：
        同名 class/instance field 之后再被 deep 访问必须 fail closed（taint）。"""
        names: set[str] = set()
        setters = set(self.imported.reflective_setters)
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                func = node.func
                if (
                    isinstance(func, ast.Name)
                    and func.id in setters
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                ):
                    names.add(node.args[1].value)
                continue
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            elif isinstance(node, ast.Delete):
                targets = list(node.targets)
            else:
                continue
            for target in targets:
                if not isinstance(target, ast.Subscript):
                    continue
                key = target.slice
                if (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and self._namespace_base(target.value)
                ):
                    names.add(key.value)
        return names

    # -- scope/AST identity --------------------------------------------------
    def _scope_key(self, node: ast.AST) -> object:
        current = self.parents.get(id(node))
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return ("f", id(current))
            if isinstance(current, ast.ClassDef):
                return ("c", id(current))
            current = self.parents.get(id(current))
        return ("m", 0)

    def _enclosing_scope_key(self, node: ast.AST) -> object:
        """真实 Python lexical 父 scope：函数/类的作用域父链跳过 class body。"""
        current = self.parents.get(id(node))
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return ("f", id(current))
            if isinstance(current, ast.Lambda):
                return ("l", id(current))
            current = self.parents.get(id(current))
        return ("m", 0)

    def _class_at(self, key: object, name: str) -> str | None:
        klass = self.classes.get((key, name))
        if klass is None:
            return None
        return f"class:{id(klass)}"

    def _lexical_name(self, scope_key: object, name: str) -> str | None:
        """按真实 Python binding 规则解析 Name：local 遮蔽 outer，global/nonlocal
        跳转，method 不闭包 class body；无法证明的 local（param/for/comprehension）
        一律 unknown，不借用外层同名 class/变量。"""
        key: object | None = scope_key
        seen: set[object] = set()
        while key is not None and key not in seen:
            seen.add(key)
            kind = key[0]
            if kind in ("f", "l"):
                if name in self._global_names.get(key, ()):
                    key = ("m", 0)
                    continue
                if name in self._nonlocal_names.get(key, ()):
                    target = self._nearest_local_scope(key, name)
                    if target is None:
                        return None
                    key = target
                    continue
                receiver = self._method_receivers.get(key)
                if receiver is not None and receiver[1] == name:
                    klass, _receiver_name, is_class = receiver
                    return f"class:{id(klass)}" if is_class else f"object:{id(klass)}:self"
                local_import = self._local_imports.get(key, {}).get(name)
                if local_import is not None:
                    category = self.imported.categories.get(name)
                    if category is not None:
                        return category
                category = self._class_at(key, name)
                if category is not None:
                    return category
                if name in self._scope_locals.get(key, ()):
                    return None
                key = self._parent_scope.get(key)
                continue
            if kind == "c":
                category = self._class_at(key, name)
                if category is not None:
                    return category
                local_import = self._local_imports.get(key, {}).get(name)
                if local_import is not None:
                    category = self.imported.categories.get(name)
                    if category is not None:
                        return category
                if name in self._scope_locals.get(key, ()):
                    return None
                key = self._parent_scope.get(key)
                continue
            if kind == "m":
                category = self.imported.categories.get(name)
                if category is not None:
                    return category
                return self._class_at(("m", 0), name)
            return None
        return None

    def _comprehension_shadows(self, expr: ast.expr, name: str) -> bool:
        """comprehension/lambda target 是独立 binding；不得隐式归一成外层来源。"""
        current = self.parents.get(id(expr))
        while current is not None:
            if isinstance(
                current, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
            ):
                for generator in current.generators:
                    if name in self._binding_names(generator.target):
                        return True
            if isinstance(
                current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
            ):
                return False
            current = self.parents.get(id(current))
        return False

    @staticmethod
    def _decorators(function: ast.AST) -> set[str]:
        names: set[str] = set()
        for decorator in function.decorator_list:
            if isinstance(decorator, ast.Name):
                names.add(decorator.id)
            elif isinstance(decorator, ast.Attribute):
                names.add(decorator.attr)
        return names

    def _build(self) -> None:
        tree = self.tree
        scope_nodes = [
            node
            for node in ast.walk(tree)
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
            )
        ]

        def own_key(node: ast.AST) -> object:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return ("f", id(node))
            if isinstance(node, ast.Lambda):
                return ("l", id(node))
            return ("c", id(node))

        for node in scope_nodes:
            key = own_key(node)
            self._parent_scope[key] = self._enclosing_scope_key(node)
            self._scope_locals[key] = self._collect_scope_locals(node)
            for item in self._own_scope_nodes(node):
                if isinstance(item, (ast.Global, ast.Nonlocal)):
                    target = (
                        self._global_names
                        if isinstance(item, ast.Global)
                        else self._nonlocal_names
                    )
                    target.setdefault(key, set()).update(item.names)
                elif isinstance(item, (ast.Import, ast.ImportFrom)):
                    for alias in item.names:
                        local = alias.asname or alias.name.split(".", 1)[0]
                        self._local_imports.setdefault(key, {})[local] = alias.name
        self._module_names = self._collect_scope_locals(tree)
        self._module_names |= {
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        for node in scope_nodes:
            if not isinstance(node, ast.ClassDef):
                continue
            for item in node.body:
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                positional = item.args.posonlyargs + item.args.args
                if not positional:
                    continue
                decorators = self._decorators(item)
                if "staticmethod" in decorators:
                    continue
                self._method_receivers[("f", id(item))] = (
                    node,
                    positional[0].arg,
                    "classmethod" in decorators,
                )
        for node in ast.walk(tree):
            for target, source in _provenance_pairs(node):
                path = _identity_path(target)
                if path is None:
                    continue
                root = path.split(".", 1)[0].split("[", 1)[0]
                self.bindings.setdefault(
                    (self._binding_scope_key(node, root), path), []
                ).append(source)
        for item in self.scope.inventory.scopes():
            scope_node = item.node
            if isinstance(scope_node, ast.Module):
                scope_key: object = ("m", 0)
            elif isinstance(scope_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope_key = ("f", id(scope_node))
            elif isinstance(scope_node, ast.ClassDef):
                scope_key = ("c", id(scope_node))
            else:
                continue
            self._inventory_scope_ids[scope_key] = item.scope_id
        # 可证 literal/canonical 只读数据迭代器产生的 for target Name binding：值 source
        # 进入 bindings，使 plain data 循环变量仍可作 receiver；未知 iterable 不进入，
        # 由 _scope_binding_unproven 把当前 binding 判为 unknown，旧 Assign 不再掩盖。
        for node in ast.walk(tree):
            if not isinstance(node, (ast.For, ast.AsyncFor)):
                continue
            for name, source in self._literal_for_sources(node):
                self.bindings.setdefault(
                    (self._binding_scope_key(node, name), name), []
                ).append(source)
        defined_functions = {
            (self._scope_key(node), node.name)
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            key = (self._scope_key(node), node.name)
            if key in self.classes:
                self.classes[key] = None
            else:
                self.classes[key] = node
        for key in list(self.classes):
            klass = self.classes[key]
            if klass is None:
                continue
            scope_key, name = key
            if (
                (scope_key, name) in self.bindings
                or (scope_key, name) in defined_functions
                or (scope_key == ("m", 0) and name in self.imported.imports)
            ):
                self.classes[key] = None
        for klass in self._classes_by_id.values():
            for member in klass.body:
                if isinstance(member, ast.Assign):
                    for target in member.targets:
                        if isinstance(target, ast.Name):
                            self.class_fields.setdefault((id(klass), target.id), []).append(
                                (klass, member.value)
                            )
                elif (
                    isinstance(member, ast.AnnAssign)
                    and member.value is not None
                    and isinstance(member.target, ast.Name)
                ):
                    self.class_fields.setdefault((id(klass), member.target.id), []).append(
                        (klass, member.value)
                    )
                elif isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self._index_method_fields(klass, member)
        # lvalue/field-write coverage：module/function/method/nested closure 的
        # object field 写都按真实 receiver 对象身份归入同一 class field source。
        self._index_object_field_writes()
        # review-162：字段容器 in-place mutation 读取时不能回落到 class body/ctor
        # 初值；新增内容并集，删除/重排整体 fail closed。
        self._index_field_container_mutations()

    def _method_assigned_fields(
        self, method: ast.FunctionDef | ast.AsyncFunctionDef, receiver: str
    ) -> list[tuple[ast.Attribute, ast.expr]]:
        pairs: list[tuple[ast.Attribute, ast.expr]] = []
        for node in _provenance_own_nodes(method):
            if isinstance(node, ast.Assign):
                candidates = [(target, node.value) for target in node.targets]
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                candidates = [(node.target, node.value)]
            elif (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == "setattr"
                and len(node.value.args) == 3
                and isinstance(node.value.args[0], ast.Name)
                and node.value.args[0].id == receiver
                and isinstance(node.value.args[1], ast.Constant)
                and isinstance(node.value.args[1].value, str)
            ):
                candidates = [
                    (
                        ast.Attribute(
                            value=ast.Name(id=receiver, ctx=ast.Load()),
                            attr=str(node.value.args[1].value),
                            ctx=ast.Store(),
                        ),
                        node.value.args[2],
                    )
                ]
            else:
                continue
            for target, source in candidates:
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == receiver
                ):
                    pairs.append((target, source))
        return pairs

    def _index_method_fields(
        self, klass: ast.ClassDef, method: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        positional = method.args.posonlyargs + method.args.args
        decorators = self._decorators(method)
        if not positional or "staticmethod" in decorators:
            return
        receiver = positional[0].arg
        if decorators - {"classmethod", "staticmethod"}:
            # property/descriptor/任意装饰器改变 attribute 语义：method 名与被赋值
            # 字段都按 unknown field 处理，不能当 data attribute 授权。
            self._decorated_fields.add((id(klass), method.name))
            for target, _source in self._method_assigned_fields(method, receiver):
                self._decorated_fields.add((id(klass), target.attr))
            return
        bucket = self.class_fields if "classmethod" in decorators else self.instance_fields
        for target, source in self._method_assigned_fields(method, receiver):
            bucket.setdefault((id(klass), target.attr), []).append((method, source))

    # -- value source resolution --------------------------------------------
    # -- lvalue/field-write provenance -------------------------------------
    def _nearest_scope_owner(self, node: ast.AST):
        """写语句的最近 lexical owner：Function/Class body，模块级返回 None。"""
        current = self.parents.get(id(node))
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return current
            if isinstance(current, ast.ClassDef):
                return current
            current = self.parents.get(id(current))
        return None

    def _nearest_method_owner(self, node: ast.AST, raw: int) -> ast.FunctionDef | None:
        """写语句外层最近的、属于该类的方法（ctor 内 nested closure 归源用）。"""
        klass = self._classes_by_id.get(raw)
        if klass is None:
            return None
        current = self.parents.get(id(node))
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                receiver = self._method_receivers.get(("f", id(current)))
                if receiver is not None and receiver[0] is klass:
                    return current
            current = self.parents.get(id(current))
        return None

    @staticmethod
    def _unpack_write_pairs(
        target: ast.expr, source: ast.expr | None
    ) -> list[tuple[ast.expr, ast.expr | None]]:
        """tuple/list 解包目标与实际来源按位置配对；starred/形状不符按 unknown。"""
        if isinstance(target, ast.Starred):
            target = target.value
        if isinstance(target, (ast.Tuple, ast.List)):
            pairs: list[tuple[ast.expr, ast.expr | None]] = []
            if (
                isinstance(source, (ast.Tuple, ast.List))
                and len(source.elts) == len(target.elts)
                and not any(isinstance(item, ast.Starred) for item in target.elts)
                and not any(isinstance(item, ast.Starred) for item in source.elts)
            ):
                for item_target, item_source in zip(
                    target.elts, source.elts, strict=True
                ):
                    pairs.extend(
                        _LocalObjectFacts._unpack_write_pairs(item_target, item_source)
                    )
                return pairs
            for item_target in target.elts:
                pairs.extend(_LocalObjectFacts._unpack_write_pairs(item_target, None))
            return pairs
        if isinstance(target, ast.Attribute):
            return [(target, source)]
        if isinstance(target, ast.Subscript):
            return [(target, source)]
        return []

    @staticmethod
    def _iterable_write_sources(
        target: ast.expr, iterable: ast.expr
    ) -> list[tuple[ast.expr, ast.expr | None]]:
        """for target 来源：literal 可枚举 iterable 逐元素归源，其它按 unknown。"""
        items: list[ast.expr] = []
        if isinstance(iterable, (ast.List, ast.Tuple, ast.Set)):
            items = [item for item in iterable.elts if not isinstance(item, ast.Starred)]
        elif isinstance(iterable, ast.Dict):
            dict_keys = _dict_iter_key_sources(iterable)
            if dict_keys is None:
                return _LocalObjectFacts._unpack_write_pairs(target, None)
            items = list(dict_keys)
        if not items:
            return _LocalObjectFacts._unpack_write_pairs(target, None)
        pairs: list[tuple[ast.expr, ast.expr | None]] = []
        for item in items:
            pairs.extend(_LocalObjectFacts._unpack_write_pairs(target, item))
        return pairs

    def _context_enter_source(self, context_expr: ast.expr, node: ast.AST):
        """with target 来源：只有可证 __enter__ return 才归源，否则 unknown。"""
        category = self._resolve_expr(
            context_expr, self._scope_key(node), None, 0
        )
        raw = self._class_raw(category) if isinstance(category, str) else None
        if raw is None or (
            not category.startswith(("object:", "class:"))  # type: ignore[union-attr]
        ):
            return None, None
        klass = self._classes_by_id.get(raw)
        if klass is None:
            return None, None
        for member in klass.body:
            if not (
                isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                and member.name == "__enter__"
            ):
                continue
            if self._decorators(member) - {"classmethod", "staticmethod"}:
                return None, None
            for item in _provenance_own_nodes(member):
                if isinstance(item, ast.Return) and item.value is not None:
                    return item.value, member
            return None, None
        return None, None

    def _helper_param_write_categories(
        self, receiver: ast.expr, node: ast.AST
    ) -> list[str] | None:
        """helper 形参承载的 receiver 写：按文件内真实 callsite 实参 source 归因。"""
        owner = self._nearest_scope_owner(node)
        if not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return None
        parameters = {
            argument.arg
            for argument in owner.args.posonlyargs
            + owner.args.args
            + owner.args.kwonlyargs
        }
        if owner.args.vararg is not None:
            parameters.add(owner.args.vararg.arg)
        if owner.args.kwarg is not None:
            parameters.add(owner.args.kwarg.arg)
        aliases = _helper_parameter_alias_roots(owner, parameters)
        if not any(
            isinstance(item, ast.Name)
            and (item.id in parameters or item.id in aliases)
            for item in ast.walk(receiver)
        ):
            return None
        categories: list[str] = []
        found = False
        for call in ast.walk(self.tree):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Name) and call.func.id == owner.name:
                skip_first = False
            elif isinstance(call.func, ast.Attribute) and call.func.attr == owner.name:
                skip_first = True
            else:
                continue
            mapping = _call_argument_bindings(owner, call, skip_first=skip_first)
            if mapping is None:
                return None
            sources = _bound_source_exprs(receiver, mapping, self.tree, aliases)
            if sources is None:
                return None
            for source in sources:
                category = self._resolve_expr(
                    source, self._scope_key(call), None, 0
                )
                if isinstance(category, str) and category.startswith(
                    ("object:", "class:")
                ):
                    categories.append(category)
            found = True
        if not found:
            return None
        return categories or None

    def _record_field_source(
        self,
        category: str,
        attr: str,
        source: ast.expr | None,
        node: ast.AST,
        *,
        owner: ast.AST | None = None,
        use_owner: bool = True,
    ) -> None:
        """把一次 field 写归入同一 class 的 field source（object/class 按 receiver 身份）。"""
        raw = self._class_raw(category)
        if raw is None:
            return
        klass = self._classes_by_id.get(raw)
        if klass is None or not self._nominal(klass):
            return
        entries: list[tuple[ast.AST | None, ast.expr | None]] = []
        if use_owner:
            resolved_owner = owner if owner is not None else self._nearest_scope_owner(node)
            entries.append((resolved_owner, source))
        elif owner is not None:
            entries.append((owner, source))
        method_owner = self._nearest_method_owner(node, raw)
        if method_owner is not None and method_owner is not owner:
            # nested closure 写优先带外层 method 的真实实参归因（更具体）；nested
            # scope 的 unknown 候选仍保留在 union 里，任一 uncertain 仍 fail closed。
            entries.insert(0, (method_owner, source))
        if not entries:
            entries.append((None, source))
        if category.startswith("class:") and owner is None and method_owner is None:
            self.class_fields.setdefault((raw, attr), []).extend(entries)
        else:
            self.instance_fields.setdefault((raw, attr), []).extend(entries)

    def _data_factory_receiver(
        self,
        expr: ast.expr,
        node: ast.AST,
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> bool:
        """receiver 是否仅可能为 hashlib 等 canonical data factory 结果（hash 对象）。
        这类对象由既有 provenance 视为 plain data factory；其 update/参数不属于容器
        新内容授权，保持 repo `digest.update(block)` 既有正向能力。"""
        if expr is None or depth > _MUTATOR_DATA_DEPTH:
            return False
        if seen is None:
            seen = set()
        marker = id(expr)
        if marker in seen:
            return False
        seen = seen | {marker}
        if isinstance(expr, ast.Name):
            values = self._field_mutation_alias_values(self._scope_key(node), expr.id)
            if not values or len(values) > _MUTATOR_ALIAS_BUDGET:
                return False
            return all(
                self._data_factory_receiver(value, node, depth + 1, seen)
                for value in values
            )
        if isinstance(expr, ast.Call):
            func = expr.func
            ctx = self._plain_context()
            if isinstance(func, ast.Name):
                factory = ctx.data_factory_locals.get(func.id)
                return factory is not None and factory[1] in _PROVENANCE_DATA_FACTORY_MEMBERS.get(
                    factory[0], frozenset()
                )
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                factory = ctx.data_factory_locals.get(func.value.id)
                return (
                    factory is not None
                    and factory[1] == ""
                    and func.attr
                    in _PROVENANCE_DATA_FACTORY_MEMBERS.get(factory[0], frozenset())
                )
        return False
    def _record_namespace_write(
        self, target: ast.Subscript, source: ast.expr | None, node: ast.AST
    ) -> bool:
        """vars(obj)/obj.__dict__ 是 same-object live namespace：literal key 写归入 field。"""
        namespace = target.value
        if isinstance(namespace, ast.Call) and isinstance(namespace.func, ast.Name) and (
            namespace.func.id == "vars"
            and len(namespace.args) == 1
        ):
            base = namespace.args[0]
        elif isinstance(namespace, ast.Attribute) and namespace.attr == "__dict__":
            base = namespace.value
        else:
            return False
        category = self._resolve_expr(base, self._scope_key(node), None, 0)
        raw = self._class_raw(category) if isinstance(category, str) else None
        if raw is None or not isinstance(category, str) or not category.startswith(
            ("object:", "class:")
        ):
            return True
        key = target.slice
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            self._record_field_source(category, key.value, source, node)
        else:
            self._dynamic_object_classes.add(raw)
        return True

    def _record_namespace_update(
        self, call: ast.Call, node: ast.AST
    ) -> None:
        namespace = call.func.value
        if isinstance(namespace, ast.Call) and isinstance(namespace.func, ast.Name) and (
            namespace.func.id == "vars"
            and len(namespace.args) == 1
        ):
            base = namespace.args[0]
        elif isinstance(namespace, ast.Attribute) and namespace.attr == "__dict__":
            base = namespace.value
        else:
            return
        category = self._resolve_expr(base, self._scope_key(node), None, 0)
        raw = self._class_raw(category) if isinstance(category, str) else None
        if raw is None or not isinstance(category, str) or not category.startswith(
            ("object:", "class:")
        ):
            return
        literal: dict[str, ast.expr] = {}
        if call.args:
            if len(call.args) != 1 or not isinstance(call.args[0], ast.Dict):
                self._dynamic_object_classes.add(raw)
                return
            for key, value in zip(
                call.args[0].keys, call.args[0].values, strict=False
            ):
                if not (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and value is not None
                ):
                    self._dynamic_object_classes.add(raw)
                    return
                literal[key.value] = value
        for keyword in call.keywords:
            if keyword.arg is None:
                self._dynamic_object_classes.add(raw)
                return
            literal[keyword.arg] = keyword.value
        for key, value in literal.items():
            self._record_field_source(category, key, value, node)

    def _record_attribute_write(
        self, receiver: ast.expr, attr: str, source: ast.expr | None, node: ast.AST
    ) -> None:
        category = self._resolve_expr(receiver, self._scope_key(node), None, 0)
        if not (isinstance(category, str) and category.startswith(("object:", "class:"))):
            categories = self._helper_param_write_categories(receiver, node)
            if not categories:
                return
            for helper_category in categories:
                self._record_field_source(helper_category, attr, source, node)
            return
        if attr == "__dict__":
            raw = self._class_raw(category)
            if raw is None:
                return
            if isinstance(source, ast.Dict):
                for key, value in zip(source.keys, source.values, strict=False):
                    if (
                        isinstance(key, ast.Constant)
                        and isinstance(key.value, str)
                        and value is not None
                    ):
                        self._record_field_source(
                            category, key.value, value, node
                        )
                    else:
                        self._dynamic_object_classes.add(raw)
                return
            self._dynamic_object_classes.add(raw)
            return
        self._record_field_source(category, attr, source, node)

    def _aug_name_kind(
        self,
        expr: ast.expr | None,
        node: ast.AST,
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> str:
        """bounded 动态类型证据：Name/alias 绑定当前指向 mutable container / immutable
        scalar / unknown。只有明确的 mutable 或 unknown 才按就地改写处理；tuple/str/int
        等 immutable 合法 rebind 必须看 RHS 是否仍为 plain data。"""
        if expr is None or depth > _MUTATOR_DATA_DEPTH:
            return "unknown"
        if seen is None:
            seen = set()
        marker = id(expr)
        if marker in seen:
            return "unknown"
        seen = seen | {marker}
        if isinstance(expr, ast.Constant):
            return "immutable"
        if isinstance(expr, (ast.Tuple, ast.JoinedStr)):
            return "immutable"
        if isinstance(expr, (ast.List, ast.Dict, ast.Set)):
            return "mutable"
        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.DictComp)):
            return "mutable"
        if isinstance(expr, ast.Name):
            values = self._field_mutation_alias_values(self._scope_key(node), expr.id)
            if not values:
                return "unknown"
            kinds = [
                self._aug_name_kind(value, node, depth + 1, seen) for value in values
            ]
            if "mutable" in kinds:
                return "mutable"
            if all(kind == "immutable" for kind in kinds):
                return "immutable"
            return "unknown"
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            # canonical json loader 由唯一 canonical import event 证明；其它 builtin
            # 类型构造必须先经共享 BindingInventory 证明名字在真实 caller scope 未被
            # global/nonlocal/import/conditional/unknown 重绑，不能只看 func.id。
            ctx = self._plain_context()
            loader_kind = _json_loader_call_kind(ctx, expr.func, None)
            if loader_kind is not None:
                return (
                    "mutable"
                    if _json_loader_plain(expr, loader_kind, ctx, None, 0)
                    else "unknown"
                )
            if self._shadowed_in_lexical_scope(expr.func.id, expr):
                return "unknown"
            if expr.func.id in {"list", "dict", "set", "bytearray"}:
                return "mutable"
            if expr.func.id in {"frozenset", "tuple"}:
                return "immutable"
        return "unknown"

    def _record_name_augassign(
        self, target: ast.Name, source: ast.expr | None, node: ast.AugAssign
    ) -> None:
        """Name/alias/helper-local target 的增强赋值：就地 operator 会改写当前指向
        的对象。只对真实 binding 证据下结论；mutable/unknown 直接把 plain root 标 tainted
        （读侧不再回落旧 literal/plain:data），field alias 则 taint field；immutable
        scalar/tuple 且 RHS 为 plain data 的合法 rebind 保留。"""
        if self._field_mutation_receiver(target, node) is not None:
            category, attr, _nested = self._field_mutation_receiver(target, node)  # type: ignore[misc]
            self._taint_field_container(category, attr)
            return
        if self._mutation_receiver_copy(target, node):
            return
        values = self._field_mutation_alias_values(self._scope_key(node), target.id)
        if not values:
            return
        kind = self._aug_name_kind(target, node)
        if kind == "immutable" and self._mutator_receiver_data(source, node):
            return
        self._collect_plain_roots(target, node)

    def _record_target_write(
        self, target: ast.expr, source: ast.expr | None, node: ast.AST
    ) -> None:
        if isinstance(node, ast.AugAssign) and isinstance(target, ast.Name):
            self._record_name_augassign(target, source, node)
            return
        for item, item_source in self._unpack_write_pairs(target, source):
            if isinstance(item, ast.Attribute):
                self._record_attribute_write(item.value, item.attr, item_source, node)
            elif isinstance(item, ast.Subscript):
                if self._record_namespace_write(item, item_source, node):
                    continue
                if self._record_field_subscript_write(item, item_source, node):
                    continue
                self._record_plain_subscript_mutation(item)

    def _record_field_subscript_write(
        self, target: ast.Subscript, source: ast.expr | None, node: ast.AST
    ) -> bool:
        """review-167：直接 field 容器 subscript store/delete 进入真实 field source。

        - delete / slice / nested selector：整体 taint（unknown:field），旧 index 的
          class 字面量不能继续当 plain；
        - AugAssign：literal key 且 value 真实进入 field source union；未知/slice taint；
        - store：真实 source 表达式进入 field source union（imported/unknown source
          在 _field_value 解析为 unsafe 而 fail closed；literal/plain source 使 union
          与 class container 混合，读侧回落不再取旧 index 字面量）。
        只有 receiver 精确归属到唯一 caller-owned field 时才处理；ambiguous alias /
        foreign / getattr 等由 _function_identity_pollution default-deny 拒绝。
        """
        found = self._field_mutation_receiver(target.value, node)
        if found is None:
            return False
        category, attr, nested = found
        if nested:
            self._taint_field_container(category, attr)
            return True
        if isinstance(node, ast.Delete) or source is None:
            self._taint_field_container(category, attr)
            return True
        if isinstance(node, ast.AugAssign):
            if (
                isinstance(target.slice, ast.Constant)
                and isinstance(target.slice.value, (int, str))
                and not isinstance(target.slice.value, bool)
            ):
                self._record_field_source(category, attr, source, node)
            else:
                self._taint_field_container(category, attr)
            return True
        if isinstance(target.slice, ast.Slice):
            self._taint_field_container(category, attr)
            return True
        self._record_field_source(category, attr, source, node)
        return True

    def _record_plain_subscript_mutation(self, target: ast.Subscript) -> None:
        """review-167：plain 容器 subscript 写/删会改变元素身份/顺序。

        记录 receiver 背后的 plain 容器绑定/字面量 AST 根；读侧遇到该根直接
        unknown:field，不能继续回落旧 index 字面量（如 x[0]=pathlib 后的 x[0].Path）。
        copy 顶层写保持既有 copy 语义（selector 仍 unknown），不在此扩权。
        """
        receiver = target.value
        if self._mutation_receiver_copy(receiver, target):
            return
        if self._mutator_receiver_data(receiver, target):
            self._collect_plain_roots(receiver, target)

    def _index_object_field_writes(self) -> None:
        """全树 field 写事实：post-ctor/container alias/解包/for/with/closure/vars 写。"""
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Assign):
                for target, source in _provenance_pairs(node):
                    self._record_target_write(target, source, node)
            elif (
                isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr))
                and node.value is not None
            ):
                self._record_target_write(node.target, node.value, node)
            elif isinstance(node, ast.Delete):
                for target in node.targets:
                    self._record_target_write(target, None, node)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                for target, source in self._iterable_write_sources(
                    node.target, node.iter
                ):
                    self._record_target_write(target, source, node)

            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is None:
                        continue
                    enter_source, enter_owner = self._context_enter_source(
                        item.context_expr, node
                    )
                    for target, source in self._unpack_write_pairs(
                        item.optional_vars, enter_source
                    ):
                        if isinstance(target, ast.Attribute):
                            category = self._resolve_expr(
                                target.value, self._scope_key(node), None, 0
                            )
                            if isinstance(category, str) and category.startswith(
                                ("object:", "class:")
                            ):
                                self._record_field_source(
                                    category,
                                    target.attr,
                                    source,
                                    node,
                                    owner=enter_owner,
                                    use_owner=enter_owner is not None,
                                )
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                call = node.value
                if (
                    isinstance(call.func, ast.Name)
                    and call.func.id in _IMPORTED_SETATTR_LOCALS
                    and call.args
                ):
                    receiver = call.args[0]
                    category = self._resolve_expr(
                        receiver, self._scope_key(node), None, 0
                    )
                    if not (
                        isinstance(category, str)
                        and category.startswith(("object:", "class:"))
                    ):
                        categories = self._helper_param_write_categories(receiver, node)
                        if not categories:
                            continue
                        categories_iter = categories
                    else:
                        categories_iter = [category]
                    if (
                        call.func.id == "setattr"
                        and len(call.args) >= 2
                        and isinstance(call.args[1], ast.Constant)
                        and isinstance(call.args[1].value, str)
                        and len(call.args) == 3
                    ):
                        for helper_category in categories_iter:
                            self._record_field_source(
                                helper_category,
                                str(call.args[1].value),
                                call.args[2],
                                node,
                            )
                    else:
                        for helper_category in categories_iter:
                            raw = self._class_raw(helper_category)
                            if raw is not None:
                                self._dynamic_object_classes.add(raw)
                elif isinstance(call.func, ast.Attribute) and call.func.attr == "update":
                    self._record_namespace_update(call, node)

    # -- review-162: field container in-place mutations ----------------------
    def _field_mutation_alias_values(
        self, scope_key: object, name: str
    ) -> list[ast.expr] | None:
        """alias Name 的词法 binding 值（与 `_binding_value` 同一条真实作用域链）。

        Name alias 必须按 Python 真实作用域解析：local 遮蔽/rebind、global/nonlocal
        跳转都走 `_parent_scope`，不能只在当前 scope 查 bindings 后直接放弃（否则
        函数内引用 module alias 会被漏归因）。inner scope 已有同名 binding 时只认
        它；values 不唯一（rebind/conditional）返回 None，绝不回退外层同名 alias。"""
        key: object | None = scope_key
        seen: set[object] = set()
        while key is not None and key not in seen:
            seen.add(key)
            kind = key[0]
            if kind in ("f", "l"):
                if name in self._global_names.get(key, ()):
                    key = ("m", 0)
                    continue
                if name in self._nonlocal_names.get(key, ()):
                    target = self._nearest_local_scope(key, name)
                    if target is None:
                        return None
                    key = target
                    continue
                if self._scope_binding_unproven(key, name):
                    return None
                values = self.bindings.get((key, name))
                if values is not None:
                    return values
                if name in self._scope_locals.get(key, ()):
                    return None
                key = self._parent_scope.get(key)
                continue
            if kind == "c":
                if self._scope_binding_unproven(key, name):
                    return None
                values = self.bindings.get((key, name))
                if values is not None:
                    return values
                if name in self._scope_locals.get(key, ()):
                    return None
                key = self._parent_scope.get(key)
                continue
            if kind == "m":
                if self._scope_binding_unproven(key, name):
                    return None
                return self.bindings.get((key, name))
            return None
        return None

    def _field_mutation_receiver(
        self,
        receiver: ast.expr,
        node: ast.AST,
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> tuple[str, str, bool] | None:
        """in-place mutator field target: obj.field -> (category, field, nested).

        review-166 default-deny 归属：alias 的**每一个**可能绑定来源都必须精确解析到
        同一个 caller-owned field 才返回该 field；多来源/条件分支不唯一（h.rows 与
        literal/h.other 混合）、depth 预算截断、循环、getattr/IfExp/BoolOp/普通下标等
        非 field 表达式一律返回 None，由调用方 fail close（不再把“不唯一”当跳过）。
        append/extend/insert 的新增元素权限由 `_index_field_container_mutations` 按
        真实实参逐个归源/taint，不从共享 catalog 直接取得。"""
        if depth > 6:
            return None
        if seen is None:
            seen = set()
        marker = id(receiver)
        if marker in seen:
            return None
        seen = seen | {marker}
        if isinstance(receiver, ast.Subscript):
            nested = self._field_mutation_receiver(
                receiver.value, node, depth + 1, seen
            )
            if nested is None:
                return None
            category, attr, _nested = nested
            return category, attr, True
        if isinstance(receiver, ast.Attribute):
            category = self._resolve_expr(
                receiver.value, self._scope_key(node), None, 0
            )
            if isinstance(category, str) and category.startswith(
                ("object:", "class:")
            ):
                return category, receiver.attr, False
            nested = self._field_mutation_receiver(
                receiver.value, node, depth + 1, seen
            )
            if nested is None:
                return None
            category, attr, _nested = nested
            return category, attr, True
        if isinstance(receiver, ast.Name):
            values = self._field_mutation_alias_values(
                self._scope_key(node), receiver.id
            )
            if not values or len(values) > _MUTATOR_ALIAS_BUDGET:
                return None
            targets: list[tuple[str, str, bool]] = []
            for value in values:
                found = self._field_mutation_receiver(value, node, depth + 1, seen)
                if found is None:
                    return None
                targets.append(found)
            first = targets[0]
            if any(target != first for target in targets):
                return None
            return first
        return None

    @staticmethod
    def _field_mutation_added_values(
        method: str,
        args: list[ast.expr],
        keywords: list[ast.keyword],
    ) -> list[ast.expr] | None:
        """added-content sources for shared catalog kinds; None = taint 整个 field。

        只有共享 catalog 的调用 shape 明确（arity 精确、无 kwargs、无 Starred、extend
        的字面量容器无 Starred 元素）且实参 source 可逐个交给 field source union 时
        才返回；否则 fail close 为 None，由 caller taint，不从方法名直接授予元素权限。
        """
        if method not in _CONTAINER_ADD_CALL_METHODS:
            return None
        if keywords:
            return None
        if any(isinstance(argument, ast.Starred) for argument in args):
            return None
        if method == "insert":
            return [args[1]] if len(args) == 2 else None
        if method == "append":
            return [args[0]] if len(args) == 1 else None
        if len(args) != 1:
            return None
        argument = args[0]
        if not isinstance(argument, (ast.List, ast.Tuple, ast.Set)):
            return None
        if any(isinstance(item, ast.Starred) for item in argument.elts):
            return None
        return list(argument.elts)

    def _shadowed_in_lexical_scope(self, name: str, node: ast.AST) -> bool:
        """canonical builtin/复制构造名是否被当前或外层 binding 遮蔽。

        权威事实来自共享 BindingInventory：沿真实 Python lexical 链（function/
        lambda/comprehension 跳过 class body）检查每个 owner scope 的 binding/
        import/global/nonlocal/delete 事件，并检查可能重绑该名字的 globals/
        builtins/locals/vars/sys.modules mutation 或 shadowed setattr。不依赖
        `_module_names` 是否恰好收录函数内 `global` 赋值，也不把 scope 相关
        cache 跨 scope 共享。"""
        return _builtin_identity(self.scope).shadowed(name, node)

    def _pure_record_class(
        self, func: ast.expr, node: ast.AST
    ) -> ast.ClassDef | None:
        if not isinstance(func, ast.Name):
            return None
        category = self._resolve_expr(func, self._scope_key(node), None, 0)
        if not (isinstance(category, str) and category.startswith("class:")):
            return None
        klass = self._class_of(category)
        if klass is None:
            return None
        cached = self._pure_record_cache.get(id(klass))
        if cached is None:
            cached = _pure_record_definition(
                klass, self.scope.inventory, self.scope.imports
            )
            self._pure_record_cache[id(klass)] = cached
        return klass if cached else None

    def _lambda_local_names(self, node: ast.AST) -> set[str]:
        """mutator 节点所在 lambda 链的形参/局部 Store 名（含嵌套 lambda 闭包）。

        `_scope_key` 不把 Lambda 单独建模，运行期 lambda 形参/局部名可承载任意
        caller-owned 值；bounded 证明不把这种 receiver 借用同名 module/outer 绑定。"""
        names: set[str] = set()
        current: ast.AST | None = self.parents.get(id(node))
        while current is not None:
            if isinstance(current, ast.Lambda):
                arguments = current.args
                for argument in (
                    list(arguments.posonlyargs)
                    + list(arguments.args)
                    + list(arguments.kwonlyargs)
                ):
                    names.add(argument.arg)
                if arguments.vararg is not None:
                    names.add(arguments.vararg.arg)
                if arguments.kwarg is not None:
                    names.add(arguments.kwarg.arg)
                for item in self._own_scope_nodes(current):
                    if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
                        names.add(item.id)
            current = self.parents.get(id(current))
        return names

    def _receiver_uses_lambda_local(self, receiver: ast.expr, node: ast.AST) -> bool:
        local_names = self._lambda_local_names(node)
        if not local_names:
            return False
        return any(
            isinstance(item, ast.Name) and item.id in local_names
            for item in ast.walk(receiver)
        )

    def _literal_expr_values(
        self,
        expr: ast.expr,
        node: ast.AST,
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> list[ast.expr] | None:
        """有界解析容器字面量/选择器值（scope-aware）；非字面量返回 None。"""
        if expr is None or depth > _MUTATOR_DATA_DEPTH:
            return None
        if seen is None:
            seen = set()
        marker = id(expr)
        if marker in seen:
            return None
        seen = seen | {marker}
        if isinstance(expr, ast.Name):
            if self._receiver_uses_lambda_local(expr, node):
                return None
            if self._comprehension_shadows(expr, expr.id):
                return None
            values = self._field_mutation_alias_values(self._scope_key(node), expr.id)
            if not values or len(values) > _MUTATOR_ALIAS_BUDGET:
                return None
            result: list[ast.expr] = []
            for value in values:
                sub = self._literal_expr_values(value, node, depth + 1, seen)
                if sub is None:
                    return None
                result.extend(sub)
            return result
        if isinstance(expr, ast.Subscript):
            base_values = self._literal_expr_values(expr.value, node, depth + 1, seen)
            if base_values is None or isinstance(expr.slice, ast.Slice):
                return None
            if not isinstance(expr.slice, ast.Constant):
                return None
            result = []
            for base in base_values:
                selected = self._literal_element(base, expr.slice)
                if selected is None:
                    return None
                result.append(selected)
            return result
        if isinstance(expr, (ast.List, ast.Tuple, ast.Dict, ast.Set)):
            return [expr]
        return None

    @staticmethod
    def _literal_element(base: ast.expr, key: ast.expr) -> ast.expr | None:
        if not isinstance(key, ast.Constant):
            return None
        if isinstance(base, (ast.List, ast.Tuple)):
            value = key.value
            if (
                type(value) is int
                and not isinstance(value, bool)
                and 0 <= value < len(base.elts)
            ):
                return base.elts[value]
            return None
        if isinstance(base, ast.Dict):
            for item_key, item_value in zip(base.keys, base.values, strict=False):
                if (
                    isinstance(item_key, ast.Constant)
                    and item_key.value == key.value
                    and item_value is not None
                ):
                    return item_value
            return None
        return None

    def _literal_selected_plain(
        self,
        expr: ast.Subscript,
        node: ast.AST,
        depth: int,
        seen: set[int],
    ) -> bool:
        """partial dict 的 selector receiver：literal 路径选中的值必须为 data，
        或对全 data 的字面量容器做选择（缺 key 也仍保持 plain data 类型）。"""
        if isinstance(expr.slice, ast.Slice):
            return False
        if not (
            isinstance(expr.slice, ast.Constant)
            or self._mutator_receiver_data(expr.slice, node, depth + 1, seen)
        ):
            return False
        base_values = self._literal_expr_values(expr.value, node, depth + 1, seen)
        if base_values is None:
            return False
        for base in base_values:
            selected = self._literal_element(base, expr.slice)
            if selected is not None:
                if not self._mutator_receiver_data(selected, node, depth + 1, seen):
                    return False
                continue
            # key 不在字面量里：仅当整个 base 容器本身全 data 时才允许（选择结果
            # 只能是已有的 plain 值或运行期 KeyError；不会取出未证对象）。
            if not self._mutator_receiver_data(base, node, depth + 1, seen):
                return False
        return True

    def _collect_plain_roots(
        self,
        expr: ast.expr,
        node: ast.AST,
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> None:
        """记录 receiver 背后的 plain 容器绑定/字面量 AST 根，供读侧 fail-closed。"""
        if expr is None or depth > _MUTATOR_DATA_DEPTH:
            return
        if seen is None:
            seen = set()
        marker = id(expr)
        if marker in seen:
            return
        seen = seen | {marker}
        if isinstance(expr, ast.Name):
            values = self._field_mutation_alias_values(self._scope_key(node), expr.id)
            if values:
                for value in values:
                    self._collect_plain_roots(value, node, depth + 1, seen)
            else:
                self._tainted_plain_nodes.add(id(expr))
            return
        if isinstance(expr, (ast.Subscript, ast.Attribute)):
            self._collect_plain_roots(expr.value, node, depth + 1, seen)
            return
        self._tainted_plain_nodes.add(id(expr))

    def _helper_expr_data_with_params(
        self,
        expr: ast.expr,
        owner: ast.FunctionDef | ast.AsyncFunctionDef,
        anchor: ast.AST,
        params: set[str],
        aliases: dict[str, str],
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> bool:
        """helper content 表达式含形参时：形参 actual 已全为 data，容器内 selector
        读取仍为 data；Call/Attribute 等无法证明者 fail closed。"""
        if expr is None or depth > _MUTATOR_DATA_DEPTH:
            return False
        if seen is None:
            seen = set()
        marker = id(expr)
        if marker in seen:
            return False
        seen = seen | {marker}
        if isinstance(expr, ast.Name):
            return expr.id in params or expr.id in aliases
        if isinstance(expr, ast.Constant):
            return True
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return all(
                self._helper_expr_data_with_params(
                    item, owner, anchor, params, aliases, depth + 1, seen
                )
                for item in expr.elts
            )
        if isinstance(expr, ast.Dict):
            for key, value in zip(expr.keys, expr.values, strict=False):
                if value is None:
                    return False
                if key is not None and not self._helper_expr_data_with_params(
                    key, owner, anchor, params, aliases, depth + 1, seen
                ):
                    return False
                if not self._helper_expr_data_with_params(
                    value, owner, anchor, params, aliases, depth + 1, seen
                ):
                    return False
            return True
        if isinstance(expr, ast.Starred):
            return self._helper_expr_data_with_params(
                expr.value, owner, anchor, params, aliases, depth + 1, seen
            )
        if isinstance(expr, ast.JoinedStr):
            return all(
                self._helper_expr_data_with_params(
                    value, owner, anchor, params, aliases, depth + 1, seen
                )
                for value in expr.values
            )
        if isinstance(expr, ast.FormattedValue):
            return self._helper_expr_data_with_params(
                expr.value, owner, anchor, params, aliases, depth + 1, seen
            )
        if isinstance(expr, ast.IfExp):
            return self._helper_expr_data_with_params(
                expr.body, owner, anchor, params, aliases, depth + 1, seen
            ) and self._helper_expr_data_with_params(
                expr.orelse, owner, anchor, params, aliases, depth + 1, seen
            )
        if isinstance(expr, ast.BoolOp):
            return all(
                self._helper_expr_data_with_params(
                    value, owner, anchor, params, aliases, depth + 1, seen
                )
                for value in expr.values
            )
        if isinstance(expr, (ast.BinOp, ast.UnaryOp, ast.Compare)):
            return all(
                self._helper_expr_data_with_params(
                    child, owner, anchor, params, aliases, depth + 1, seen
                )
                for child in ast.iter_child_nodes(expr)
                if isinstance(child, ast.expr)
            )
        if isinstance(expr, ast.Subscript):
            if not self._helper_expr_data_with_params(
                expr.value, owner, anchor, params, aliases, depth + 1, seen
            ):
                return False
            slice_expr = expr.slice
            if isinstance(slice_expr, ast.Slice):
                return self._helper_expr_data_with_params(
                    slice_expr.lower, owner, anchor, params, aliases, depth + 1, seen
                ) if slice_expr.lower is not None else True
            return self._helper_expr_data_with_params(
                slice_expr, owner, anchor, params, aliases, depth + 1, seen
            )
        if isinstance(expr, ast.NamedExpr):
            return self._helper_expr_data_with_params(
                expr.value, owner, anchor, params, aliases, depth + 1, seen
            )
        return False
    # -- review-167: scope-aware copy / helper ownership ---------------------
    def _mutation_source_for_target(
        self, target: ast.Subscript
    ) -> tuple[bool, ast.expr | None]:
        """subscript store/delete/aug 的真实 source（Delete=None）；不可归属返回 False。"""
        parent = self.parents.get(id(target))
        if isinstance(parent, ast.Delete):
            return True, None
        if isinstance(parent, ast.Assign):
            return True, parent.value
        if isinstance(parent, ast.AnnAssign):
            return (parent.value is not None), parent.value
        if isinstance(parent, ast.AugAssign):
            return True, parent.value
        if isinstance(parent, ast.NamedExpr):
            return True, parent.value
        return False, None

    def _mutation_namespace_identity(
        self,
        expr: ast.expr,
        node: ast.AST,
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> bool:
        """scope-aware：表达式是否求值为 live namespace/module/function mapping。"""
        if expr is None or depth > _MUTATOR_DATA_DEPTH:
            return False
        if seen is None:
            seen = set()
        marker = id(expr)
        if marker in seen:
            return False
        seen = seen | {marker}
        if isinstance(expr, ast.Name):
            if self._receiver_uses_lambda_local(expr, node):
                return False
            if self._comprehension_shadows(expr, expr.id):
                return False
            values = self._field_mutation_alias_values(self._scope_key(node), expr.id)
            if values is not None and len(values) <= _MUTATOR_ALIAS_BUDGET:
                return all(
                    self._mutation_namespace_identity(value, node, depth + 1, seen)
                    for value in values
                )
            return expr.id in self._plain_context().identity_names
        if isinstance(expr, ast.Attribute):
            return expr.attr in _FUNCTION_IDENTITY_SLOTS or expr.attr == "__dict__"
        if isinstance(expr, ast.Subscript):
            return False
        if isinstance(expr, ast.Call):
            func = expr.func
            if not isinstance(func, ast.Name) or func.id not in {"globals", "locals", "vars"}:
                return False
            if self._shadowed_in_lexical_scope(func.id, expr):
                return False
            return not (
                func.id in {"globals", "locals"} and (expr.args or expr.keywords)
            )
        return False

    def _mutation_copy_expr(
        self,
        expr: ast.expr,
        node: ast.AST,
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> bool:
        """top-level copy 构造：dict(ns)/list(ns)/ns.copy()/{**ns}（scope-aware）。"""
        if expr is None or depth > _MUTATOR_DATA_DEPTH:
            return False
        if seen is None:
            seen = set()
        marker = id(expr)
        if marker in seen:
            return False
        seen = seen | {marker}
        if isinstance(expr, ast.Name):
            if self._receiver_uses_lambda_local(expr, node):
                return False
            if self._comprehension_shadows(expr, expr.id):
                return False
            values = self._field_mutation_alias_values(self._scope_key(node), expr.id)
            if not values or len(values) > _MUTATOR_ALIAS_BUDGET:
                return False
            return all(
                self._mutation_copy_expr(value, node, depth + 1, seen)
                for value in values
            )
        if isinstance(expr, ast.Call):
            func = expr.func
            if isinstance(func, ast.Name):
                if (
                    func.id not in _COPY_CONSTRUCTOR_NAMES
                    or self._shadowed_in_lexical_scope(func.id, expr)
                    or len(expr.args) != 1
                    or expr.keywords
                    or isinstance(expr.args[0], ast.Starred)
                ):
                    return False
                return self._mutation_namespace_identity(
                    expr.args[0], node, depth + 1, seen
                )
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "copy"
                and not expr.args
                and not expr.keywords
            ):
                return self._mutation_namespace_identity(
                    func.value, node, depth + 1, seen
                )
            return False
        if isinstance(expr, ast.Dict):
            return any(
                key is None
                and value is not None
                and self._mutation_namespace_identity(value, node, depth + 1, seen)
                for key, value in zip(expr.keys, expr.values, strict=False)
            )
        return False

    def _mutation_receiver_copy(self, receiver: ast.expr, node: ast.AST) -> bool:
        """顶层 copy receiver 授权；copy 的 selector 仍共享原值，必须 default-deny。"""
        if isinstance(receiver, ast.Name):
            if self._receiver_uses_lambda_local(receiver, node):
                return False
            if self._comprehension_shadows(receiver, receiver.id):
                return False
            values = self._field_mutation_alias_values(
                self._scope_key(node), receiver.id
            )
            if not values or len(values) > _MUTATOR_ALIAS_BUDGET:
                return False
            return all(self._mutation_copy_expr(value, node) for value in values)
        return self._mutation_copy_expr(receiver, node)

    def _lexical_helper_definition(
        self, name: str, node: ast.AST
    ) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
        """按真实 lexical binding 解析唯一的 file-local FunctionDef；不按名字猜。"""
        candidates = [
            item for item in self._functions_by_id.values() if item.name == name
        ]
        if len(candidates) != 1:
            return None
        helper = candidates[0]
        if name in self.scope.imports:
            return None
        helper_parent = self._scope_key(helper)
        key: object | None = self._scope_key(node)
        seen: set[object] = set()
        while key is not None and key not in seen:
            seen.add(key)
            kind = key[0]
            if kind in ("f", "l"):
                if name in self._global_names.get(key, ()):
                    key = ("m", 0)
                    continue
                if name in self._nonlocal_names.get(key, ()):
                    target = self._nearest_local_scope(key, name)
                    if target is None:
                        return None
                    key = target
                    continue
            if kind == "m":
                if helper_parent != ("m", 0):
                    return None
                if name in self.bindings.get((key, name), ()):
                    return None
                if name in self._local_imports.get(key, {}):
                    return None
                for stmt in self.tree.body:
                    if stmt is helper:
                        continue
                    if isinstance(
                        stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                    ) and stmt.name == name:
                        return None
                    if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                        targets = (
                            stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                        )
                        if any(
                            name in self._binding_names(target) for target in targets
                        ):
                            return None
                    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                        for alias in stmt.names:
                            local = alias.asname or alias.name.split(".", 1)[0]
                            if local == name:
                                return None
                return helper if name in self._module_names else None
            if kind == "f":
                if key == helper_parent:
                    if name in self.bindings.get((key, name), ()):
                        return None
                    if name in self._local_imports.get(key, {}):
                        return None
                    owner = self._functions_by_id.get(key[1])
                    if owner is not None:
                        arg_names = {
                            arg.arg
                            for arg in owner.args.posonlyargs
                            + owner.args.args
                            + owner.args.kwonlyargs
                        }
                        if name in arg_names:
                            return None
                    return helper
                if name in self.bindings.get((key, name), ()):
                    return None
                if name in self._local_imports.get(key, {}):
                    return None
                if name in self._scope_locals.get(key, ()):
                    return None
                key = self._parent_scope.get(key)
                continue
            if kind == "c":
                if name in self._scope_locals.get(key, ()):
                    return None
                key = self._parent_scope.get(key)
                continue
            return None
        return None

    def _expr_has_tainted_plain(
        self,
        expr: ast.expr | None,
        scope_key: object,
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> bool:
        """表达式是否引用被 subscript/mutator 改写的 plain 容器（含 alias/nested/selector）。
        """
        if expr is None:
            return False
        if depth > _MUTATOR_DATA_DEPTH:
            return True
        if seen is None:
            seen = set()
        marker = id(expr)
        if marker in seen:
            return False
        seen = seen | {marker}
        if id(expr) in self._tainted_plain_nodes:
            return True
        if isinstance(expr, ast.Name):
            values = self._field_mutation_alias_values(scope_key, expr.id)
            if values:
                return any(
                    self._expr_has_tainted_plain(value, scope_key, depth + 1, seen)
                    for value in values
                )
            return False
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            helper = self._lexical_helper_definition(expr.func.id, expr)
            if helper is not None and self._helper_return_tainted(
                helper, expr, depth + 1, seen
            ):
                return True
        return any(
            self._expr_has_tainted_plain(child, scope_key, depth + 1, seen)
            for child in ast.iter_child_nodes(expr)
            if isinstance(child, ast.expr)
        )

    def _helper_expr_tainted(
        self,
        expr: ast.expr | None,
        helper: ast.FunctionDef | ast.AsyncFunctionDef,
        env: dict[str, ast.expr] | None,
        call_scope: object,
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> bool:
        if expr is None:
            return False
        if depth > _MUTATOR_DATA_DEPTH:
            return True
        if seen is None:
            seen = set()
        if id(expr) in self._tainted_plain_nodes:
            return True
        if isinstance(expr, ast.Name):
            if env is not None and expr.id in env:
                return self._expr_has_tainted_plain(
                    env[expr.id], call_scope, depth + 1, seen
                )
            values = self._field_mutation_alias_values(("f", id(helper)), expr.id)
            if values is not None:
                return self._expr_has_tainted_plain(
                    expr, ("f", id(helper)), depth + 1, seen
                )
            nested = [
                item
                for item in ast.walk(helper)
                if item is not helper
                and isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and item.name == expr.id
            ]
            if nested:
                for item in nested:
                    for own in _provenance_own_nodes(item):
                        if self._expr_has_tainted_plain(
                            own, ("f", id(item)), depth + 1, seen
                        ):
                            return True
                return False
            return self._expr_has_tainted_plain(
                expr, ("f", id(helper)), depth + 1, seen
            )
        marker = id(expr)
        if marker in seen:
            return False
        seen = seen | {marker}
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            inner = self._lexical_helper_definition(expr.func.id, expr)
            if inner is not None and self._helper_return_tainted(
                inner, expr, depth + 1, seen
            ):
                return True
        return any(
            self._helper_expr_tainted(
                child, helper, env, call_scope, depth + 1, seen
            )
            for child in ast.iter_child_nodes(expr)
            if isinstance(child, ast.expr)
        )

    def _helper_return_tainted(
        self,
        helper: ast.FunctionDef | ast.AsyncFunctionDef,
        call: ast.Call,
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> bool:
        """helper local/param 容器被 subscript/mutator 改写后，return/selector 是否
        仍引用 tainted plain 根；是则不得再当 plain data（bounded Unsupported）。"""
        if call is None:
            return False
        if depth > _MUTATOR_DATA_DEPTH:
            return True
        if seen is None:
            seen = set()
        mapping = _call_argument_bindings(helper, call)
        call_scope = self._scope_key(call)
        for node in _provenance_own_nodes(helper):
            if not isinstance(node, ast.Return) or node.value is None:
                continue
            if self._helper_expr_tainted(
                node.value, helper, mapping, call_scope, depth + 1, seen
            ):
                return True
        return False
    def _helper_return_data(
        self,
        expr: ast.expr,
        helper: ast.FunctionDef | ast.AsyncFunctionDef,
        env: dict[str, ast.expr],
        call_node: ast.AST,
        anchor: ast.AST,
        depth: int,
        seen: set[int],
    ) -> bool:
        """helper return 在 helper lexical scope + 形参 env 上的 plain data 证明。"""
        if expr is None or depth > _MUTATOR_DATA_DEPTH:
            return False
        if self._expr_has_tainted_plain(expr, ("f", id(helper))):
            return False
        marker = id(expr)
        if marker in seen:
            return False
        seen = seen | {marker}
        if isinstance(expr, ast.Constant):
            return True
        if isinstance(expr, ast.Name):
            if expr.id in env:
                if self._expr_has_tainted_plain(
                    env[expr.id], self._scope_key(call_node)
                ):
                    return False
                return self._mutator_receiver_data(
                    env[expr.id], call_node, depth + 1, seen
                )
            values = self._field_mutation_alias_values(("f", id(helper)), expr.id)
            if not values or len(values) > _MUTATOR_ALIAS_BUDGET:
                return False
            return all(
                self._helper_return_data(
                    value, helper, env, call_node, anchor, depth + 1, seen
                )
                for value in values
            )
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return all(
                self._helper_return_data(
                    item, helper, env, call_node, anchor, depth + 1, seen
                )
                for item in expr.elts
            )
        if isinstance(expr, ast.Dict):
            for key, value in zip(expr.keys, expr.values, strict=False):
                if value is None:
                    return False
                if key is not None and not self._helper_return_data(
                    key, helper, env, call_node, anchor, depth + 1, seen
                ):
                    return False
                if not self._helper_return_data(
                    value, helper, env, call_node, anchor, depth + 1, seen
                ):
                    return False
            return True
        if isinstance(expr, ast.Starred):
            return self._helper_return_data(
                expr.value, helper, env, call_node, anchor, depth + 1, seen
            )
        if isinstance(expr, ast.JoinedStr):
            return all(
                self._helper_return_data(
                    value, helper, env, call_node, anchor, depth + 1, seen
                )
                for value in expr.values
            )
        if isinstance(expr, ast.FormattedValue):
            return self._helper_return_data(
                expr.value, helper, env, call_node, anchor, depth + 1, seen
            )
        if isinstance(expr, ast.IfExp):
            return self._helper_return_data(
                expr.body, helper, env, call_node, anchor, depth + 1, seen
            ) and self._helper_return_data(
                expr.orelse, helper, env, call_node, anchor, depth + 1, seen
            )
        if isinstance(expr, ast.BoolOp):
            return all(
                self._helper_return_data(
                    value, helper, env, call_node, anchor, depth + 1, seen
                )
                for value in expr.values
            )
        if isinstance(expr, (ast.BinOp, ast.UnaryOp, ast.Compare)):
            return all(
                self._helper_return_data(
                    child, helper, env, call_node, anchor, depth + 1, seen
                )
                for child in ast.iter_child_nodes(expr)
                if isinstance(child, ast.expr)
            )
        if any(isinstance(item, ast.Name) and item.id in env for item in ast.walk(expr)):
            return False
        return self._mutator_receiver_data(expr, anchor, depth + 1, seen)

    def _local_helper_returns_data(
        self,
        helper: ast.FunctionDef | ast.AsyncFunctionDef,
        call: ast.Call,
        node: ast.AST,
        depth: int,
        seen: set[int],
    ) -> bool:
        """file-local helper 调用的返回值是否 caller-local plain data（scope-aware）。"""
        if helper.args.vararg is not None or helper.args.kwarg is not None:
            return False
        mapping = _call_argument_bindings(helper, call)
        if mapping is None:
            return False
        params = [
            argument.arg
            for argument in (
                helper.args.posonlyargs + helper.args.args + helper.args.kwonlyargs
            )
        ]
        env: dict[str, ast.expr] = {}
        for name in params:
            actual = mapping.get(name)
            if actual is None:
                return False
            if not self._mutator_receiver_data(actual, node, depth + 1, seen):
                return False
            env[name] = actual
        returns = [
            item
            for item in _provenance_own_nodes(helper)
            if isinstance(item, ast.Return)
        ]
        if not returns:
            return False
        for item in returns:
            if item.value is None:
                return False
            if not self._helper_return_data(
                item.value, helper, env, node, item, depth + 1, seen
            ):
                return False
        return True

    def _helper_scope_data(
        self,
        expr: ast.expr | None,
        owner: ast.FunctionDef | ast.AsyncFunctionDef,
        anchor: ast.AST,
        params: set[str],
        aliases: dict[str, str],
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> bool:
        """helper body 新增内容证明：形参读取按 caller actual 校验后视为 data，
        其它名字按 helper 自身 lexical scope 解析；不可归属 fail closed。"""
        if expr is None or depth > _MUTATOR_DATA_DEPTH:
            return False
        if self._expr_has_tainted_plain(expr, ("f", id(owner))):
            return False
        if seen is None:
            seen = set()
        if any(
            isinstance(item, ast.Name) and (item.id in params or item.id in aliases)
            for item in ast.walk(expr)
        ):
            return self._helper_expr_data_with_params(
                expr, owner, anchor, params, aliases, depth + 1, seen
            )
        marker = id(expr)
        if marker in seen:
            return False
        seen = seen | {marker}
        if isinstance(expr, ast.Name):
            if self._receiver_uses_lambda_local(expr, anchor):
                return False
            values = self._field_mutation_alias_values(("f", id(owner)), expr.id)
            if not values or len(values) > _MUTATOR_ALIAS_BUDGET:
                return False
            return all(
                self._helper_scope_data(
                    value, owner, anchor, params, aliases, depth + 1, seen
                )
                for value in values
            )
        if isinstance(expr, ast.Constant):
            return True
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return all(
                self._helper_scope_data(
                    item, owner, anchor, params, aliases, depth + 1, seen
                )
                for item in expr.elts
            )
        if isinstance(expr, ast.Dict):
            for key, value in zip(expr.keys, expr.values, strict=False):
                if value is None:
                    return False
                if key is not None and not self._helper_scope_data(
                    key, owner, anchor, params, aliases, depth + 1, seen
                ):
                    return False
                if not self._helper_scope_data(
                    value, owner, anchor, params, aliases, depth + 1, seen
                ):
                    return False
            return True
        if isinstance(expr, ast.Starred):
            return self._helper_scope_data(
                expr.value, owner, anchor, params, aliases, depth + 1, seen
            )
        if isinstance(expr, ast.JoinedStr):
            return all(
                self._helper_scope_data(
                    value, owner, anchor, params, aliases, depth + 1, seen
                )
                for value in expr.values
            )
        if isinstance(expr, ast.FormattedValue):
            return self._helper_scope_data(
                expr.value, owner, anchor, params, aliases, depth + 1, seen
            )
        if isinstance(expr, ast.IfExp):
            return self._helper_scope_data(
                expr.body, owner, anchor, params, aliases, depth + 1, seen
            ) and self._helper_scope_data(
                expr.orelse, owner, anchor, params, aliases, depth + 1, seen
            )
        if isinstance(expr, ast.BoolOp):
            return all(
                self._helper_scope_data(
                    value, owner, anchor, params, aliases, depth + 1, seen
                )
                for value in expr.values
            )
        if isinstance(expr, (ast.BinOp, ast.UnaryOp, ast.Compare)):
            return all(
                self._helper_scope_data(
                    child, owner, anchor, params, aliases, depth + 1, seen
                )
                for child in ast.iter_child_nodes(expr)
                if isinstance(child, ast.expr)
            )
        if isinstance(expr, (ast.Subscript, ast.Attribute, ast.Call, ast.NamedExpr)):
            if any(
                isinstance(item, ast.Name)
                and (item.id in params or item.id in aliases)
                for item in ast.walk(expr)
            ):
                return False
            return self._mutator_receiver_data(expr, anchor, depth + 1, seen)
        return False

    def _helper_alias_names(
        self, owner: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> dict[str, object]:
        """唯一简单别名 p = owner；用共享 BindingInventory 事件核验唯一绑定。

        For/with/walrus/comprehension/param/tuple/import/局部 shadow/rebind/global redirect
        都会产生额外或非 assign 的 binding event，导致 alias 不被接受（bounded fail close）。
        """
        aliases: dict[str, object] = {}
        for node in ast.walk(self.tree):
            target_node: ast.Name | None = None
            value_node: ast.expr | None = None
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                target_node, value_node = node.targets[0], node.value
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.value is not None
            ):
                target_node, value_node = node.target, node.value
            if target_node is None or value_node is None:
                continue
            if not (isinstance(value_node, ast.Name) and value_node.id == owner.name):
                continue
            alias_name = target_node.id
            if alias_name == owner.name:
                continue
            events = self.scope.inventory.bindings(alias_name)
            if len(events) != 1:
                continue
            event = events[0]
            if event.kind not in {"assign", "ann_assign"}:
                continue
            if not event.value_binding or not event.simple_target:
                continue
            if event.conditional or event.scope_id != event.syntactic_scope_id:
                continue
            if event.node is not node or event.site is not target_node:
                continue
            aliases[alias_name] = self._scope_key(node)
        return aliases

    def _alias_binds_at(
        self, alias: str, alias_scope: object, call: ast.Call
    ) -> bool:
        """alias 只在词法链逐层无 shadow 时可达；alias_scope 自身也先经 bindings 检查。"""
        key: object | None = self._scope_key(call)
        seen: set[object] = set()
        while key is not None and key not in seen:
            seen.add(key)
            if alias in self._bindings_for_scope_names(key):
                return key == alias_scope
            key = self._parent_scope.get(key)
        return False

    def _bindings_for_scope_names(self, key: object) -> set[str]:
        names = set(self._scope_locals.get(key, ()))
        names.update(self._local_imports.get(key, {}))
        names.update(name for (_k, name) in self.bindings if _k == key)
        return names

    def _direct_helper_calls(
        self, owner: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> list[tuple[ast.Call, dict[str, ast.expr]]] | None:
        calls: list[tuple[ast.Call, dict[str, ast.expr]]] = []
        aliases = self._helper_alias_names(owner)
        for call in ast.walk(self.tree):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Name) and call.func.id == owner.name:
                skip_first = False
            elif isinstance(call.func, ast.Name) and call.func.id in aliases:
                if not self._alias_binds_at(
                    call.func.id, aliases[call.func.id], call
                ):
                    continue
                skip_first = False
            elif isinstance(call.func, ast.Attribute) and call.func.attr == owner.name:
                skip_first = True
            else:
                continue
            mapping = _call_argument_bindings(owner, call, skip_first=skip_first)
            if mapping is None:
                return None
            calls.append((call, mapping))
        return calls

    def _helper_name_referenced(
        self, owner: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> bool:
        """helper 名字在 def 之外被读取/赋值/导入/重定义引用（可能间接调用）。"""
        for node in ast.walk(self.tree):
            if node is owner:
                continue
            if (
                isinstance(node, ast.Name)
                and node.id == owner.name
                and isinstance(node.ctx, ast.Load)
            ):
                return True
            if (
                isinstance(node, ast.Attribute)
                and node.attr == owner.name
                and isinstance(node.ctx, ast.Load)
            ):
                return True
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                if any(
                    isinstance(item, ast.Name) and item.id == owner.name
                    for target in targets
                    for item in ast.walk(target)
                ):
                    return True
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if (alias.asname or alias.name.split(".", 1)[0]) == owner.name:
                        return True
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == owner.name
                and node is not owner
            ):
                return True
        return False

    @staticmethod
    def _is_fresh_literal_expr(expr: ast.expr) -> bool:
        """真正的 fresh literal：只含常量/嵌套字面量容器；含 Name/Call/Attribute 不算不可达。"""
        if isinstance(expr, ast.Constant):
            return True
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return all(
                _LocalObjectFacts._is_fresh_literal_expr(item) for item in expr.elts
            )
        if isinstance(expr, ast.Dict):
            for key, value in zip(expr.keys, expr.values, strict=False):
                if key is None or value is None:
                    return False
                if not _LocalObjectFacts._is_fresh_literal_expr(key):
                    return False
                if not _LocalObjectFacts._is_fresh_literal_expr(value):
                    return False
            return True
        return False

    def _helper_unattributed_references(
        self, owner: ast.FunctionDef | ast.AsyncFunctionDef, aliases: dict[str, object]
    ) -> bool:
        """helper/alias 名字是否存在不能归因到直接 call 或已证 alias 的引用。

        For/with/walrus/comprehension/局部 shadow/rebind/作为参数传递/属性逃逸/重定义
        都会留在引用里，按 bounded Unsupported 拒绝，不猜 callee。"""
        accepted_aliases: set[int] = set()
        for node in ast.walk(self.tree):
            target_node: ast.Name | None = None
            value_node: ast.expr | None = None
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                target_node, value_node = node.targets[0], node.value
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.value is not None
            ):
                target_node, value_node = node.target, node.value
            if target_node is None or value_node is None:
                continue
            if not (isinstance(value_node, ast.Name) and value_node.id == owner.name):
                continue
            if (
                target_node.id in aliases
                and self._scope_key(node) == aliases[target_node.id]
            ):
                accepted_aliases.add(id(node))
        for node in ast.walk(self.tree):
            if node is owner:
                continue
            if isinstance(node, ast.Name) and node.id in aliases:
                alias_scope = aliases[node.id]
                parent = self.parents.get(id(node))
                if isinstance(node.ctx, ast.Load):
                    if (
                        isinstance(parent, ast.Call)
                        and parent.func is node
                        and self._alias_binds_at(node.id, alias_scope, node)
                    ):
                        continue
                    return True
                if isinstance(node.ctx, ast.Store):
                    if id(parent) in accepted_aliases and isinstance(
                        parent, (ast.Assign, ast.AnnAssign)
                    ):
                        allowed = (
                            isinstance(parent, ast.Assign)
                            and len(parent.targets) == 1
                            and parent.targets[0] is node
                        ) or (
                            isinstance(parent, ast.AnnAssign)
                            and parent.target is node
                        )
                        if allowed:
                            continue
                    return True
                return True
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".", 1)[0]
                    if local == owner.name or local in aliases:
                        return True
                continue
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name in aliases
                and node is not owner
            ):
                return True
            if isinstance(node, ast.Name) and node.id == owner.name:
                if isinstance(node.ctx, ast.Load):
                    parent = self.parents.get(id(node))
                    if isinstance(parent, ast.Call) and parent.func is node:
                        continue
                    if (
                        id(parent) in accepted_aliases
                        and isinstance(parent, (ast.Assign, ast.AnnAssign))
                        and parent.value is node
                    ):
                        continue
                    return True
                return True
            if (
                isinstance(node, ast.Attribute)
                and node.attr == owner.name
                and isinstance(node.ctx, ast.Load)
            ):
                parent = self.parents.get(id(node))
                if isinstance(parent, ast.Call) and parent.func is node:
                    continue
                return True
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if (alias.asname or alias.name.split(".", 1)[0]) == owner.name:
                        return True
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == owner.name
                and node is not owner
            ):
                return True
        return False

    def _helper_params_escape(
        self,
        owner: ast.FunctionDef | ast.AsyncFunctionDef,
        params: set[str],
        aliases: dict[str, str],
        target: ast.expr,
    ) -> bool:
        """bounded 可达性/逃逸：fresh 容器参数是否可能经 return/yield/raise/嵌套闭包/
        非参数对象写/外部 call 暴露给 caller。任何不确定形状返回 True（fail closed）。
        """
        scope_key = ("f", id(owner))
        own_nodes = list(_provenance_own_nodes(owner))
        local_names = set(self._scope_locals.get(scope_key, ()))
        globals_decl = set(self._global_names.get(scope_key, ()))
        nonlocals_decl = set(self._nonlocal_names.get(scope_key, ()))
        tainted = set(params) | set(aliases) | set(aliases.values())

        def mentions(expr: ast.expr | None) -> bool:
            return expr is not None and any(
                isinstance(item, ast.Name) and item.id in tainted
                for item in ast.walk(expr)
            )

        def root_name(expr: ast.expr) -> str | None:
            while isinstance(expr, (ast.Attribute, ast.Subscript)):
                expr = expr.value
            return expr.id if isinstance(expr, ast.Name) else None

        def target_escape(target_node: ast.expr) -> bool:
            if isinstance(target_node, ast.Name):
                if target_node.id in globals_decl or target_node.id in nonlocals_decl:
                    return True
                return target_node.id not in local_names
            if isinstance(target_node, ast.Starred):
                return target_escape(target_node.value)
            if isinstance(target_node, (ast.Tuple, ast.List)):
                return any(target_escape(item) for item in target_node.elts)
            if isinstance(target_node, ast.Attribute):
                # 任何 attribute 写都可能落到可观察对象/类 namespace（如 cache.__class__.x）
                return True
            if isinstance(target_node, ast.Subscript):
                root = root_name(target_node.value)
                return root is None or (root not in tainted and root not in local_names)
            return True

        # bounded fixpoint：给 helper 本地别名/容器传播 tainted 名
        changed = True
        budget = 8
        while changed and budget:
            budget -= 1
            changed = False
            for node in own_nodes:
                targets: list[ast.expr] = []
                value: ast.expr | None = None
                if isinstance(node, ast.Assign):
                    targets, value = list(node.targets), node.value
                elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                    if isinstance(node, ast.AnnAssign) and node.value is None:
                        continue
                    targets, value = [node.target], node.value
                elif isinstance(node, (ast.For, ast.AsyncFor)):
                    targets, value = [node.target], node.iter
                elif isinstance(node, (ast.With, ast.AsyncWith)):
                    for item in node.items:
                        if item.optional_vars is None or not mentions(item.context_expr):
                            continue
                        for name in self._binding_names(item.optional_vars):
                            if (
                                name in local_names
                                and name not in globals_decl
                                and name not in nonlocals_decl
                                and name not in tainted
                            ):
                                tainted.add(name)
                                changed = True
                    continue
                else:
                    continue
                if not mentions(value):
                    continue
                for item_target in targets:
                    root = root_name(item_target)
                    if isinstance(item_target, ast.Name):
                        candidates = [item_target.id]
                    elif isinstance(item_target, (ast.Tuple, ast.List)):
                        candidates = list(self._binding_names(item_target))
                    elif isinstance(item_target, (ast.Attribute, ast.Subscript)) and root is not None:
                        candidates = [root]
                    else:
                        candidates = []
                    for name in candidates:
                        if (
                            name in local_names
                            and name not in globals_decl
                            and name not in nonlocals_decl
                            and name not in tainted
                        ):
                            tainted.add(name)
                            changed = True

        for node in own_nodes:
            if isinstance(node, ast.Return):
                if mentions(node.value):
                    return True
                continue
            if isinstance(node, ast.Yield):
                if mentions(node.value):
                    return True
                continue
            if isinstance(node, ast.YieldFrom):
                if mentions(node.value):
                    return True
                continue
            if isinstance(node, ast.Raise):
                if mentions(node.exc) or mentions(node.cause):
                    return True
                continue
            if isinstance(node, ast.Call):
                if node is target:
                    continue
                if (
                    mentions(node.func)
                    or any(mentions(argument) for argument in node.args)
                    or any(mentions(keyword.value) for keyword in node.keywords)
                ):
                    return True
                continue
            if isinstance(node, ast.Delete):
                for item_target in node.targets:
                    if isinstance(item_target, (ast.Attribute, ast.Subscript)) and target_escape(
                        item_target
                    ):
                        return True
                continue
            targets = []
            value = None
            if isinstance(node, ast.Assign):
                targets, value = list(node.targets), node.value
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                if isinstance(node, ast.AnnAssign) and node.value is None:
                    continue
                targets, value = [node.target], node.value
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                targets, value = [node.target], node.iter
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if (
                        item.optional_vars is not None
                        and mentions(item.context_expr)
                        and target_escape(item.optional_vars)
                    ):
                        return True
                continue
            else:
                continue
            if value is not None and mentions(value) and any(
                target_escape(item_target) for item_target in targets
            ):
                return True
        # 嵌套函数/lambda/class 捕获 tainted 名 → 潜在 closure 逃逸（bounded fail close）
        for node in ast.walk(owner):
            if node is owner:
                continue
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
            ) and any(
                    isinstance(item, ast.Name) and item.id in tainted
                    for item in ast.walk(node)
            ):
                return True
        return False

    def _helper_mutation_authorized(
        self,
        owner: ast.FunctionDef | ast.AsyncFunctionDef,
        target: ast.expr,
    ) -> tuple[bool, str]:
        """helper 形参 receiver 的 subscript/mutator 授权。

        真实 caller-local detached plain data + helper body 新内容 data 才允许；field/foreign/
        module/class/copy/namespace actual、多来源/间接调用或不可归属 callsite 一律 fail close。"""
        if self.scope.functions.get(owner.name) is not owner:
            return False, "helper definition is not unique/attributable"
        alias_map = self._helper_alias_names(owner)
        calls = self._direct_helper_calls(owner)
        if calls is None:
            return False, "call shape is not attributable (starred/unknown **)"
        if self._helper_unattributed_references(owner, alias_map):
            return (
                False,
                "helper has indirect/unattributed references "
                "(For/with/walrus/comprehension/shadow/rebind; bounded Unsupported)",
            )
        if not calls:
            return True, ""
        if owner.args.vararg is not None:
            return False, "helper has vararg; actuals are not attributable"
        params = [
            argument.arg
            for argument in (
                owner.args.posonlyargs + owner.args.args + owner.args.kwonlyargs
            )
        ]
        if owner.args.kwarg is not None:
            params.append(owner.args.kwarg.arg)
        full_params = set(params)
        aliases = _helper_parameter_alias_roots(owner, full_params)
        method_receiver = self._method_receivers.get(("f", id(owner)))
        for call, mapping in calls:
            for name in params:
                actual = mapping.get(name)
                if actual is None:
                    if method_receiver is not None and name == method_receiver[1]:
                        return (
                            False,
                            "method self/field receiver helper is conservative Unsupported",
                        )
                    return False, "actual parameter is missing/unattributable"
                if not self._mutator_receiver_data(actual, call):
                    return (
                        False,
                        "actual parameter is not proven caller-local plain data",
                    )
            content: list[tuple[ast.expr | None, str]] = []
            if isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute):
                content.extend((argument, "mutator argument") for argument in target.args)
                content.extend(
                    (keyword.value, "mutator keyword") for keyword in target.keywords
                )
            elif isinstance(target, ast.Subscript):
                if isinstance(target.slice, ast.Slice):
                    return False, "subscript slice write/delete is bounded Unsupported"
                content.append((target.slice, "subscript index"))
                attributable, source = self._mutation_source_for_target(target)
                if not attributable:
                    return False, "subscript target statement is not attributable"
                if source is not None:
                    content.append((source, "subscript source"))
            fresh_actuals = all(
                self._is_fresh_literal_expr(actual)
                for _call, mapping in calls
                for actual in mapping.values()
            )
            escapes = (
                False
                if not fresh_actuals
                else self._helper_params_escape(owner, full_params, aliases, target)
            )
            for expr, label in content:
                if self._helper_scope_data(
                    expr, owner, target, full_params, aliases
                ):
                    continue
                # fresh literal actual 仅在 bounded 证明 helper 不把参数容器/内容暴露给
                # caller（return/yield/raise/嵌套闭包/非参数对象写/外部 call 均逃逸）时，
                # 才允许本地 class/function/module 等 identity 值进入；否则 fail close。
                if fresh_actuals and _provenance_identity(expr, self._plain_context()):
                    if escapes:
                        return (
                            False,
                            "helper fresh actual container may escape via return/yield/"
                            "closure/global/other call; identity content blocked "
                            "(bounded Unsupported)",
                        )
                    continue
                return (
                    False,
                    f"new content is not proven plain data ({label})",
                )
        return True, ""

    def _helper_augassign_authorized(
        self,
        owner: ast.FunctionDef | ast.AsyncFunctionDef,
        node: ast.AugAssign,
    ) -> tuple[bool, str]:
        alias_map = self._helper_alias_names(owner)
        calls = self._direct_helper_calls(owner)
        if calls is None:
            return False, "call shape is not attributable (starred/unknown **)"
        if self._helper_unattributed_references(owner, alias_map):
            return (
                False,
                "helper has indirect/unattributed references "
                "(For/with/walrus/comprehension/shadow/rebind; bounded Unsupported)",
            )
        if not calls:
            return True, ""
        if owner.args.vararg is not None:
            return False, "helper has vararg; actuals are not attributable"
        params = [
            argument.arg
            for argument in (
                owner.args.posonlyargs + owner.args.args + owner.args.kwonlyargs
            )
        ]
        if owner.args.kwarg is not None:
            params.append(owner.args.kwarg.arg)
        full_params = set(params)
        aliases = _helper_parameter_alias_roots(owner, full_params)
        method_receiver = self._method_receivers.get(("f", id(owner)))
        target = node.target
        if isinstance(target, ast.Attribute) and any(
            isinstance(item, ast.Name)
            and (item.id in full_params or item.id in aliases)
            for item in ast.walk(target)
        ):
            return False, "attribute-field in-place helper is conservative Unsupported"
        for call, mapping in calls:
            for name in params:
                actual = mapping.get(name)
                if actual is None:
                    if method_receiver is not None and name == method_receiver[1]:
                        return (
                            False,
                            "method self/field receiver helper is conservative Unsupported",
                        )
                    return False, "actual parameter is missing/unattributable"
                if not self._mutator_receiver_data(actual, call):
                    return (
                        False,
                        "actual parameter is not proven caller-local plain data",
                    )
            if not self._helper_scope_data(
                node.value, owner, node, full_params, aliases
            ):
                return False, "in-place value is not proven plain data"
            if isinstance(target, ast.Subscript):
                if isinstance(target.slice, ast.Slice):
                    return False, "subscript slice in-place is bounded Unsupported"
                if any(
                    isinstance(item, ast.Name)
                    and (item.id in full_params or item.id in aliases)
                    for item in ast.walk(target.value)
                ) and not (
                    isinstance(target.value, ast.Name)
                    and (target.value.id in full_params or target.value.id in aliases)
                ):
                    return False, "nested helper subscript in-place is conservative Unsupported"
                if not self._helper_scope_data(
                    target.slice, owner, node, full_params, aliases
                ):
                    return False, "in-place subscript index is not proven plain data"
        return True, ""
    def _mutator_receiver_data(
        self,
        expr: ast.expr | None,
        node: ast.AST,
        depth: int = 0,
        seen: set[int] | None = None,
    ) -> bool:
        """mutator receiver 的 bounded detached/plain/copy 自有数据证明（allow 侧）。

        只在真实 lexical binding 上递归，scope-aware，不借用其它 scope 同名路径的
        plain/copy 结论：常量、容器/f-string 字面量、普通数据表达式、json.loads/已知
        data factory、canonical pure builtin/copy 构造（且未被 lexical shadow）、
        已验证 bounded pure record 构造、以及这些值的别名绑定。unknown/多来源、
        字段、getattr/helper/registry 等其它形状一律 False（fail close）；字段由
        `_field_mutation_receiver` + field source union 单独负责。"""
        if expr is None or depth > _MUTATOR_DATA_DEPTH:
            return False
        if seen is None:
            seen = set()
        marker = id(expr)
        if marker in seen:
            return False
        seen = seen | {marker}
        if isinstance(expr, ast.Constant):
            return True
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return all(
                self._mutator_receiver_data(item, node, depth + 1, seen)
                for item in expr.elts
            )
        if isinstance(expr, ast.Dict):
            for key, value in zip(expr.keys, expr.values, strict=False):
                if value is None:
                    return False
                if key is not None and not self._mutator_receiver_data(
                    key, node, depth + 1, seen
                ):
                    return False
                if not self._mutator_receiver_data(value, node, depth + 1, seen):
                    return False
            return True
        if isinstance(expr, ast.Starred):
            return self._mutator_receiver_data(expr.value, node, depth + 1, seen)
        if isinstance(expr, (ast.JoinedStr, ast.FormattedValue)):
            return True
        if isinstance(expr, ast.IfExp):
            return self._mutator_receiver_data(
                expr.body, node, depth + 1, seen
            ) and self._mutator_receiver_data(expr.orelse, node, depth + 1, seen)
        if isinstance(expr, ast.BoolOp):
            return all(
                self._mutator_receiver_data(value, node, depth + 1, seen)
                for value in expr.values
            )
        if isinstance(expr, (ast.BinOp, ast.UnaryOp, ast.Compare)):
            return all(
                self._mutator_receiver_data(child, node, depth + 1, seen)
                for child in ast.iter_child_nodes(expr)
                if isinstance(child, ast.expr)
            )
        if isinstance(expr, ast.NamedExpr):
            return self._mutator_receiver_data(expr.value, node, depth + 1, seen)
        if isinstance(
            expr, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
        ):
            for generator in expr.generators:
                if not self._mutator_receiver_data(
                    generator.iter, node, depth + 1, seen
                ):
                    return False
                if not all(
                    self._mutator_receiver_data(cond, node, depth + 1, seen)
                    for cond in generator.ifs
                ):
                    return False
            if isinstance(expr, ast.DictComp):
                return self._mutator_receiver_data(
                    expr.key, node, depth + 1, seen
                ) and self._mutator_receiver_data(expr.value, node, depth + 1, seen)
            return self._mutator_receiver_data(expr.elt, node, depth + 1, seen)
        if isinstance(expr, ast.Name):
            if self._receiver_uses_lambda_local(expr, node):
                return False
            if self._comprehension_shadows(expr, expr.id):
                return False
            values = self._field_mutation_alias_values(
                self._scope_key(node), expr.id
            )
            if not values or len(values) > _MUTATOR_ALIAS_BUDGET:
                return False
            return all(
                self._mutator_receiver_data(value, node, depth + 1, seen)
                for value in values
            )
        if isinstance(expr, ast.Subscript):
            if self._mutator_receiver_data(expr.value, node, depth + 1, seen):
                return True
            return self._literal_selected_plain(expr, node, depth + 1, seen)
        if isinstance(expr, ast.Call):
            func = expr.func
            ctx = self._plain_context()
            if isinstance(func, ast.Name):
                loader_kind = _json_loader_call_kind(ctx, func, None)
                if loader_kind is not None:
                    return _json_loader_plain(expr, loader_kind, ctx, None, depth + 1)
                factory = ctx.data_factory_locals.get(func.id)
                if factory is not None and factory[1] in (
                    _PROVENANCE_DATA_FACTORY_MEMBERS.get(factory[0], frozenset())
                ):
                    return all(
                        self._mutator_receiver_data(arg, node, depth + 1, seen)
                        for arg in expr.args
                    ) and all(
                        keyword.arg is not None
                        and self._mutator_receiver_data(
                            keyword.value, node, depth + 1, seen
                        )
                        for keyword in expr.keywords
                    )
                if func.id in _COPY_CONSTRUCTOR_NAMES or func.id in _PURE_BUILTIN_CALLS:
                    if self._shadowed_in_lexical_scope(func.id, expr):
                        return False
                    return all(
                        self._mutator_receiver_data(arg, node, depth + 1, seen)
                        for arg in expr.args
                    ) and all(
                        keyword.arg is not None
                        and self._mutator_receiver_data(
                            keyword.value, node, depth + 1, seen
                        )
                        for keyword in expr.keywords
                    )
                if self._pure_record_class(func, node) is not None:
                    if any(isinstance(arg, ast.Starred) for arg in expr.args):
                        return False
                    if any(keyword.arg is None for keyword in expr.keywords):
                        return False
                    return all(
                        _pure_record_value(arg) for arg in expr.args
                    ) and all(
                        keyword.arg is not None and _pure_record_value(keyword.value)
                        for keyword in expr.keywords
                    )
                helper = self._lexical_helper_definition(func.id, node)
                if helper is not None:
                    return self._local_helper_returns_data(
                        helper, expr, node, depth, seen
                    )
                return False
            if isinstance(func, ast.Attribute):
                if (
                    func.attr == "copy"
                    and not expr.args
                    and not expr.keywords
                ):
                    return self._mutator_receiver_data(
                        func.value, node, depth + 1, seen
                    )
                loader_kind = _json_loader_call_kind(ctx, func, None)
                if loader_kind is not None:
                    return _json_loader_plain(expr, loader_kind, ctx, None, depth + 1)
                factory = (
                    ctx.data_factory_locals.get(func.value.id)
                    if isinstance(func.value, ast.Name)
                    else None
                )
                if (
                    factory is not None
                    and factory[1] == ""
                    and func.attr
                    in _PROVENANCE_DATA_FACTORY_MEMBERS.get(factory[0], frozenset())
                ):
                    return all(
                        self._mutator_receiver_data(arg, node, depth + 1, seen)
                        for arg in expr.args
                    ) and all(
                        keyword.arg is not None
                        and self._mutator_receiver_data(
                            keyword.value, node, depth + 1, seen
                        )
                        for keyword in expr.keywords
                    )
                return False
            return False
        return False

    def _taint_field_container(self, category: str, attr: str) -> None:
        raw = self._class_raw(category)
        if raw is None:
            return
        self._precomputed_field_categories.setdefault((raw, attr), []).append(
            "unknown:field"
        )

    def _record_comprehension_targets(self, node: ast.AST) -> None:
        """Implicit comprehension target 的 STORE_ATTR/STORE_SUBSCR 归因。

        Comprehension scopes 来自共享 BindingInventory（`ast.comprehension` 不是
        `ast.For`）；只有显式 Attribute/Subscript target 才需要字段归因。
        """
        if not isinstance(
            node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
        ):
            return
        for generator in node.generators:
            if not any(
                isinstance(item, (ast.Attribute, ast.Subscript))
                for item in ast.walk(generator.target)
            ):
                continue
            for target, source in self._iterable_write_sources(
                generator.target, generator.iter
            ):
                self._record_target_write(target, source, node)

    def _index_field_container_mutations(self) -> None:
        """Consume shared BindingInventory mutation facts for field containers.

        Catalog is shared: `_MUTATING_METHODS` (append/extend/insert/remove/
        reverse/sort + existing mapping calls) and comprehension-scope target
        stores. readonly derives only content semantics: append/extend/insert
        added value exprs join the field source union; any dynamic/unproven fact,
        deeper shared container, remove/reverse/sort/pop/clear reorder or delete
        taints the whole field. pop() without index stays the shared bounded
        fact (no extra authorization here). """
        seen_comprehensions: set[int] = set()
        for mutation in self.scope.inventory.mutations():
            scope = self.scope.inventory.scope(mutation.scope_id)
            if scope.kind == "comprehension" and id(scope.node) not in seen_comprehensions:
                # implicit target store facts 与 comp body 的 mutator call 是同一
                # comprehension scope 的两类事实：target 每个 comp 只归因一次，
                # body call 继续按下面的 field-container 语义消费；不能因 comp
                # scope 直接 continue 而漏掉 direct Call method mutation。
                seen_comprehensions.add(id(scope.node))
                self._record_comprehension_targets(scope.node)
            if mutation.kind not in _MUTATING_METHODS:
                continue
            node = mutation.node
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            method = node.func.attr
            if method not in _MUTATING_METHODS:
                continue
            receiver: ast.expr = node.func.value
            args: list[ast.expr] = list(node.args)
            if (
                isinstance(receiver, ast.Name)
                and receiver.id in _LITERAL_CONTAINER_BUILTINS
            ):
                if not node.args:
                    continue
                receiver = node.args[0]
                args = list(node.args[1:])
            found = self._field_mutation_receiver(receiver, node)
            if found is None:
                # review-167：plain 容器 mutator call 改动元素/顺序后，读侧不得再回落旧字面量。
                if self._mutator_receiver_data(receiver, node) and not self._data_factory_receiver(
                    receiver, node
                ):
                    self._collect_plain_roots(receiver, node)
                continue
            category, attr, nested = found
            # shared fact 的 dynamic/unproven 描述 receiver namespace；caller-owned
            # field 容器按新增 value 的真实 source 归因（未知 value 自己就是 unknown）。
            added = (
                None
                if nested
                else self._field_mutation_added_values(
                    method, args, list(node.keywords)
                )
            )
            if added is None:
                self._taint_field_container(category, attr)
                continue
            for source in added:
                self._record_field_source(category, attr, source, node)

    def _plain_context(self) -> _ProvenanceContext:
        if self._pctx is None:
            self._pctx = _provenance_context(self.scope)
            self._pctx.scope = self.scope
            self._pctx.comp_target_facts = self
        return self._pctx

    def _class_descriptor_protocol(
        self, klass: ast.ClassDef, seen: set[int] | None = None
    ) -> bool:
        """类实例作为别的 class 字段值时，写该字段是否会触发 data descriptor
        __set__/__delete__（任意用户代码）。未知 base/metaclass/decorator 一律按
        可能安装 descriptor 协议处理；pure record 由调用方先证明后放行。"""
        cached = self._descriptor_protocol_cache.get(id(klass))
        if cached is not None:
            return cached
        if seen is None:
            seen = set()
        if id(klass) in seen:
            return True
        seen = seen | {id(klass)}
        result = bool(klass.keywords or klass.decorator_list)
        if not result:
            for member in klass.body:
                if (
                    isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and member.name in {"__set__", "__delete__"}
                ) or (
                    isinstance(member, ast.Assign)
                    and any(
                        isinstance(target, ast.Name)
                        and target.id in {"__set__", "__delete__"}
                        for target in member.targets
                    )
                ):
                    result = True
                    break
        if not result:
            for base in klass.bases:
                base_nodes = (
                    self._class_nodes_by_name.get(base.id, ())
                    if isinstance(base, ast.Name)
                    else ()
                )
                if len(base_nodes) != 1:
                    result = True
                    break
                if self._class_descriptor_protocol(base_nodes[0], seen):
                    result = True
                    break
        self._descriptor_protocol_cache[id(klass)] = result
        return result

    def _field_write_safe(
        self, value: ast.expr | None, owner_klass: ast.ClassDef
    ) -> bool:
        """class body 字段值是否可证非 data descriptor/property setter：只有已证
        plain 数据、pure record 实例或已证无 __set__/__delete__ 的本地类实例/类对象
        才允许覆盖写入；其余（未知 descriptor/property/imported 对象）fail close。"""
        if value is None:
            return True
        if _provenance_plain(value, self._plain_context()):
            return True
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
            candidates = self._class_nodes_by_name.get(value.func.id, ())
            if len(candidates) == 1:
                klass = candidates[0]
                if _pure_record_definition(
                    klass, self.scope.inventory, self.scope.imports
                ):
                    return True
                return not self._class_descriptor_protocol(klass)
            return False
        if isinstance(value, ast.Name):
            candidates = self._class_nodes_by_name.get(value.id, ())
            if len(candidates) == 1:
                klass = candidates[0]
                if klass.keywords or klass.bases or klass.decorator_list:
                    return False
                return not self._class_descriptor_protocol(klass)
            return False
        return False

    def _field_write_blocked(self, raw: int, attr: str) -> str | None:
        """对象/类 receiver 写 attr 前需要的真实可写字段来源检查。"""
        klass = self._classes_by_id.get(raw)
        if klass is None:
            return "receiver class is unresolved"
        if attr.startswith("__") and attr.endswith("__"):
            return f"dunder attribute {attr!r} is not a plain writable field"
        # 只阻止写入「类体里被装饰的方法/property」本身；_decorated_fields 还包含
        # property getter 内赋值的普通实例字段（如 self._sqlite），那些是普通字段写，
        # 不能因读侧按 unknown 处理就一并禁止写入（Reader sqlite 等保持 proven）。
        if any(
            isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
            and member.name == attr
            and bool(self._decorators(member) - {"classmethod", "staticmethod"})
            for member in klass.body
        ):
            return f"attribute {attr!r} is a decorated method/property/descriptor"
        if attr in self._dynamic_fields or raw in self._dynamic_object_classes:
            return f"attribute {attr!r} has dynamic namespace write provenance"
        entries: list[ast.expr] = []
        for member in klass.body:
            if isinstance(member, ast.Assign):
                for target in member.targets:
                    if isinstance(target, ast.Name) and target.id == attr:
                        entries.append(member.value)
            elif (
                isinstance(member, ast.AnnAssign)
                and isinstance(member.target, ast.Name)
                and member.target.id == attr
                and member.value is not None
            ):
                entries.append(member.value)
        for value in entries:
            if not self._field_write_safe(value, klass):
                return (
                    f"attribute {attr!r} has non-plain/descriptor/unknown field "
                    "source; writing it may run descriptor/property side effects"
                )
        return None

    def write_target_violation(
        self, target: ast.expr, node: ast.AST
    ) -> str | None:
        """Attribute/Subscript store target 的 descriptor/可写字段来源检查。

        只约束 object/class receiver 的写入：class body 字段是 data descriptor/
        property/未知对象时写入会执行用户代码，必须 bounded Unsupported；ordinary
        plain 字段、undeclared instance 字段和 plain/container 下标写保持授权。"""
        if not isinstance(target, (ast.Attribute, ast.Subscript)):
            return None
        receiver = target.value
        category = self.category_of(receiver, node)
        if not (
            isinstance(category, str)
            and category.startswith(("object:", "class:"))
        ):
            return None
        raw = self._class_raw(category)
        if raw is None:
            return f"{ast.unparse(target)} (receiver class is unresolved)"
        if isinstance(target, ast.Attribute):
            blocked = self._field_write_blocked(raw, target.attr)
            if blocked is not None:
                return f"{ast.unparse(target)} ({blocked})"
            return None
        return (
            f"{ast.unparse(target)} (subscript write on object/class receiver may run "
            "custom __setitem__/__delitem__; must stay Unsupported)"
        )

    def attribute_write_violation(
        self, receiver: ast.expr, attr: str | None, node: ast.AST
    ) -> str | None:
        """reflective setattr/delattr 的字段来源检查（literal name 才可审）。"""
        category = self.category_of(receiver, node)
        if not (
            isinstance(category, str)
            and category.startswith(("object:", "class:"))
        ):
            return None
        if attr is None:
            return (
                "reflective attribute write with non-literal name: "
                f"{ast.unparse(receiver)}"
            )
        raw = self._class_raw(category)
        if raw is None:
            return f"{ast.unparse(receiver)}.{attr} (receiver class is unresolved)"
        blocked = self._field_write_blocked(raw, attr)
        if blocked is not None:
            return f"{ast.unparse(receiver)}.{attr} ({blocked})"
        return None

    def _object_write_authorized(
        self, target: ast.expr, category: str
    ) -> bool:
        raw = self._class_raw(category)
        if raw is None:
            return False
        klass = self._classes_by_id.get(raw)
        if klass is None or not self._nominal(klass):
            return False
        if isinstance(target, ast.Attribute):
            return self._field_write_blocked(raw, target.attr) is None
        return False

    def comp_target_receiver_authorized(
        self, target: ast.expr, node: ast.AST
    ) -> bool:
        """comprehension Attribute/Subscript target 的 positive 授权。

        receiver 必须是已证 plain/copy 数据（含被自身 subscript 写 taint 前的
        scope-local 数据根）或 caller-owned object/class/field；未知 receiver/
        imported member/alias/hidden namespace 一律 deny。
        """
        if not isinstance(target, (ast.Attribute, ast.Subscript)):
            return True
        marker = id(target)
        if marker in self._comp_target_auth_active:
            return False
        self._comp_target_auth_active.add(marker)
        try:
            receiver = target.value
            if self._receiver_uses_lambda_local(receiver, node):
                return False
            if self._mutation_receiver_copy(receiver, node):
                return True
            if self._mutator_receiver_data(receiver, node):
                return True
            category = self.category_of(receiver, node)
            if category is None or self.flagged(category):
                return False
            if category.startswith(("object:", "class:")):
                return self._object_write_authorized(target, category)
            return True
        finally:
            self._comp_target_auth_active.discard(marker)

    @staticmethod
    def _plain_env(env: dict[str, tuple[str, object]] | None) -> dict[str, ast.expr | None]:
        if not env:
            return {}
        plain: dict[str, ast.expr | None] = {}
        for name, (kind, payload) in env.items():
            plain[name] = payload if kind == "expr" else None
        return plain

    def _plain(self, expr: ast.expr | None, env: dict[str, tuple[str, object]] | None) -> bool:
        if expr is None:
            return False
        return _provenance_plain(expr, self._plain_context(), self._plain_env(env))

    def flagged(self, category: str) -> bool:
        """authority chain 上任何非 caller-owned/非已证 data 来源都必须拒绝。

        unknown:expr/field/container/object、unknown env/ns、unsupported ctor/return/
        reflection 全部 fail closed；仅 caller-owned object/class 与已证 plain/
        container/copy data 可以继续按 field/element 归因。
        """
        return not category.startswith(
            ("plain:", "container:", "object:", "class:", "copy:")
        )
    def category_of(self, expr: ast.expr, node: ast.AST) -> str | None:
        return self._value(expr, self._scope_key(node), None, 0)

    def _value(
        self,
        expr: ast.expr | None,
        scope_key: object,
        env: dict[str, tuple[str, object]] | None,
        depth: int,
        *,
        field: bool = False,
    ) -> str | None:
        if expr is None:
            return "unknown:field" if field else None
        if depth > 10:
            return "unknown:field" if field else "unknown:expr"
        category = self._resolve_expr(expr, scope_key, env, depth)
        if category is not None:
            return category
        if self._plain(expr, env):
            return "plain:data"
        return "unknown:field" if field else "unknown:expr"

    def _binding_value(
        self,
        scope_key: object,
        path: str,
        env: dict[str, tuple[str, object]] | None,
        depth: int,
    ) -> str | None:
        root = path.split(".", 1)[0].split("[", 1)[0]
        key: object | None = scope_key
        seen: set[object] = set()
        while key is not None and key not in seen:
            seen.add(key)
            kind = key[0]
            if kind in ("f", "l"):
                if root in self._global_names.get(key, ()):
                    key = ("m", 0)
                    continue
                if root in self._nonlocal_names.get(key, ()):
                    target = self._nearest_local_scope(key, root)
                    if target is None:
                        return None
                    key = target
                    continue
                if self._scope_binding_unproven(key, root):
                    return None
                found = self._binding_in(key, path, env, depth)
                if found is not None:
                    return found
                if root in self._scope_locals.get(key, ()):
                    return None
                key = self._parent_scope.get(key)
                continue
            if kind == "c":
                if self._scope_binding_unproven(key, root):
                    return None
                found = self._binding_in(key, path, env, depth)
                if found is not None:
                    return found
                if root in self._scope_locals.get(key, ()):
                    return None
                key = self._parent_scope.get(key)
                continue
            if kind == "m":
                if self._scope_binding_unproven(key, root):
                    return None
                return self._binding_in(key, path, env, depth)
            return None
        return None

    def _binding_in(
        self,
        key: object,
        path: str,
        env: dict[str, tuple[str, object]] | None,
        depth: int,
    ) -> str | None:
        values = self.bindings.get((key, path))
        if not values:
            return None
        return self._combine(
            [self._value(value, key, env, depth + 1) for value in values]
        )

    @staticmethod
    def _unsafe_category(category: str) -> bool:
        return not category.startswith(
            ("plain:", "container:", "copy:", "object:", "class:", _MIXED_DATA)
        )

    def _combine(self, categories: list[str | None]) -> str | None:
        """多来源 union：任一 imported/member/ns/unknown 即 unsafe（不能 first-wins）。"""
        present = [category for category in categories if category is not None]
        if not present:
            return None
        for category in present:
            if self._unsafe_category(category):
                return category
        first = present[0]
        if all(category == first for category in present):
            return first
        if all(
            category.startswith(("plain:", "container:", "copy:"))
            for category in present
        ):
            return _MIXED_DATA
        return "unknown:expr"

    def _tainted_plain_hit(
        self,
        expr: ast.expr,
        scope_key: object,
        env: dict[str, tuple[str, object]] | None,
        depth: int = 0,
    ) -> bool:
        """读侧：receiver 背后的 plain 容器已被改写过 → 不再把旧 index 字面量当 plain。"""
        if expr is None or depth > _MUTATOR_DATA_DEPTH:
            return False
        if id(expr) in self._tainted_plain_nodes:
            return True
        if isinstance(expr, (ast.Subscript, ast.Attribute)):
            return self._tainted_plain_hit(expr.value, scope_key, env, depth + 1)
        if isinstance(expr, ast.Name):
            if env is not None and expr.id in env:
                return False
            if self._comprehension_shadows(expr, expr.id):
                return False
            values = self._field_mutation_alias_values(scope_key, expr.id)
            if values:
                return any(self._tainted_plain_hit(value, scope_key, None, depth + 1) for value in values)
        return False

    def _resolve_expr(
        self,
        expr: ast.expr,
        scope_key: object,
        env: dict[str, tuple[str, object]] | None,
        depth: int,
    ) -> str | None:
        if self._tainted_plain_hit(expr, scope_key, env):
            return "unknown:field"
        if isinstance(expr, ast.Name):
            if env is not None and expr.id in env:
                kind, payload = env[expr.id]
                if kind == "expr":
                    assert isinstance(payload, ast.expr)
                    return self._value(payload, scope_key, None, depth + 1)
                if kind in {"object", "class"}:
                    return str(payload)
                return "unknown:env"
            if self._comprehension_shadows(expr, expr.id):
                return None
            bound = self._binding_value(scope_key, expr.id, env, depth)
            if bound is not None:
                return bound
            return self._lexical_name(scope_key, expr.id)
        if isinstance(expr, ast.Attribute):
            path = _identity_path(expr)
            if path is not None:
                bound = self._binding_value(scope_key, path, env, depth)
                if bound is not None:
                    return bound
            base = self._resolve_expr(expr.value, scope_key, env, depth + 1)
            if base is None:
                return None
            return self._attribute(base, expr.attr, depth + 1)
        if isinstance(expr, ast.Subscript):
            path = _identity_path(expr)
            if path is not None:
                bound = self._binding_value(scope_key, path, env, depth)
                if bound is not None:
                    return bound
            base = self._resolve_expr(expr.value, scope_key, env, depth + 1)
            if base is not None:
                return self._select(base, expr.slice, depth + 1)
            container = self.imported._container(expr.value)
            if container is not None:
                return self._element(container, expr.slice, {}, scope_key, depth + 1)
            return None
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Name):
                helper = self._lexical_helper_definition(expr.func.id, expr)
                if helper is not None and self._helper_return_tainted(helper, expr):
                    return "unknown:field"
            callee = self._resolve_expr(expr.func, scope_key, env, depth + 1)
            if callee is not None and callee.startswith("class:"):
                klass = self._class_of(callee)
                if klass is None or not self._nominal(klass):
                    return None
                category = f"object:{id(klass)}:{id(expr)}"
                self.objects[category] = (klass, expr)
                return category
            func = expr.func
            if isinstance(func, ast.Name):
                if (
                    func.id == "vars"
                    and len(expr.args) == 1
                    and not expr.keywords
                    and not self._shadowed_in_lexical_scope("vars", expr)
                ):
                    inner = self._resolve_expr(expr.args[0], scope_key, env, depth + 1)
                    return self.imported._namespace_of(inner)
                if (
                    func.id in _COPY_CONSTRUCTOR_NAMES
                    and len(expr.args) == 1
                    and not expr.keywords
                    and not self._shadowed_in_lexical_scope(func.id, expr)
                ):
                    return self.imported._copy_of(
                        self._resolve_expr(expr.args[0], scope_key, env, depth + 1)
                    )
                if (
                    func.id == "getattr"
                    and len(expr.args) >= 2
                    and not expr.keywords
                    and not self._shadowed_in_lexical_scope("getattr", expr)
                ):
                    base = self._resolve_expr(expr.args[0], scope_key, env, depth + 1)
                    slot = expr.args[1]
                    if (
                        isinstance(slot, ast.Constant)
                        and isinstance(slot.value, str)
                        and base is not None
                    ):
                        return self._attribute(base, slot.value, depth + 1)
                    return None
                return self.imported.helper_returns.get(func.id)
            if isinstance(func, ast.Attribute):
                base = self._resolve_expr(func.value, scope_key, env, depth + 1)
                if func.attr == "copy" and not expr.args and not expr.keywords:
                    return self.imported._copy_of(base)
                parsed = self.imported._split(base) if base is not None else None
                if parsed is not None:
                    kind, module, chain = parsed
                    if (
                        kind == "module"
                        and not chain
                        and func.attr in _PROVENANCE_DATA_FACTORY_MEMBERS.get(module, frozenset())
                    ):
                        return "plain:data"
                return None
            return None
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            category = f"container:{id(expr)}"
            self._containers[id(expr)] = (expr, dict(env or {}), scope_key)
            return category
        if isinstance(expr, ast.Constant):
            return "plain:data"
        if isinstance(expr, ast.Starred):
            return self._resolve_expr(expr.value, scope_key, env, depth + 1)
        if isinstance(expr, ast.IfExp):
            return self._combine(
                [
                    self._value(expr.body, scope_key, env, depth + 1),
                    self._value(expr.orelse, scope_key, env, depth + 1),
                ]
            )
        if isinstance(expr, ast.BoolOp):
            return self._combine(
                [self._value(item, scope_key, env, depth + 1) for item in expr.values]
            )
        if isinstance(expr, ast.NamedExpr):
            return self._resolve_expr(expr.value, scope_key, env, depth + 1)
        return None

    def _class_of(self, category: str) -> ast.ClassDef | None:
        try:
            raw = int(category.split(":")[1])
        except (IndexError, ValueError):
            return None
        return self._classes_by_id.get(raw)

    def _attribute(self, base: str, attr: str, depth: int) -> str | None:
        if base.startswith("plain:"):
            return "plain:data"
        if base.startswith("container:"):
            return "unknown:field"
        if base.startswith("object:"):
            return self._object_attribute(base, attr, depth)
        if base.startswith("class:"):
            return self._class_attribute(base, attr, depth)
        if base.startswith(("unknown:", "copy:")):
            return "unknown:field"
        return self.imported._attribute_of(base, attr)

    @staticmethod
    def _class_raw(category: str) -> int | None:
        try:
            return int(category.split(":")[1])
        except (IndexError, ValueError):
            return None

    def _object_attribute(self, category: str, attr: str, depth: int) -> str | None:
        raw = self._class_raw(category)
        klass = self._classes_by_id.get(raw)
        if klass is None or raw is None:
            return "unknown:field"
        if attr == "__class__":
            return f"class:{raw}"
        if (
            (raw, attr) in self._decorated_fields
            or attr in self._dynamic_fields
            or raw in self._dynamic_object_classes
        ):
            return "unknown:field"
        sources = list(self.instance_fields.get((raw, attr), [])) + list(
            self.class_fields.get((raw, attr), [])
        )
        precomputed = list(self._precomputed_field_categories.get((raw, attr), []))
        if not sources and not precomputed:
            return "unknown:field"
        categories = [
            self._field_value(klass, owner, source, depth + 1)
            for owner, source in sources
        ]
        categories.extend(precomputed)
        return self._combine_field(categories)

    def _class_attribute(self, category: str, attr: str, depth: int) -> str | None:
        raw = self._class_raw(category)
        klass = self._classes_by_id.get(raw)
        if klass is None or raw is None:
            return "unknown:field"
        if (
            (raw, attr) in self._decorated_fields
            or attr in self._dynamic_fields
            or raw in self._dynamic_object_classes
        ):
            return "unknown:field"
        sources = list(self.class_fields.get((raw, attr), []))
        precomputed = list(self._precomputed_field_categories.get((raw, attr), []))
        if not sources and not precomputed:
            return "unknown:field"
        categories = [
            self._field_value(klass, owner, source, depth + 1)
            for owner, source in sources
        ]
        categories.extend(precomputed)
        return self._combine_field(categories)

    def _combine_field(self, categories: list[str | None]) -> str | None:
        """字段来源取全部候选 union：任一 imported/member/ns/unknown 即 unsafe；
        plain/container/copy 只有在全部同源时才可作为稳定 data/selector 来源。"""
        present = [category for category in categories if category is not None]
        if not present:
            return "unknown:field"
        for category in present:
            if self._unsafe_category(category):
                return category
        first = present[0]
        if all(category == first for category in present):
            return first
        if all(
            category.startswith(("plain:", "container:", "copy:"))
            for category in present
        ):
            return _MIXED_DATA
        return "unknown:field"

    def _field_value(
        self,
        klass: ast.ClassDef,
        owner: ast.AST | None,
        source: ast.expr | None,
        depth: int,
    ) -> str | None:
        if depth > 14 or source is None:
            return "unknown:field"
        if owner is None or isinstance(owner, ast.Module):
            return self._value(source, ("m", 0), None, depth + 1, field=True)
        if isinstance(owner, ast.ClassDef):
            return self._value(source, ("c", id(owner)), None, depth + 1, field=True)
        if not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return "unknown:field"
        registered = self._method_receivers.get(("f", id(owner)))
        # owner 是某类真实方法（含 ctor/setup/__enter__）时按真实调用实参归因；
        # nested closure 的写同时带上外层 method owner 候选（union 保守）。
        envs = (
            self._method_envs(registered[0], owner) if registered is not None else []
        )
        if envs:
            categories = [
                self._value(source, ("f", id(owner)), env, depth + 1, field=True)
                for env in envs
            ]
            return self._combine_field(categories)
        return self._value(source, ("f", id(owner)), None, depth + 1, field=True)

    def _method_envs(
        self,
        klass: ast.ClassDef,
        method: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> list[dict[str, tuple[str, object]]]:
        positional = method.args.posonlyargs + method.args.args
        if not positional:
            return []
        receiver = positional[0].arg
        decorators = self._decorators(method)
        if "staticmethod" in decorators:
            return []
        params = [argument.arg for argument in positional[1:]] + [
            argument.arg for argument in method.args.kwonlyargs
        ]
        base_env: dict[str, tuple[str, object]] = {}
        if "classmethod" in decorators:
            base_env[receiver] = ("class", f"class:{id(klass)}")
            calls = [
                call
                for call in ast.walk(self.tree)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == method.name
                and self._call_callee_matches(call.func.value, klass)
            ]
        elif method.name == "__init__":
            base_env[receiver] = ("object", f"object:{id(klass)}:self")
            calls = [
                call
                for call in ast.walk(self.tree)
                if isinstance(call, ast.Call)
                and self._call_callee_matches(call.func, klass)
            ]
        else:
            base_env[receiver] = ("object", f"object:{id(klass)}:self")
            calls = [
                call
                for call in ast.walk(self.tree)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == method.name
                and self._call_receiver_matches(call.func.value, klass)
            ]
        if method.args.vararg is not None or method.args.kwarg is not None:
            env = dict(base_env)
            for name in params:
                env[name] = ("unknown", None)
            return [env]
        envs: list[dict[str, tuple[str, object]]] = []
        for call in calls:
            env = dict(base_env)
            mapping = _call_argument_bindings(method, call, skip_first=True)
            for name in params:
                actual = mapping.get(name) if mapping is not None else None
                env[name] = ("expr", actual) if actual is not None else ("unknown", None)
            envs.append(env)
        if not envs:
            env = dict(base_env)
            for name in params:
                env[name] = ("unknown", None)
            envs.append(env)
        return envs

    def _call_callee_matches(self, callee: ast.expr, klass: ast.ClassDef) -> bool:
        if not isinstance(callee, ast.Name):
            return False
        return self._class_identity_of(callee, klass)

    def _call_receiver_matches(self, receiver: ast.expr, klass: ast.ClassDef) -> bool:
        if not isinstance(
            receiver, (ast.Name, ast.Attribute, ast.Subscript, ast.Call)
        ):
            return False
        if id(receiver) in self._call_match_active:
            return False
        self._call_match_active.add(id(receiver))
        try:
            category = self._resolve_expr(
                receiver, self._scope_key(receiver), None, 0
            )
        finally:
            self._call_match_active.discard(id(receiver))
        return isinstance(category, str) and category.startswith(f"object:{id(klass)}:")

    def _class_identity_of(self, expr: ast.expr, klass: ast.ClassDef) -> bool:
        if id(expr) in self._call_match_active:
            return False
        self._call_match_active.add(id(expr))
        try:
            category = self._resolve_expr(expr, self._scope_key(expr), None, 0)
        finally:
            self._call_match_active.discard(id(expr))
        return category == f"class:{id(klass)}"

    def _select(self, base: str, key: ast.expr, depth: int) -> str | None:
        if base.startswith("container:"):
            try:
                raw = int(base.split(":", 1)[1])
            except ValueError:
                return "unknown:field"
            container = self._containers.get(raw)
            if container is None:
                return "unknown:field"
            element, env, scope_key = container
            return self._element(element, key, env, scope_key, depth + 1)
        if base.startswith("plain:"):
            return "plain:data"
        if base.startswith(("object:", "class:", "copy:", "unknown:")):
            return "unknown:field"
        category = self.imported._selection(base, key, depth + 1)
        if category is not None and category.startswith("unknown:"):
            return "unknown:field"
        return category

    def _element(
        self,
        container: ast.expr,
        key: ast.expr,
        env: dict[str, tuple[str, object]],
        scope_key: object,
        depth: int,
    ) -> str | None:
        if isinstance(container, ast.Dict):
            if isinstance(key, ast.Constant):
                for item_key, item_value in zip(container.keys, container.values, strict=False):
                    if (
                        isinstance(item_key, ast.Constant)
                        and item_key.value == key.value
                        and item_value is not None
                    ):
                        return self._value(item_value, scope_key, env, depth + 1, field=True)
            return "unknown:field"
        if isinstance(container, (ast.List, ast.Tuple)):
            if (
                isinstance(key, ast.Constant)
                and type(key.value) is int
                and 0 <= key.value < len(container.elts)
            ):
                return self._value(
                    container.elts[key.value], scope_key, env, depth + 1, field=True
                )
            return "unknown:field"
        return "unknown:field"

    def _nominal(self, klass: ast.ClassDef) -> bool:
        cached = self._nominal_cache.get(id(klass))
        if cached is not None:
            return cached
        nominal = True
        if klass.decorator_list or klass.keywords or klass.bases:
            nominal = False
        if nominal:
            blocked = {
                "__new__",
                "__getattribute__",
                "__getattr__",
                "__setattr__",
                "__delattr__",
                "__init_subclass__",
            }
            for member in klass.body:
                if (
                    isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and member.name in blocked
                ):
                    nominal = False
                    break
                if isinstance(member, (ast.Assign, ast.AnnAssign)):
                    targets = (
                        member.targets if isinstance(member, ast.Assign) else [member.target]
                    )
                    if member.value is not None and any(
                        isinstance(target, ast.Name) and target.id in blocked
                        for target in targets
                    ):
                        nominal = False
                        break
        if nominal:
            for key, value in self.classes.items():
                if value is klass:
                    if (key[0], key[1]) in self.bindings:
                        nominal = False
                    break
        self._nominal_cache[id(klass)] = nominal
        return nominal


def _module_type_namespace_write(tree: ast.Module, imports: dict[str, _Import]) -> bool:
    """types.ModuleType()/importlib.import_module() 得到的可变 namespace 被写入。

    这类对象只按“可变 module/namespace”身份跟踪：构造别名、__dict__/vars()
    别名以及它们的属性/下标写都必须 Unsupported；不把它降级成普通 dict 数据。
    """
    factories: set[str] = {
        local
        for local, entry in imports.items()
        if (entry.module == "types" and entry.name == "ModuleType")
        or (entry.module == "importlib" and entry.name == "import_module")
    }

    def _factory_call(expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Call):
            return False
        callee = expr.func
        if isinstance(callee, ast.Name):
            return callee.id in factories
        if not isinstance(callee, ast.Attribute):
            return False
        if not isinstance(callee.value, ast.Name):
            return False
        entry = imports.get(callee.value.id)
        if entry is None:
            return False
        return (entry.module, entry.name) in {
            ("types", None),
            ("importlib", None),
        } and callee.attr in {"ModuleType", "import_module"}

    module_aliases: set[str] = set()
    dict_aliases: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                targets, value = [node.target], node.value
            if value is None:
                continue
            created = _factory_call(value)
            namespace_dict = (
                isinstance(value, ast.Attribute)
                and value.attr == "__dict__"
                and isinstance(value.value, ast.Name)
                and value.value.id in module_aliases
            ) or (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id == "vars"
                and len(value.args) == 1
                and isinstance(value.args[0], ast.Name)
                and value.args[0].id in module_aliases
            )
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                if created and target.id not in module_aliases:
                    module_aliases.add(target.id)
                    changed = True
                if namespace_dict and target.id not in dict_aliases:
                    dict_aliases.add(target.id)
                    changed = True

    def _namespace_expr(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in module_aliases or expr.id in dict_aliases
        if isinstance(expr, ast.Attribute):
            if expr.attr == "__dict__":
                return _namespace_expr(expr.value)
            return False
        if isinstance(expr, ast.Call):
            if (
                isinstance(expr.func, ast.Name)
                and expr.func.id == "vars"
                and len(expr.args) == 1
            ):
                return _namespace_expr(expr.args[0])
            return _factory_call(expr)
        return False

    for node in ast.walk(tree):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        elif isinstance(node, ast.Delete):
            targets = list(node.targets)
        for target in targets:
            if isinstance(target, (ast.Subscript, ast.Attribute)) and _namespace_expr(
                target.value
            ):
                return True
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        if not (
            isinstance(callee, ast.Name)
            and callee.id in {"setattr", "delattr"}
        ):
            continue
        if node.args and _namespace_expr(node.args[0]):
            return True
    return False


def _tree_effect_preflight(scope: _Scope) -> list[str]:
    """入口级 effect/preflight：与 datetime/ISO 证明是否存在无关。

    unknown receiver Attribute call、foreign callee 收到 module/class/reader/connection
    资源实参、ModuleType/namespace dict write 必须在每个 proof 的入口失败，不能等
    ISO/date 证明顺带触发。分析范围内所有 call/statement 一视同仁；未被调用的
    file-local helper 若内部仍是 unknown effect 也按 Unsupported。
    """
    module_names = {entry.module.split(".", 1)[0] for entry in scope.imports.values()}
    rejections: list[str] = []
    if _native_patched_tree(
        scope.tree,
        scope.inventory,
        scope.imports,
        module_names,
        force_closure=True,
        cache=scope.native_cache,
    ):
        rejections.append(
            "tree contains unproven native effect/unknown callee (entry preflight, "
            "independent of datetime/ISO proof)"
        )
    if _module_type_namespace_write(scope.tree, scope.imports) or _sys_modules_mutated(scope):
        rejections.append(
            "tree writes a ModuleType/importlib namespace or sys.modules (entry preflight, "
            "independent of datetime/ISO proof)"
        )
    registry = _import_registry_pollution(scope)
    if registry is not None:
        rejections.append(
            f"{_IMPORT_REGISTRY_VIOLATION} ({registry}); runtime import may resolve a "
            "different module than the audited source (entry preflight, independent of "
            "datetime/ISO proof)"
        )
    identity = _function_identity_pollution(scope)
    if identity is not None:
        rejections.append(
            f"tree rewrites function identity ({identity}); runtime behavior is not the "
            "audited source body (entry preflight, independent of datetime/ISO proof)"
        )
    imported_member = _imported_object_member_write(scope)
    if imported_member is not None:
        rejections.append(
            f"{_IMPORTED_MEMBER_VIOLATION} ({imported_member}); runtime behavior may no "
            "longer be the audited imported module/member source (entry preflight, "
            "independent of datetime/ISO proof)"
        )
    return rejections


_CONTAINER_MUTATORS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "remove",
        "pop",
        "clear",
        "sort",
        "reverse",
        "update",
        "setdefault",
    }
)


def _container_literal(node: ast.expr) -> bool:
    return isinstance(node, (ast.List, ast.Tuple, ast.Dict, ast.Set))


def _param_mutated(scope: _Scope, helper: ast.FunctionDef, param: str) -> bool:
    for node in ast.walk(helper):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == param
            and node.func.attr in _CONTAINER_MUTATORS
        ):
            return True
        if (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == param
        ):
            return True
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == param
                ):
                    return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in scope.functions
        ):
            for argument in node.args:
                if isinstance(argument, ast.Name) and argument.id == param:
                    return True
    return False


def _container_mutated(
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
    name: str,
) -> bool:
    """容器 alias/helper 传播后仍可能改写：任何 unknown mutation 保守拒绝。"""
    if owner is None:
        return True
    aliases = {name}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(owner):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif (isinstance(node, ast.AnnAssign) and node.value is not None) or isinstance(
                node, ast.NamedExpr
            ):
                targets, value = [node.target], node.value
            if value is None:
                continue
            if not (
                (isinstance(value, ast.Name) and value.id in aliases) or _container_literal(value)
            ):
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in aliases:
                    aliases.add(target.id)
                    changed = True
    for alias in aliases:
        for event in _name_events(scope, alias, owner, value_only=False):
            if event.conditional or event.kind in {"aug_assign", "delete"}:
                return True
    for node in ast.walk(owner):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in aliases
            and node.func.attr in _CONTAINER_MUTATORS
        ):
            return True
        if (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in aliases
        ):
            return True
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id in aliases
                ):
                    return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in aliases
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in _CONTAINER_MUTATORS
        ):
            return True
        if isinstance(node, ast.Call):
            passed = [
                index
                for index, argument in enumerate(node.args)
                if isinstance(argument, ast.Name) and argument.id in aliases
            ]
            if not passed:
                continue
            helper = scope.functions.get(node.func.id) if isinstance(node.func, ast.Name) else None
            if helper is None:
                return True
            parameters = [argument.arg for argument in helper.args.posonlyargs + helper.args.args]
            for index in passed:
                if index < len(parameters) and _param_mutated(scope, helper, parameters[index]):
                    return True
    return False


def _loop_values(
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None, scope: _Scope
) -> dict[str, list[str]]:
    if owner is None:
        return {}
    key = (id(owner), _exemption_context(scope.tree))
    if key not in scope.loop_cache:
        scope.loop_cache[key] = _loop_bindings(owner)
    return scope.loop_cache[key]


# --------------------------------------------------------------------------- #
# 引号/文本 helper 的 call-site actual 契约（task-89 回修）
# 结构模板只证明 body 的 quote/escape 方式；actual 实参仍必须是 native 数据值。
# local class/instance、class object、module/namespace、reader/connection 的
# .replace/.lower/.get 可能返回注入文本，annotation=str 也不能把 custom class
# 合法化成 native string。
# --------------------------------------------------------------------------- #
_QUOTED_TEXT_METHODS = frozenset(
    {
        "replace",
        "lower",
        "upper",
        "strip",
        "lstrip",
        "rstrip",
        "split",
        "rsplit",
        "join",
        "format",
        "startswith",
        "endswith",
        "removesuffix",
        "removeprefix",
        "find",
        "rfind",
        "count",
        "encode",
        "decode",
        "casefold",
        "capitalize",
        "title",
        "zfill",
        "ljust",
        "rjust",
        "partition",
        "rpartition",
        "translate",
        "index",
        "isoformat",
        "strftime",
    }
)
_DATA_ANNOTATION_NAMES = frozenset({"str", "int", "float", "bool", "bytes", "bytearray"})
_CONTAINER_ANNOTATION_NAMES = frozenset({"dict", "list", "tuple", "set", "frozenset"})
_UNTRUSTED_ANNOTATION_NAMES = frozenset(
    {"Any", "object", "Generic", "Callable", "Iterator", "Iterable"}
)


def _plain_data_constant(value: object) -> bool:
    if isinstance(value, (str, int, float, bool, bytes, bytearray)):
        return True
    if isinstance(value, (list, tuple, set)):
        return all(_plain_data_constant(item) for item in value)
    if isinstance(value, dict):
        return all(_plain_data_constant(item) for item in value.values())
    return False


def _annotation_data(annotation: ast.expr | None) -> bool:
    """annotation 明确为 native str/data 容器才可信；Any/object/自定义类一律不算。"""
    if annotation is None:
        return False
    for node in ast.walk(annotation):
        if isinstance(node, ast.Name) and node.id in _UNTRUSTED_ANNOTATION_NAMES:
            return False
    if isinstance(annotation, ast.Name):
        return annotation.id in _DATA_ANNOTATION_NAMES | _CONTAINER_ANNOTATION_NAMES
    if isinstance(annotation, ast.Subscript):
        return (
            isinstance(annotation.value, ast.Name)
            and annotation.value.id in _CONTAINER_ANNOTATION_NAMES
        )
    return False


def _argument_annotation(
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None, name: str
) -> ast.expr | None:
    if owner is None:
        return None
    for argument in (
        list(owner.args.posonlyargs)
        + list(owner.args.args)
        + list(owner.args.kwonlyargs)
    ):
        if argument.arg == name:
            return argument.annotation
    return None


def _class_field_value_exprs(klass: ast.ClassDef, field: str) -> list[ast.expr]:
    values: list[ast.expr] = []
    for member in klass.body:
        if isinstance(member, ast.Assign):
            if any(
                isinstance(target, ast.Name) and target.id == field
                for target in member.targets
            ):
                values.append(member.value)
        elif isinstance(member, ast.AnnAssign):
            if (
                isinstance(member.target, ast.Name)
                and member.target.id == field
                and member.value is not None
            ):
                values.append(member.value)
        elif isinstance(member, ast.FunctionDef):
            for node in ast.walk(member):
                if not isinstance(node, ast.Assign):
                    continue
                if any(
                    isinstance(target, ast.Attribute)
                    and target.attr == field
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                    for target in node.targets
                ):
                    values.append(node.value)
    return values


def _class_field_data(klass: ast.ClassDef, field: str) -> bool:
    """dataclass/AnnAssign 字段 annotation 为 native data 时才把字段值当数据。"""
    for member in klass.body:
        if (
            isinstance(member, ast.AnnAssign)
            and isinstance(member.target, ast.Name)
            and member.target.id == field
            and _annotation_data(member.annotation)
        ):
            return True
    return False


def _loop_item_class(
    name: str,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
) -> str:
    """for item 若是 file-local class 实例集合，解析唯一 owner（跨 scope 不泄漏）。"""
    if owner is None:
        return ""
    candidates: list[ast.expr] = []
    for node in ast.walk(owner):
        if isinstance(node, ast.For):
            targets = {item.id for item in ast.walk(node.target) if isinstance(item, ast.Name)}
            if name in targets and _enclosing_function(scope.tree, node.lineno) is owner:
                candidates.append(node.iter)
    for iterable in candidates:
        elements: list[ast.expr] = []
        if isinstance(iterable, (ast.List, ast.Tuple)):
            elements = list(iterable.elts)
        elif isinstance(iterable, ast.Name):
            values = _local_value_nodes(scope, owner, iterable.id)
            if not values:
                values = [
                    node.value
                    for node in scope.tree.body
                    if (
                        isinstance(node, ast.Assign)
                        and any(
                            isinstance(target, ast.Name) and target.id == iterable.id
                            for target in node.targets
                        )
                    )
                    or (
                        isinstance(node, ast.AnnAssign)
                        and isinstance(node.target, ast.Name)
                        and node.target.id == iterable.id
                        and node.value is not None
                    )
                ]
            elements = [
                element
                for value in (values or [])
                if isinstance(value, (ast.List, ast.Tuple))
                for element in value.elts
            ]
        classes = {
            element.func.id
            for element in elements
            if isinstance(element, ast.Call)
            and isinstance(element.func, ast.Name)
            and element.func.id in scope.classes
        }
        if len(classes) == 1:
            return next(iter(classes))
    return ""


def _loop_item_data(
    name: str,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
    depth: int = 0,
) -> bool:
    if owner is None or depth > 8:
        return False
    for node in ast.walk(owner):
        generators: list[ast.AST] = []
        if isinstance(node, ast.For):
            generators = [node]
            target = node.target
            iterable = node.iter
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            generators = list(node.generators)
            target = None
            iterable = None
        else:
            continue
        if not isinstance(node, ast.For):
            for generator in generators:
                assert isinstance(generator, ast.comprehension)
                targets = {
                    item.id for item in ast.walk(generator.target) if isinstance(item, ast.Name)
                }
                if name in targets and _iterable_data(
                    generator.iter, scope, owner, depth + 1
                ):
                    return True
            continue
        targets = {item.id for item in ast.walk(target) if isinstance(item, ast.Name)}
        if name not in targets:
            continue
        if _enclosing_function(scope.tree, node.lineno) is not owner:
            continue
        if _iterable_data(iterable, scope, owner, depth + 1):
            return True
    return False


def _iterable_data(
    expr: ast.expr,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
    depth: int = 0,
) -> bool:
    if depth > 8:
        return False
    if isinstance(expr, ast.Constant):
        return isinstance(expr.value, str)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return all(_quoted_data_expr(item, scope, owner, depth + 1) for item in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(_quoted_data_expr(value, scope, owner, depth + 1) for value in expr.values)
    if isinstance(expr, ast.Name):
        if _annotation_data(_argument_annotation(owner, expr.id)):
            return True
        values = _local_value_nodes(scope, owner, expr.id)
        if values:
            return all(_iterable_data(value, scope, owner, depth + 1) for value in values)
        if expr.id in scope.consts:
            return _plain_data_constant(scope.consts[expr.id])
        return False
    if isinstance(expr, ast.Subscript):
        return _iterable_data(expr.value, scope, owner, depth + 1)
    if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        return _quoted_data_expr(expr.elt, scope, owner, depth + 1)
    if isinstance(expr, ast.DictComp):
        return _quoted_data_expr(expr.value, scope, owner, depth + 1)
    if isinstance(expr, ast.Call):
        callee = expr.func
        if isinstance(callee, ast.Attribute) and callee.attr in {"items", "keys", "values"}:
            return _iterable_data(callee.value, scope, owner, depth + 1)
        if isinstance(callee, ast.Name) and callee.id in {
            "enumerate",
            "sorted",
            "reversed",
            "list",
            "tuple",
            "dict",
            "set",
            "frozenset",
        }:
            return all(
                _quoted_data_expr(argument, scope, owner, depth + 1) for argument in expr.args
            )
    return False


def _quoted_data_expr(
    expr: ast.expr,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
    depth: int = 0,
) -> bool:
    """数据值（str/data/容器）的显式来源；不把 class/instance/module 当数据。"""
    if depth > 12:
        return False
    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return all(_quoted_data_expr(item, scope, owner, depth + 1) for item in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(_quoted_data_expr(value, scope, owner, depth + 1) for value in expr.values)
    if isinstance(expr, ast.JoinedStr):
        for value in expr.values:
            if isinstance(value, ast.Constant):
                continue
            if not isinstance(value, ast.FormattedValue):
                return False
            if not _quoted_data_expr(value.value, scope, owner, depth + 1):
                return False
        return True
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        return _quoted_data_expr(expr.left, scope, owner, depth + 1) and _quoted_data_expr(
            expr.right, scope, owner, depth + 1
        )
    if isinstance(expr, ast.IfExp):
        return _quoted_data_expr(expr.body, scope, owner, depth + 1) and _quoted_data_expr(
            expr.orelse, scope, owner, depth + 1
        )
    if isinstance(expr, ast.Name):
        if owner is not None:
            values = _local_value_nodes(scope, owner, expr.id)
            if values:
                return all(
                    _quoted_data_expr(value, scope, owner, depth + 1) for value in values
                )
            if expr.id in scope.consts:
                return _plain_data_constant(scope.consts[expr.id])
            if _annotation_data(_argument_annotation(owner, expr.id)):
                return True
            if _loop_item_data(expr.id, scope, owner, depth + 1):
                return True
            actuals = _parameter_hole_actuals(expr.id, scope, owner)
            if actuals:
                return all(_UNKNOWN not in pattern for pattern in actuals)
        return False
    if isinstance(expr, ast.Subscript):
        return _quoted_data_expr(expr.value, scope, owner, depth + 1)
    if isinstance(expr, ast.Call):
        callee = expr.func
        if isinstance(callee, ast.Name):
            if callee.id in scope.quoted and not _helper_shadowed(callee.id, owner, scope):
                return (
                    len(expr.args) == 1
                    and not expr.keywords
                    and _quoted_argument_data(expr.args[0], scope, owner)
                )
            if callee.id in {"str", "format", "repr"}:
                return all(
                    _quoted_data_expr(argument, scope, owner, depth + 1)
                    for argument in expr.args
                ) and all(
                    keyword.arg is not None
                    and _quoted_data_expr(keyword.value, scope, owner, depth + 1)
                    for keyword in expr.keywords
                )
            helper = scope.functions.get(callee.id)
            if helper is not None:
                returns = [
                    node.value for node in ast.walk(helper) if isinstance(node, ast.Return)
                ]
                if returns and all(
                    value is not None
                    and _quoted_data_expr(value, scope, helper, depth + 1)
                    for value in returns
                ):
                    return True
            return False
        if isinstance(callee, ast.Attribute):
            if callee.attr in {"__dict__", "__class__", "__getattribute__"}:
                return False
            if callee.attr == "isoformat" and _iso_receiver_safe(callee.value, scope, owner):
                return True
            if callee.attr in _QUOTED_TEXT_METHODS:
                if not _quoted_data_expr(callee.value, scope, owner, depth + 1):
                    return False
                return all(
                    _quoted_data_expr(argument, scope, owner, depth + 1)
                    for argument in expr.args
                ) and all(
                    keyword.arg is not None
                    and _quoted_data_expr(keyword.value, scope, owner, depth + 1)
                    for keyword in expr.keywords
                )
            return False
        return False
    if isinstance(expr, ast.Attribute):
        if expr.attr in {"__dict__", "__class__"}:
            return False
        klass: ast.ClassDef | None = None
        if isinstance(expr.value, ast.Name) and expr.value.id in scope.classes:
            klass = scope.classes[expr.value.id]
        else:
            class_name = _receiver_class(expr.value, scope, owner) or _instance_class(
                expr.value, scope, owner
            )
            if not class_name and isinstance(expr.value, ast.Name):
                class_name = _loop_item_class(expr.value.id, scope, owner)
            klass = _class_unique(scope, class_name or "")
        if klass is not None:
            field_values = _class_field_value_exprs(klass, expr.attr)
            if field_values and all(
                _quoted_data_expr(value, scope, owner, depth + 1) for value in field_values
            ):
                return True
            if _class_field_data(klass, expr.attr):
                return True
        return False
    return False


def _quoted_argument_data(
    expr: ast.expr,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
) -> bool:
    """_quoted/text helper 的 actual 实参：只有 native 数据值可以进 quote/escape 模板。"""
    if isinstance(expr, ast.Name) and expr.id in scope.classes:
        return False
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id in scope.classes
    ):
        return False
    return _quoted_data_expr(expr, scope, owner)


def _hole_patterns(
    node: ast.expr,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
    *,
    depth: int = 0,
    bound: frozenset[str] = frozenset(),
    drop_none: bool = False,
) -> list[str]:
    """把一个值洞解析成 pattern 片段（含洞标记）。"""
    if depth > 8:
        return [_UNKNOWN]
    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return [str(value)]
        if value is None and drop_none:
            return []
        return [_UNKNOWN]
    if isinstance(node, ast.Call):
        func = node.func
        if (
            isinstance(func, ast.Name)
            and func.id in scope.quoted
            and not _helper_shadowed(func.id, owner, scope)
        ):
            if (
                len(node.args) == 1
                and not node.keywords
                and _quoted_argument_data(node.args[0], scope, owner)
            ):
                return [_QID]
            return [_UNKNOWN]
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "isoformat"
            and not node.args
            and _iso_receiver_safe(func.value, scope, owner)
        ):
            return [_ISO]
        if isinstance(func, ast.Name) and func.id in scope.iso:
            return [_ISO]
        if isinstance(func, ast.Attribute):
            klass = _receiver_class(func.value, scope, owner, bound)
            method = _find_method(scope, klass, func.attr) if klass else None
            if method is not None and _function_iso_producer(method, scope):
                return [_ISO]
        resolved = _resolve_patterns(node, scope, owner, depth=depth + 1, bound=bound)
        if resolved:
            return resolved
        return [_UNKNOWN]
    if isinstance(node, ast.IfExp):
        return _bounded_patterns(
            _hole_patterns(
                node.body, scope, owner, depth=depth + 1, bound=bound, drop_none=drop_none
            )
            + _hole_patterns(
                node.orelse, scope, owner, depth=depth + 1, bound=bound, drop_none=drop_none
            )
        )
    if isinstance(node, ast.Name):
        if node.id in bound:
            return [_UNKNOWN]
        values = _local_value_nodes(scope, owner, node.id)
        if values:
            result: list[str] = []
            for value in values:
                result.extend(
                    _hole_patterns(
                        value, scope, owner, depth=depth + 1, bound=bound, drop_none=drop_none
                    )
                )
            return _bounded_patterns(result)
        loop_values = _loop_values(owner, scope).get(node.id)
        if loop_values:
            return list(loop_values)
        if node.id in scope.consts and isinstance(scope.consts[node.id], str):
            return [scope.consts[node.id]]
        actuals = _parameter_hole_actuals(node.id, scope, owner)
        if actuals is not None:
            return _dedupe(actuals)
        return [_UNKNOWN]
    if isinstance(node, (ast.JoinedStr, ast.BinOp)):
        resolved = _resolve_patterns(node, scope, owner, depth=depth + 1, bound=bound)
        return resolved if resolved else [_UNKNOWN]
    return [_UNKNOWN]


def _parameter_hole_actuals(
    name: str,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
) -> list[str] | None:
    """函数参数的实参洞：只接受文件内全部调用点可解析的值。"""
    if not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    positional = [arg.arg for arg in owner.args.posonlyargs] + [arg.arg for arg in owner.args.args]
    if name not in positional or owner.args.vararg or owner.args.kwarg:
        return None
    index = positional.index(name)
    is_method = bool(positional) and positional[0] in {"self", "cls"}
    positional_index = index - 1 if is_method else index
    if positional_index < 0:
        return None
    calls = _calls_to_function(scope, owner.name, is_method=is_method)
    if not calls:
        return None
    result: list[str] = []
    rejects_none = _function_rejects_none(owner, name)
    for call, caller in calls:
        if call.keywords or any(isinstance(arg, ast.Starred) for arg in call.args):
            return None
        if positional_index >= len(call.args):
            return None
        actual = call.args[positional_index]
        if rejects_none and isinstance(actual, ast.Constant) and actual.value is None:
            # 该调用点传入 None，但函数在入口就 if <param> is None: return，
            # 永远到不了 SQL sink；不能把它当成未知 SQL 洞。
            continue
        result.extend(_hole_patterns(actual, scope, caller, drop_none=rejects_none))
    return _bounded_patterns(result)


def _function_rejects_none(
    function: ast.FunctionDef | ast.AsyncFunctionDef, parameter: str
) -> bool:
    for statement in function.body:
        if not isinstance(statement, ast.If):
            continue
        test = statement.test
        if not (
            isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Name)
            and test.left.id == parameter
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.Is)
            and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value is None
        ):
            continue
        if any(isinstance(node, ast.Return) for node in ast.walk(statement)):
            return True
    return False


def _calls_to_function(
    scope: _Scope, name: str, *, is_method: bool
) -> list[tuple[ast.Call, ast.FunctionDef | ast.AsyncFunctionDef | None]]:
    calls: list[tuple[ast.Call, ast.FunctionDef | ast.AsyncFunctionDef | None]] = []
    for node in ast.walk(scope.tree):
        if not isinstance(node, ast.Call):
            continue
        if is_method:
            if not (isinstance(node.func, ast.Attribute) and node.func.attr == name):
                continue
        elif not (isinstance(node.func, ast.Name) and node.func.id == name):
            continue
        calls.append((node, _enclosing_function(scope.tree, node.lineno)))
    return calls


def _receiver_class(
    node: ast.expr,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
    bound: frozenset[str] = frozenset(),
) -> str | None:
    if isinstance(node, ast.Name):
        if node.id in {"self", "cls"}:
            klass = _enclosing_class(scope.tree, getattr(owner, "lineno", 0) or 0)
            return klass.name if klass else None
        if node.id in bound:
            return None
        values = _local_value_nodes(scope, owner, node.id)
        if values:
            classes = {_instance_class(value, scope, owner, bound | {node.id}) for value in values}
            classes.discard(None)
            return next(iter(classes)) if len(classes) == 1 else None
        if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for argument in owner.args.args:
                if argument.arg == node.id:
                    annotation = argument.annotation
                    if isinstance(annotation, ast.Name):
                        return _class_unique_name(scope, annotation.id)
                    return None
    return _instance_class(node, scope, owner, bound)


def _instance_class(
    node: ast.expr,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
    bound: frozenset[str] = frozenset(),
) -> str | None:
    if isinstance(node, ast.IfExp):
        left = _instance_class(node.body, scope, owner, bound)
        right = _instance_class(node.orelse, scope, owner, bound)
        return left if left == right else None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return _class_unique_name(scope, node.func.id)
    if isinstance(node, ast.Name) and node.id not in bound:
        local = _local_assignments(owner) if owner is not None else {}
        values = local.get(node.id)
        if values:
            classes = {_instance_class(value, scope, owner, bound | {node.id}) for value in values}
            classes.discard(None)
            return next(iter(classes)) if len(classes) == 1 else None
    return None


def _find_method(scope: _Scope, class_name: str | None, name: str) -> ast.FunctionDef | None:
    klass = _class_unique(scope, class_name or "")
    if klass is None:
        return None
    matches = [
        node for node in klass.body if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    return matches[0] if len(matches) == 1 else None


def _resolve_patterns(
    node: ast.expr,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
    *,
    depth: int = 0,
    bound: frozenset[str] = frozenset(),
    candidates_limit: int = _CANDIDATE_BUDGET,
) -> list[str] | None:
    """把 SQL 表达式解析成候选 pattern；None 表示根表达式不可解析。"""
    if depth > 10:
        return None
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        if node.id in bound:
            return None
        values = _local_value_nodes(scope, owner, node.id)
        if values:
            patterns: list[str] = []
            for value in values:
                resolved = _resolve_patterns(
                    value, scope, owner, depth=depth + 1, bound=bound | {node.id}
                )
                if resolved is None:
                    return None
                patterns.extend(resolved)
            patterns = _dedupe(patterns)
            if len(patterns) > min(candidates_limit, _CANDIDATE_BUDGET):
                return None
            return patterns
        loop_values = _loop_values(owner, scope).get(node.id)
        if loop_values:
            return list(loop_values)
        if node.id in scope.consts and isinstance(scope.consts[node.id], str):
            return [scope.consts[node.id]]
        return None
    if isinstance(node, ast.JoinedStr):
        patterns = [""]
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts = [value.value]
            elif isinstance(value, ast.FormattedValue):
                if value.format_spec is not None or value.conversion not in {-1, None}:
                    parts = [_UNKNOWN]
                else:
                    parts = _hole_patterns(value.value, scope, owner, depth=depth + 1, bound=bound)
            else:
                parts = [_UNKNOWN]
            patterns = _concat_candidates(patterns, parts, candidates_limit)
            if patterns is None:
                return None
        return patterns
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _resolve_patterns(node.left, scope, owner, depth=depth + 1, bound=bound)
        right = _resolve_patterns(node.right, scope, owner, depth=depth + 1, bound=bound)
        if left is None or right is None:
            return None
        return _concat_candidates(left, right, candidates_limit)
    if isinstance(node, ast.IfExp):
        left = _resolve_patterns(node.body, scope, owner, depth=depth + 1, bound=bound)
        right = _resolve_patterns(node.orelse, scope, owner, depth=depth + 1, bound=bound)
        if left is None or right is None:
            return None
        merged = _dedupe(left + right)
        if len(merged) > min(candidates_limit, _CANDIDATE_BUDGET):
            return None
        return merged
    if isinstance(node, ast.Call):
        func = node.func
        if (
            isinstance(func, ast.Name)
            and func.id in scope.quoted
            and not _helper_shadowed(func.id, owner, scope)
        ):
            if (
                len(node.args) == 1
                and not node.keywords
                and _quoted_argument_data(node.args[0], scope, owner)
            ):
                return [_QID]
            return None
        if isinstance(func, ast.Attribute) and func.attr == "replace":
            base = _resolve_patterns(func.value, scope, owner, depth=depth + 1, bound=bound)
            if (
                len(node.args) == 2
                and not node.keywords
                and len(base or []) == 1
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[0].value, str)
                and isinstance(node.args[1].value, str)
                and _UNKNOWN not in base[0]
                and _QID not in base[0]
            ):
                return [base[0].replace(node.args[0].value, node.args[1].value)]
            return None
        if isinstance(func, ast.Attribute) and func.attr == "join":
            separator = _resolve_patterns(func.value, scope, owner, depth=depth + 1)
            if (
                len(node.args) == 1
                and not node.keywords
                and len(separator or []) == 1
                and _UNKNOWN not in separator[0]
            ):
                fragments = _resolve_list_fragments(
                    node.args[0], scope, owner, depth=depth + 1, bound=bound
                )
                if fragments is not None:
                    return [separator[0].join(fragments)]
            return None
        return None
    return None


def _resolve_list_fragments(
    node: ast.expr,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
    *,
    depth: int = 0,
    bound: frozenset[str] = frozenset(),
) -> list[str] | None:
    """把 ["COUNT(*)"] + [f"COUNT({_quoted(c)})" for c in cols] 解析成片段列表。"""
    if depth > 6:
        return None
    if isinstance(node, (ast.List, ast.Tuple)):
        fragments: list[str] = []
        for element in node.elts:
            resolved = _resolve_patterns(element, scope, owner, depth=depth + 1, bound=bound)
            if resolved is None or len(resolved) != 1:
                return None
            fragments.append(resolved[0])
        return fragments
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _resolve_list_fragments(node.left, scope, owner, depth=depth + 1, bound=bound)
        right = _resolve_list_fragments(node.right, scope, owner, depth=depth + 1, bound=bound)
        if left is None or right is None:
            return None
        return left + right
    if isinstance(node, ast.ListComp) and len(node.generators) == 1:
        generator = node.generators[0]
        if generator.is_async or generator.ifs:
            return None
        targets = {
            target.id for target in ast.walk(generator.target) if isinstance(target, ast.Name)
        }
        resolved = _resolve_patterns(node.elt, scope, owner, depth=depth + 1, bound=bound | targets)
        if resolved is None or len(resolved) != 1:
            return None
        return [resolved[0]]
    if isinstance(node, ast.Name):
        if _container_mutated(scope, owner, node.id):
            return None
        values = _local_value_nodes(scope, owner, node.id)
        if values:
            fragments: list[str] = []
            for value in values:
                resolved = _resolve_list_fragments(
                    value, scope, owner, depth=depth + 1, bound=bound | {node.id}
                )
                if resolved is None:
                    return None
                fragments.extend(resolved)
            return fragments
    return None


# --------------------------------------------------------------------------- #
# SQLite 惰性只读属性
# --------------------------------------------------------------------------- #
def _uri_skeleton(
    node: ast.expr,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
) -> str | None:
    """URI 字符串的骨架：动态段统一成 UNKNOWN，只保留字面分隔符。"""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue) and value.format_spec is None:
                if (
                    isinstance(value.value, ast.Call)
                    and isinstance(value.value.func, ast.Attribute)
                    and value.value.func.attr == "as_uri"
                ):
                    parts.append("file:")
                else:
                    parts.append(_UNKNOWN)
            else:
                parts.append(_UNKNOWN)
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _uri_skeleton(node.left, scope, owner)
        right = _uri_skeleton(node.right, scope, owner)
        if left is None or right is None:
            return None
        return left + right
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "as_uri"
    ):
        return "file:"
    return None


def _class_unique(scope: _Scope, class_name: str) -> ast.ClassDef | None:
    module = scope.inventory.module_scope_id
    matches = [
        node
        for node in ast.walk(scope.tree)
        if isinstance(node, ast.ClassDef) and node.name == class_name
    ]
    if len(matches) != 1:
        return None
    events = scope.inventory.bindings(class_name, module, value_only=True)
    if (
        len(events) != 1
        or events[0].kind != "class"
        or events[0].node is not matches[0]
        or events[0].conditional
        or events[0].unproven
        or _name_mutated(scope, class_name, None)
    ):
        return None
    # class identity 与 whole-tree effect preflight 分开：只有能重写 class 定义
    # 来源的 unproven（exec/star import/dynamic global/conditional 等）才拒绝；
    # 普通 import-registry mutation（如 canonical sys.path.insert）不是 class 变更。
    dangerous = {
        "dynamic_execution",
        "dynamic_import",
        "star_import",
        "star_import_unknown_names",
        "unproven_object_namespace",
        "conditional_binding_unresolved",
        "fast_locals_not_rebinding",
    }
    if any(item.reason in dangerous for item in scope.inventory.unproven(module)):
        return None
    # decorator/base/metaclass/__new__/class-body member 改写必须保守拒绝。
    class_slots = _FUNCTION_IDENTITY_SLOTS | {
        "__new__",
        "__init__",
        "__bases__",
        "__base__",
        "__mro__",
        "__init_subclass__",
        "__setattr__",
        "__getattribute__",
        "__subclasshook__",
    }
    for mutation in scope.inventory.mutations():
        base = mutation.base or ""
        if not (base == class_name or base.startswith(class_name + ".")):
            continue
        if mutation.kind == "setattr" or mutation.name in class_slots:
            return None
    return matches[0]


def _class_unique_name(scope: _Scope, class_name: str) -> str | None:
    return class_name if _class_unique(scope, class_name) is not None else None


def _datetime_native_patched(scope: _Scope) -> bool:
    return _native_patched_scope(scope, {"datetime"})


def _datetime_call_name(node: ast.expr, scope: _Scope) -> str:
    if _datetime_native_patched(scope):
        return "<patched>"
    if not isinstance(node, ast.Call):
        return ""
    name = _call_name(node.func, scope.imports)
    if name.startswith("datetime."):
        root: ast.expr = node.func
        while isinstance(root, ast.Attribute):
            root = root.value
        if (
            isinstance(root, ast.Name)
            and root.id in scope.imports
            and _name_tainted(scope, root.id)
        ):
            return "<patched>"
        if _native_child_patched(
            scope, "datetime", {"date", "datetime", "fromisoformat", "strptime"}
        ):
            return "<patched>"
    return name


def _date_like(node: ast.expr, scope: _Scope) -> bool:
    name = _datetime_call_name(node, scope)
    return name in {
        "datetime.date",
        "datetime.datetime",
        "datetime.date.fromisoformat",
        "datetime.datetime.fromisoformat",
    }


def _iso_receiver_safe(
    node: ast.expr,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
    depth: int = 0,
) -> bool:
    """exact native date/datetime 构造/fromisoformat 或已证 producer；不放行 isinstance subclass。"""
    if depth > 5:
        return False
    if owner is not None and _name_events(scope, "isinstance", owner):
        return False
    if _date_like(node, scope):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr in {"isoformat", "date"}:
            return _iso_receiver_safe(node.func.value, scope, owner, depth + 1)
        klass = _receiver_class(node.func.value, scope, owner)
        method = _find_method(scope, klass, node.func.attr) if klass else None
        return method is not None and _function_iso_producer(method, scope)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
        left, right = node.left, node.right
        return (
            _date_like(left, scope) and _datetime_call_name(right, scope) == "datetime.timedelta"
        ) or (_date_like(right, scope) and _datetime_call_name(left, scope) == "datetime.timedelta")
    if isinstance(node, ast.Name) and owner is not None:
        values = _local_value_nodes(scope, owner, node.id)
        if values and all(_iso_receiver_safe(value, scope, owner, depth + 1) for value in values):
            return True
    return False


def _module_source(project_root: Path, module_name: str) -> Path | None:
    base = project_root.joinpath(*module_name.split("."))
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    if (base / "__init__.py").is_file():
        return base / "__init__.py"
    return None


def _audit_readonly_factory(
    function: ast.FunctionDef, module_name: str, module_scope: _Scope
) -> tuple[bool, list[str], str]:
    """审计工厂真实 body：as_uri + 唯一 mode=ro + uri=True + query_only。"""
    problems: list[str] = []
    parameters = list(function.args.posonlyargs) + list(function.args.args)
    if len(parameters) != 1 or function.args.vararg or function.args.kwarg:
        return False, ["factory must take exactly one path parameter"], ""
    if any(argument.arg != "timeout" for argument in function.args.kwonlyargs):
        return False, ["factory has unexpected keyword-only parameters"], ""
    parameter = parameters[0]
    annotation = parameter.annotation
    annotation_name = ""
    if isinstance(annotation, ast.Name):
        entry = module_scope.imports.get(annotation.id)
        if entry is not None:
            annotation_name = f"{entry.module}.{entry.name or ''}".rstrip(".")
    if annotation_name != "pathlib.Path":
        problems.append("factory path parameter is not annotated as pathlib.Path")
    statements = [
        statement
        for statement in function.body
        if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant))
    ]
    connect: ast.Call | None = None
    returned: ast.Name | None = None
    pragma_query_only = False
    for statement in statements:
        if (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Name)
        ):
            value = statement.value
            if (
                isinstance(value, ast.Call)
                and _call_name(value.func, module_scope.imports) == "sqlite3.connect"
            ):
                connect = value
        elif isinstance(statement, ast.Return) and isinstance(statement.value, ast.Name):
            returned = statement.value
        elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            call = statement.value
            if not (isinstance(call.func, ast.Attribute) and call.func.attr == "execute"):
                problems.append(f"line {call.lineno}: factory has a non-execute statement")
                continue
            argument = call.args[0] if call.args else None
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                normalized = argument.value.strip().upper().replace(" ", "")
                if normalized == "PRAGMAQUERY_ONLY=ON":
                    pragma_query_only = True
            else:
                problems.append(f"line {call.lineno}: factory PRAGMA is not a literal")
        else:
            problems.append(f"line {getattr(statement, 'lineno', 0)}: unexpected factory statement")
    if connect is None:
        return False, problems + ["factory has no sqlite3.connect assignment"], ""
    if not pragma_query_only:
        problems.append("factory does not execute literal PRAGMA query_only=ON")
    if returned is None or not any(
        isinstance(statement, ast.Assign)
        and isinstance(statement.targets[0], ast.Name)
        and statement.targets[0].id == returned.id
        and isinstance(statement.value, ast.Call)
        for statement in statements
    ):
        problems.append("factory does not return the connection it opened")
    if not connect.args or len(connect.args) != 1:
        return False, problems + ["factory connect is not a single positional URI"], ""
    uri = connect.args[0]
    if isinstance(uri, ast.Name):
        resolved: ast.expr | None = None
        for statement in statements:
            if (
                isinstance(statement, ast.Assign)
                and len(statement.targets) == 1
                and isinstance(statement.targets[0], ast.Name)
                and statement.targets[0].id == uri.id
            ):
                resolved = statement.value
        uri = resolved if resolved is not None else uri
    as_uri_call: ast.expr | None = None
    if isinstance(uri, ast.JoinedStr):
        for value in uri.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                if value.value not in {"?mode=ro"}:
                    problems.append(f"factory URI literal part {value.value!r} is not '?mode=ro'")
            elif isinstance(value, ast.FormattedValue) and isinstance(value.value, ast.Call):
                if (
                    isinstance(value.value.func, ast.Attribute)
                    and value.value.func.attr == "as_uri"
                ):
                    as_uri_call = value.value
                else:
                    problems.append("factory URI hole is not Path.as_uri()")
            else:
                problems.append("factory URI has a non-as_uri dynamic part")
    else:
        problems.append("factory URI is not f-string(as_uri() + '?mode=ro')")
    if as_uri_call is not None:
        receiver = as_uri_call.func.value if isinstance(as_uri_call.func, ast.Attribute) else None
        resolve_call = (
            receiver
            if isinstance(receiver, ast.Call)
            and isinstance(receiver.func, ast.Attribute)
            and receiver.func.attr == "resolve"
            else None
        )
        base = resolve_call.func.value if resolve_call is not None else None
        if isinstance(base, ast.Call) and isinstance(base.func, ast.Name):
            # Path(<path>).resolve().as_uri()
            base = base.args[0] if base.args else None
        if not (isinstance(base, ast.Name) and base.id == parameter.arg):
            problems.append("factory as_uri() is not called on the path parameter")
    uri_keyword = next((keyword for keyword in connect.keywords if keyword.arg == "uri"), None)
    if not (
        uri_keyword is not None
        and isinstance(uri_keyword.value, ast.Constant)
        and uri_keyword.value.value is True
    ):
        problems.append("factory connect is not uri=True")
    for keyword in connect.keywords:
        if keyword.arg not in {"uri", "timeout"}:
            problems.append(f"factory connect has unexpected keyword {keyword.arg!r}")
    evidence = (
        f"factory:{module_name}::{function.name}: Path.resolve().as_uri() escapes URI chars, "
        "one literal mode=ro, uri=True, literal PRAGMA query_only=ON"
    )
    return (not problems), problems, evidence


def _factory_connection_kind(
    node: ast.expr,
    scope: _Scope,
    project_root: Path | None,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None = None,
) -> tuple[str, str, str, int, str] | None:
    """解析 imported factory 调用并审计真实模块 body；名字本身不是证据。"""
    if project_root is None or not isinstance(node, ast.Call):
        return None
    if not isinstance(node.func, ast.Name):
        return None
    local_name = node.func.id
    if owner is not None and _name_events(scope, local_name, owner):
        return None
    if _name_mutated(scope, local_name, None) or _sys_modules_mutated(scope):
        return None
    qualified = _call_name(node.func, scope.imports)
    if "." not in qualified:
        return None
    module_name, function_name = qualified.rsplit(".", 1)
    if module_name not in {entry.module for entry in scope.imports.values()}:
        return None
    if not _module_import_event(scope, local_name, module_name, function_name):
        return None
    path = _module_source(project_root, module_name)
    if path is None:
        return None
    try:
        target_tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return None
    target_scope = _Scope.build(target_tree, module_name)
    function = target_scope.functions.get(function_name)
    if function is None:
        return None
    ok, problems, evidence = _audit_readonly_factory(function, module_name, target_scope)
    if not ok:
        return None
    return (
        "sqlite_factory_readonly",
        evidence,
        f"{module_name}::{function_name}",
        function.lineno,
        evidence,
    )


def _unpatched_call(node: ast.expr, scope: _Scope, expected: str) -> bool:
    if _call_name(node, scope.imports) != expected:
        return False
    root: ast.expr = node
    while isinstance(root, ast.Attribute):
        root = root.value
    if isinstance(root, ast.Name) and root.id in scope.imports:
        return not _name_tainted(scope, root.id)
    return False


def _sqlite_readonly_connect_kind(
    node: ast.expr,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
) -> tuple[str, str] | None:
    """只认 sqlite3.connect(uri, uri=True) 且 URI 的 mode 恰为 ro。"""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return None
    if not _unpatched_call(node.func, scope, "sqlite3.connect"):
        return None
    if _attribute_patched(scope, "sqlite3", {"connect"}) or _sys_modules_mutated(scope):
        return None
    if not node.args or len(node.args) != 1:
        return None
    for keyword in node.keywords:
        if keyword.arg is None:
            return None
        if keyword.arg not in {"uri", "timeout"}:
            return None
    uri_keyword = None
    for keyword in node.keywords:
        if keyword.arg is None:
            return None
        if keyword.arg == "uri":
            uri_keyword = keyword
    if uri_keyword is None:
        return None
    if not (isinstance(uri_keyword.value, ast.Constant) and uri_keyword.value.value is True):
        return None
    skeleton = _uri_skeleton(node.args[0], scope, owner)
    if skeleton is None or not skeleton.startswith("file:"):
        return None
    if _UNKNOWN in skeleton:
        # 动态 f"file:{path}?mode=ro" 可被 path 里的 ?/# 改成 mode=rw；
        # 没有真实 URI builder 时一律不证明。
        return None
    if _UNKNOWN in skeleton:
        # 动态 f"file:{path}?mode=ro" 可被 path 里的 ?/# 改成 mode=rw；
        # 没有真实 URI builder 时一律不证明。
        return None
    question = skeleton.find("?")
    if question < 0:
        return None
    query = skeleton[question + 1 :]
    if _UNKNOWN in query or "#" in query:
        return None
    parts = query.split("&")
    mode_parts = [part for part in parts if part.startswith("mode=")]
    if mode_parts != ["mode=ro"]:
        return None
    if any(part.startswith("mode") and part != "mode=ro" for part in parts if part):
        return None
    path_part = skeleton[:question]
    dynamic = _UNKNOWN in path_part
    evidence = "sqlite3.connect(uri=True) + file: URI + exactly one mode=ro" + (
        "; dynamic path precedes the only query separator" if dynamic else ""
    )
    return ("sqlite_uri_mode_ro", evidence)


def _readonly_connect_kind(
    node: ast.expr,
    scope: _Scope,
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None,
) -> tuple[str, str] | None:
    sqlite_kind = _sqlite_readonly_connect_kind(node, scope, owner)
    if sqlite_kind:
        return sqlite_kind
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and _call_name(node.func, scope.imports) == "duckdb.connect"
    ):
        read_only = next((keyword for keyword in node.keywords if keyword.arg == "read_only"), None)
        if (
            read_only is not None
            and isinstance(read_only.value, ast.Constant)
            and read_only.value.value is True
            and not any(keyword.arg is None for keyword in node.keywords)
        ):
            return ("duckdb_connect_read_only", "duckdb.connect(read_only=True)")
    return None


def _property_getters(klass: ast.ClassDef, name: str) -> list[ast.FunctionDef]:
    return [
        node
        for node in klass.body
        if isinstance(node, ast.FunctionDef)
        and node.name == name
        and any(
            isinstance(decorator, ast.Name) and decorator.id == "property"
            for decorator in node.decorator_list
        )
    ]


def prove_sqlite_lazy_readonly(
    tree: ast.Module,
    *,
    module: str,
    class_name: str,
    property_name: str,
    project_root: Path | None = None,
    chain_facts: _ReadonlyChainFacts | None = None,
) -> Proof:
    """证明惰性属性实际返回的连接是 mode=ro 主库连接；任何 fallback/重绑失败。"""
    scope = _Scope.build(tree, module)
    owner_name = f"{module}::{class_name}.{property_name}"
    # 同一棵树的 whole-tree preflight 必须复用调用方已证的 query chain 事实，
    # 而不是在这里重跑一份无 context 的预检。
    export_facts = _file_export_facts(scope)
    _register_file_export_facts(tree, export_facts)
    if chain_facts is None:
        chain_facts = _readonly_chain_facts(
            scope,
            module=module,
            class_name=class_name,
            method_name="_cursor",
            connection_property=property_name,
        )
    _register_readonly_chain_facts(tree, chain_facts)
    rejections: list[str] = _tree_effect_preflight(scope)
    if export_facts is not None and not export_facts.proven:
        rejections.extend(export_facts.rejections)
    evidence: list[str] = [
        "lazy getter：唯一 Return 返回 self.<field>；field 的 non-None 赋值只在 getter 内",
        "scope=primary_database_only：mode=ro 只保护主库，ATTACH/跨 schema 查询不在覆盖内",
    ]
    bindings: list[Binding] = []
    klass = _class_unique(scope, class_name)
    if klass is None:
        rejections.append(f"class {class_name} not found or not unique in {module}")
        return Proof(
            "sqlite_lazy_readonly",
            STATUS_UNSUPPORTED,
            (owner_name,),
            (),
            tuple(evidence),
            tuple(rejections),
            _PROOF_BOUNDARIES_COMMON,
        )
    getters = _property_getters(klass, property_name)
    if len(getters) != 1:
        rejections.append(f"expected exactly one @property {property_name}, got {len(getters)}")
        return Proof(
            "sqlite_lazy_readonly",
            STATUS_UNSUPPORTED,
            (owner_name,),
            (),
            tuple(evidence),
            tuple(rejections),
            _PROOF_BOUNDARIES_COMMON,
        )
    getter = getters[0]
    for other in klass.body:
        if isinstance(other, ast.FunctionDef) and any(
            isinstance(decorator, ast.Attribute) and decorator.attr == "setter"
            for decorator in other.decorator_list
        ):
            rejections.append(f"{property_name} has a setter; connection can be rebound")
    returns = [node for node in ast.walk(getter) if isinstance(node, ast.Return)]
    if len(returns) != 1 or returns[0].value is None:
        rejections.append(f"getter has {len(returns)} returns; exactly one value return required")
    if not getter.body or not isinstance(getter.body[-1], ast.Return):
        rejections.append("getter does not end in Return (implicit None path)")
    field_name = ""
    if (
        len(returns) == 1
        and isinstance(returns[0].value, ast.Attribute)
        and isinstance(returns[0].value.value, ast.Name)
        and returns[0].value.value.id == "self"
    ):
        field_name = returns[0].value.attr
    else:
        rejections.append("getter does not return self.<field>")
    if any(isinstance(node, ast.ExceptHandler) for node in ast.walk(getter)):
        rejections.append("getter has except handler (unproven fallback shape)")
    connect_calls: list[ast.Call] = []
    if field_name:
        for function in [node for node in klass.body if isinstance(node, ast.FunctionDef)]:
            for node in ast.walk(function):
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    value = node.value
                    for target in targets:
                        if not (
                            isinstance(target, ast.Attribute)
                            and isinstance(target.value, ast.Name)
                            and target.value.id == "self"
                            and target.attr == field_name
                        ):
                            continue
                        if isinstance(value, ast.Constant) and value.value is None:
                            continue
                        kind = _sqlite_readonly_connect_kind(value, scope, function)
                        factory = (
                            _factory_connection_kind(value, scope, project_root, function)
                            if kind is None
                            else None
                        )
                        if kind is None and factory is None:
                            rejections.append(
                                f"line {node.lineno}: non-None assignment to self.{field_name} "
                                "is not a proven readonly connection/factory"
                            )
                        else:
                            evidence.append(
                                f"line {node.lineno}: {kind[1] if kind else factory[4]}"
                            )
                            if function is getter:
                                connect_calls.append((value, kind, factory))
                elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Attribute):
                    if isinstance(node.target.value, ast.Name) and node.target.attr == field_name:
                        rejections.append(f"line {node.lineno}: AugAssign to self.{field_name}")
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr == field_name
                and isinstance(node.value, ast.Name)
                and node.value.id != "self"
                and isinstance(node.ctx, ast.Store)
            ):
                rejections.append(f"line {node.lineno}: {field_name} rebound outside the class")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "setattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == field_name
            ):
                rejections.append(f"line {node.lineno}: setattr rebinding {field_name}")
    if not connect_calls:
        rejections.append("no proven readonly connect in getter")
    for call, direct_kind, factory in connect_calls:
        if direct_kind is not None:
            binding = Binding(
                callee="sqlite3.connect",
                callee_line=call.lineno,
                parameter="uri",
                parameter_owner=f"{owner_name}",
                caller_line=getter.lineno,
                via=(owner_name,),
                sql=SqlFact(
                    kind=direct_kind[0],
                    statements=1,
                    main_only=True,
                    text_preview=direct_kind[1],
                    evidence=direct_kind[1],
                ),
            )
        elif factory is not None:
            binding = Binding(
                callee=factory[2],
                callee_line=factory[3],
                parameter="db_path",
                parameter_owner=f"{owner_name}",
                caller_line=getter.lineno,
                via=(owner_name, factory[2]),
                sql=SqlFact(
                    kind=factory[0],
                    statements=1,
                    main_only=True,
                    text_preview=factory[4],
                    evidence=factory[4],
                    permissions=("primary_database_only", "query_only_on"),
                ),
            )
        else:
            continue
        bindings.append(binding)
    status = STATUS_UNSUPPORTED if rejections else STATUS_PROVEN
    return Proof(
        "sqlite_lazy_readonly",
        status,
        (owner_name,),
        tuple(bindings),
        tuple(evidence),
        tuple(rejections),
        _PROOF_BOUNDARIES_COMMON
        + (
            "只接受字面 file: URI 或真实审计过 body 的工厂（as_uri + 唯一 mode=ro + uri=True + query_only）；动态 f-string 路径不证明",
            "未证明该属性只被本模块使用；外部赋值/反射 setattr 只按字面与 setattr 检查",
        ),
    )


# --------------------------------------------------------------------------- #
# _cursor：严格 SELECT / 只读 PRAGMA 参数证明
# --------------------------------------------------------------------------- #
def _owner_name(
    module: str,
    klass: ast.ClassDef | None,
    function: ast.AST | None,
) -> str:
    parts: list[str] = []
    if klass is not None:
        parts.append(klass.name)
    if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
        parts.append(function.name)
    suffix = ".".join(parts)
    return f"{module}::{suffix}" if suffix else module


def _parents(tree: ast.Module) -> dict[int, ast.AST]:
    parents: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
    return parents


def _method_param(function: ast.FunctionDef) -> str | None:
    arguments = list(function.args.posonlyargs) + list(function.args.args)
    if arguments and arguments[0].arg in {"self", "cls"}:
        arguments = arguments[1:]
    if len(arguments) != 1 or function.args.vararg or function.args.kwarg:
        return None
    return arguments[0].arg


def _sql_chain_methods(
    scope: _Scope, klass: ast.ClassDef
) -> tuple[dict[str, tuple[ast.FunctionDef, str, str]], list[str]]:
    """结构发现：参数流向 *.execute() 的终结点，以及 self.<m>(param) 转发链。"""
    rejections: list[str] = []
    parents = _parents(scope.tree)
    methods = {node.name: node for node in klass.body if isinstance(node, ast.FunctionDef)}
    terminal: set[str] = set()
    edges: dict[str, set[str]] = {}
    receivers: dict[str, list[ast.expr]] = {}
    for name, function in methods.items():
        param = _method_param(function)
        if param is None:
            continue
        uses = [
            node
            for node in ast.walk(function)
            if isinstance(node, ast.Name)
            and node.id == param
            and not any(
                isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef))
                and parent is not function
                for parent in [parents.get(id(node))]
                if parent is not None
            )
        ]
        if not uses:
            continue
        is_terminal = False
        forwarded: set[str] = set()
        bad = False
        for node in uses:
            parent = parents.get(id(node))
            if not isinstance(parent, ast.Call):
                bad = True
                break
            if not isinstance(parent.func, ast.Attribute):
                bad = True
                break
            attr = parent.func.attr
            if attr in {"executemany", "executescript"}:
                rejections.append(f"{name}: uses {attr} (multi-statement/parameterized sink)")
                bad = True
                break
            if attr == "execute" and parent.args and parent.args[0] is node:
                is_terminal = True
                receivers.setdefault(name, []).append(parent.func.value)
                continue
            if attr in methods and len(parent.args) == 1 and not parent.keywords:
                forwarded.add(attr)
                continue
            bad = True
            break
        if bad:
            continue
        if is_terminal and not forwarded:
            terminal.add(name)
        elif forwarded and not is_terminal:
            edges[name] = forwarded
    changed = True
    while changed:
        changed = False
        for name, targets in edges.items():
            if name not in terminal and targets & terminal:
                terminal.add(name)
                changed = True
    chain: dict[str, tuple[ast.FunctionDef, str, str]] = {}
    for name, targets in edges.items():
        if name in terminal:
            resolved = sorted(target for target in targets if target in terminal)
            if len(resolved) != 1:
                rejections.append(f"{name}: forwards to multiple sinks {sorted(targets)}")
                continue
            chain[name] = (methods[name], _method_param(methods[name]) or "", resolved[0])
    for name in terminal:
        chain[name] = (methods[name], _method_param(methods[name]) or "", "")
    return chain, rejections


@dataclass(frozen=True)
class _ReadonlyChainFacts:
    """已证 readonly query chain 的有界事实（供 whole-tree preflight 复用）。

    只记录「链方法调用点 + 链方法内终结 execute(param)」这些具体 AST call 节点；
    receiver 的只读性仍然未知（caller-owned），这里只把 SQL 文本事实接进 preflight，
    不给 unknown generic receiver 开任何新权限。
    """

    class_name: str
    method_name: str
    connection_property: str
    call_ids: frozenset[int]
    proven_calls: int
    chain: dict[str, tuple[ast.FunctionDef, str, str]]
    records: tuple[tuple[ast.Call, str, ast.FunctionDef, str, str, SqlFact, str], ...]
    chain_rejections: tuple[str, ...]
    rejections: tuple[str, ...]

    @property
    def proven(self) -> bool:
        return bool(self.call_ids) and self.proven_calls > 0


def _set_chain_exemption(tree: ast.Module, call_ids: frozenset[int] | None) -> None:
    if call_ids is None:
        if hasattr(tree, "_readonly_chain_call_ids"):
            delattr(tree, "_readonly_chain_call_ids")
    else:
        tree._readonly_chain_call_ids = call_ids  # type: ignore[attr-defined]


def _exemption_context(
    tree: ast.Module,
) -> tuple[frozenset[int], frozenset[int], frozenset[int]]:
    """当前整树豁免上下文（chain, file_export, write_connect）：cache 必须按它隔离。

    同一 function/owner 在不同豁免上下文里 native 判断结果可能不同，缓存键不能
    只用 function id，否则 candidate 临时豁免阶段的 native 结果会在 restore/final
    阶段被重放。
    """
    return (
        frozenset(getattr(tree, "_readonly_chain_call_ids", frozenset())),
        frozenset(getattr(tree, "_file_export_call_ids", frozenset())),
        frozenset(getattr(tree, "_write_connect_call_ids", frozenset())),
    )


def _set_write_connect_exemption(
    tree: ast.Module, call_ids: frozenset[int] | None
) -> None:
    """fresh destination connector 的精确调用节点豁免；只由 schema 证明登记。"""
    if call_ids is None:
        if hasattr(tree, "_write_connect_call_ids"):
            delattr(tree, "_write_connect_call_ids")
    else:
        tree._write_connect_call_ids = call_ids  # type: ignore[attr-defined]


def _proven_store_internal_call_ids(
    scope: _Scope, class_name: str, store_field: str
) -> frozenset[int]:
    """已证 _RawStore 类内部 self.<conn_field>.<method>() 的精确调用节点。

    仅限严格审计过的 store 方法 body（execute_script/read_query/transaction/
    write_connection），且 receiver 是 self.<proven field>；未审计方法 body
    （如 __del__）里的调用节点绝不能进入豁免集合。
    """
    klass = _class_lookup(scope).get(class_name)
    if klass is None:
        return frozenset()
    ids: set[int] = set()
    for method in klass.body:
        if not isinstance(method, ast.FunctionDef):
            continue
        if method.name not in _STORE_METHOD_NAMES or method.name == "__init__":
            continue
        for node in ast.walk(method):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            receiver = node.func.value
            if not isinstance(receiver, ast.Attribute) or receiver.attr != store_field:
                continue
            if not isinstance(receiver.value, ast.Name) or receiver.value.id not in {
                "self",
                "cls",
            }:
                continue
            ids.add(id(node))
    return frozenset(ids)


def _register_readonly_chain_facts(
    tree: ast.Module, facts: _ReadonlyChainFacts | None
) -> None:
    """把已证 chain 事实挂到同一棵树对象上（preflight 的所有入口共享同一份）。"""
    # 只写 chain 部分；file_export 有独立 attr，绝不在这里合并/清除。
    _set_chain_exemption(
        tree,
        facts.call_ids if facts is not None and facts.proven else frozenset(),
    )


def _readonly_subclass_closure(
    scope: _Scope, class_name: str
) -> tuple[tuple[str, int], ...]:
    """file-local ClassDef 中可解析为 class_name 的派生类（含 indirect 继承链）。

    readonly query 证明只覆盖 class_name 自己的方法体；任何 file-local 派生类都可能
    override cursor 或分派到不同 sink（也包括用父类 annotation 接收子类实例时的动态
    dispatch），因此整条继承链按 unproven call graph 处理。base 只认真实唯一的
    file-local ClassDef；base 名在 file-local 有非 import 绑定时可能是目标类的
    alias -> 同样 fail closed（用 "<unresolved>" 标注）。
    """
    module_scope = scope.inventory.module_scope_id
    class_defs: dict[str, ast.ClassDef] = {}
    for node in ast.walk(scope.tree):
        if isinstance(node, ast.ClassDef):
            class_defs.setdefault(node.name, node)
    resolvable = {
        name: node for name, node in class_defs.items() if _class_unique(scope, name) is node
    }
    edges: dict[str, list[str]] = {}
    unresolved: list[tuple[str, int]] = []
    for name, node in class_defs.items():
        if name not in resolvable:
            # 条件定义/同名多定义的 class 身份不唯一：base 指向 file-local 类名即 fail closed。
            for base in node.bases:
                base_name = (
                    base.id
                    if isinstance(base, ast.Name)
                    else base.attr
                    if isinstance(base, ast.Attribute)
                    else ""
                )
                if base_name and (base_name in class_defs or base_name == class_name):
                    unresolved.append((name, node.lineno))
            continue
        for base in node.bases:
            if isinstance(base, ast.Name):
                base_name = base.id
            elif isinstance(base, ast.Attribute):
                base_name = base.attr
            else:
                if any(
                    isinstance(item, ast.Name)
                    and (item.id in class_defs or item.id == class_name)
                    for item in ast.walk(base)
                ):
                    unresolved.append((name, node.lineno))
                continue
            if base_name in resolvable:
                edges.setdefault(name, []).append(base_name)
            elif base_name in class_defs or base_name == class_name:
                unresolved.append((name, node.lineno))
            else:
                events = scope.inventory.bindings(base_name, module_scope, value_only=True)
                if any(event.kind not in {"import", "import_from"} for event in events):
                    # Base = _Reader 这类 file-local alias 无法排除 -> fail closed。
                    unresolved.append((name, node.lineno))
    derived: dict[str, tuple[str, ...]] = {}
    changed = True
    while changed:
        changed = False
        for name, bases in edges.items():
            if name == class_name or name in derived:
                continue
            inherited = [base for base in bases if base == class_name or base in derived]
            if inherited:
                derived[name] = tuple(inherited)
                changed = True
    info: list[tuple[str, int]] = [
        (name, class_defs[name].lineno)
        for name in sorted(derived, key=lambda item: class_defs[item].lineno)
    ]
    info.extend(unresolved)
    return tuple(info)


def _readonly_chain_facts(
    scope: _Scope,
    *,
    module: str,
    class_name: str,
    method_name: str,
    connection_property: str,
) -> _ReadonlyChainFacts | None:
    """无副作用：从真实类内转发链收集已证 strict SELECT/readonly PRAGMA 的调用点。

    任何一处不确定（未知 receiver、非单值/未知 SQL、非 select/readonly_pragma、
    多语句、跨 schema、方法被当值传递/反射/重绑、executemany/executescript）
    一律返回 None —— 调用方继续跑无 context 的整树 preflight（fail closed）。
    """
    tree = scope.tree
    parents = _parents(tree)
    empty = _ReadonlyChainFacts(
        class_name=class_name,
        method_name=method_name,
        connection_property=connection_property,
        call_ids=frozenset(),
        proven_calls=0,
        chain={},
        records=(),
        chain_rejections=(),
        rejections=(),
    )
    klass = _class_unique(scope, class_name)
    if klass is None:
        return empty
    chain, chain_rejections = _sql_chain_methods(scope, klass)
    structure_rejections: list[str] = []
    # 继承链是 unproven call graph：派生类可以 override cursor sink、row/rows 或连接属性，
    # 也可能通过父类 annotation 接收子类实际值触发动态 dispatch。只要 file-local 能解析
    # 出派生关系或无法排除 alias，就不给任何 preflight 豁免（fail closed）。
    subclass_closure = _readonly_subclass_closure(scope, class_name)
    derived_names = {name for name, _line in subclass_closure}
    for name, line in subclass_closure:
        structure_rejections.append(
            f"line {line}: class {name} resolves to a subclass/alias of {class_name}; "
            "inheritance chain is an unproven cursor call graph"
        )
    if method_name not in chain or chain[method_name][2]:
        structure_rejections.append(f"{method_name} is not a terminal execute() sink")
    # 方法作为值传递 / 反射访问 / 重绑：调用点不可枚举 -> 不给任何 preflight 豁免。
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in chain:
            parent = parents.get(id(node))
            if not (isinstance(parent, ast.Call) and parent.func is node):
                structure_rejections.append(
                    f"line {node.lineno}: {node.attr} passed as a value "
                    "(call sites not enumerable)"
                )
            elif isinstance(node.ctx, ast.Store):
                structure_rejections.append(f"line {node.lineno}: {node.attr} rebound")
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in chain
        ):
            structure_rejections.append(
                f"line {node.lineno}: getattr resolves {node.args[1].value} dynamically"
            )
        if (
            isinstance(node, ast.Attribute)
            and node.attr == connection_property
            and isinstance(node.ctx, ast.Store)
        ):
            structure_rejections.append(
                f"line {node.lineno}: {connection_property} property/attribute rebound"
            )
    candidate_ids: set[int] = set()
    for function, parameter, _target in chain.values():
        for node in ast.walk(function):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute"
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == parameter
            ):
                candidate_ids.add(id(node))
    # 链方法自身的调用点（reader.row(sql) / self.row(sql)）：SQL 实参是否成立由下面
    # 的逐值分类决定；这里只是让同树 helper 解析（_resolve_patterns/_iso_producers
    # 内部会再跑一次整树 native 扫描）不被自己这条链挡住。任何未知 hole 都会让
    # 最终 facts 不可证 -> 豁免集合被撤销（fail closed）。
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in chain:
            continue
        if _receiver_class(node.func.value, scope, _enclosing_function(tree, node.lineno)) != (
            class_name
        ):
            continue
        candidate_ids.add(id(node))
    structural_ok = not chain_rejections and not structure_rejections
    call_ids: set[int] = set()
    records: list[tuple[ast.Call, str, ast.FunctionDef, str, str, SqlFact, str]] = []
    rejections: list[str] = []
    previous = getattr(tree, "_readonly_chain_call_ids", None)
    if structural_ok:
        # 同树已证的文件 artifact 调用点（_Reader.export）也必须让本轮的
        # ISO/date 解析看到；它由 _file_export_facts 独立证明，不是这里创建的权限。
        _set_chain_exemption(tree, frozenset(candidate_ids) | frozenset(previous or ()))
    try:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            name = node.func.attr
            if name not in chain:
                continue
            caller = _enclosing_function(tree, node.lineno)
            receiver_class = _receiver_class(node.func.value, scope, caller)
            if receiver_class is not None and receiver_class != class_name:
                if receiver_class in derived_names:
                    # 派生类继承的 sink 不是 class_name 自己的已证方法体；不能按方法名
                    # 与父类同名就当作同一个 readonly 调用图。
                    rejections.append(
                        f"line {node.lineno}: {name}() receiver {receiver_class} derives from "
                        f"{class_name}; inherited cursor sink is not proven readonly"
                    )
                    continue
                # 兄弟类同名方法不是目标类的 SELECT，不能混入事实；直接忽略。
                continue
            if receiver_class is None:
                rejections.append(
                    f"line {node.lineno}: {name}() receiver identity unknown "
                    f"(not {class_name})"
                )
                continue
            if len(node.args) != 1 or node.keywords or isinstance(node.args[0], ast.Starred):
                rejections.append(
                    f"line {node.lineno}: {name}() takes exactly one positional SQL arg here"
                )
                continue
            function, parameter, _target = chain[name]
            if (
                caller is not None
                and caller.name in chain
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == chain[caller.name][1]
            ):
                # 类内转发边已由外层真实调用点覆盖。
                call_ids.add(id(node))
                continue
            patterns = _resolve_patterns(node.args[0], scope, caller)
            if patterns is None:
                rejections.append(
                    f"line {node.lineno}: SQL argument of {name}() is not resolvable"
                )
                continue
            if len(patterns) > 4:
                rejections.append(
                    f"line {node.lineno}: {name}() has {len(patterns)} candidate SQL values"
                )
                continue
            caller_owner = _owner_name(module, _enclosing_class(tree, node.lineno), caller)
            for pattern in patterns:
                fact = _classify_pattern(pattern)
                if fact.kind not in {"select", "readonly_pragma"}:
                    rejections.append(
                        f"line {node.lineno}: {name}() SQL kind={fact.kind} "
                        f"({fact.evidence}) is not strict SELECT/readonly PRAGMA"
                    )
                    continue
                if fact.statements != 1:
                    rejections.append(
                        f"line {node.lineno}: {name}() passes {fact.statements} statements"
                    )
                    continue
                if not fact.main_only:
                    rejections.append(
                        f"line {node.lineno}: {name}() SQL may target a non-main schema "
                        "(mode=ro protects the primary database only)"
                    )
                    continue
                records.append(
                    (node, name, function, parameter, caller_owner, fact, pattern)
                )
                call_ids.add(id(node))
    finally:
        _set_chain_exemption(tree, previous)
    if not records:
        rejections.append("no proven SQL argument reached the cursor sink")
    exempt = structural_ok and not rejections and bool(records)
    return _ReadonlyChainFacts(
        class_name=class_name,
        method_name=method_name,
        connection_property=connection_property,
        call_ids=frozenset(candidate_ids | call_ids) if exempt else frozenset(),
        proven_calls=len(records),
        chain=chain,
        records=tuple(records),
        chain_rejections=tuple(chain_rejections) + tuple(structure_rejections),
        rejections=tuple(rejections),
    )


def prove_strict_select_cursor(
    tree: ast.Module,
    *,
    module: str,
    class_name: str,
    method_name: str = "_cursor",
    connection_property: str = "sqlite",
    project_root: Path | None = None,
    chain_facts: _ReadonlyChainFacts | None = None,
) -> Proof:
    """沿真实类内转发链收集 _cursor 的实际 SQL 参数并分类。"""
    scope = _Scope.build(tree, module)
    owner_name = f"{module}::{class_name}.{method_name}"
    export_facts = _file_export_facts(scope)
    _register_file_export_facts(tree, export_facts)
    if chain_facts is None:
        chain_facts = _readonly_chain_facts(
            scope,
            module=module,
            class_name=class_name,
            method_name=method_name,
            connection_property=connection_property,
        )
    _register_readonly_chain_facts(tree, chain_facts)
    rejections: list[str] = _tree_effect_preflight(scope)
    if export_facts is not None and not export_facts.proven:
        rejections.extend(export_facts.rejections)
    evidence: list[str] = [
        "collect call sites：_cursor 及其文件内转发方法（self.row/rows/scalar）的全部实际参数",
        "每个实际参数必须解析为单条 SELECT 或只读 PRAGMA，且只引用主 schema；未知/多值/ATTACH 全拒绝",
    ]
    bindings: list[Binding] = []
    klass = _class_unique(scope, class_name)
    if klass is None:
        rejections.append(f"class {class_name} not found or not unique in {module}")
        return Proof(
            "cursor_strict_select",
            STATUS_UNSUPPORTED,
            (owner_name,),
            (),
            tuple(evidence),
            tuple(rejections),
            _PROOF_BOUNDARIES_COMMON,
        )
    chain = chain_facts.chain
    rejections.extend(chain_facts.chain_rejections)
    cursor_param = chain.get(method_name, (None, "", ""))[1]
    call_count = 0
    rejections.extend(chain_facts.rejections)
    for node, name, function, parameter, caller_owner, fact, pattern in chain_facts.records:
        if _QID in pattern:
            evidence.append(
                f"line {node.lineno}: {name}() identifier hole comes from a structurally "
                "proven quoting helper (quote + doubled embedded quotes)"
            )
        if _ISO in pattern:
            evidence.append(
                f"line {node.lineno}: {name}() value hole comes from isoformat()/"
                "structurally proven ISO producer"
            )
        bindings.append(
            Binding(
                callee=f"{module}::{class_name}.{name}",
                callee_line=function.lineno,
                parameter=parameter,
                parameter_owner=f"{owner_name}.{cursor_param}",
                caller_line=node.lineno,
                via=(caller_owner, f"self.{name}" if name != method_name else name),
                sql=fact,
            )
        )
        call_count += 1
    if call_count == 0:
        rejections.append("no proven SQL argument reached the cursor sink")
    if export_facts is not None and export_facts.proven and export_facts.select_fact is not None:
        evidence.extend(export_facts.evidence)
        export_caller = _enclosing_function(tree, export_facts.caller_line)
        export_caller_owner = (
            f"{module}::{export_caller.name}"
            if export_caller is not None
            else f"{module}::_export_one"
        )
        bindings.append(
            Binding(
                callee=f"{module}::{class_name}.export",
                callee_line=export_facts.callee_line,
                # 真实 artifact source 是 export(table, temporary) 的 table 形参；
                # 不能冒充 _cursor 链的 sql 形参/owner。
                parameter="table",
                parameter_owner=f"{module}::{class_name}.export.table",
                caller_line=export_facts.caller_line,
                via=(export_caller_owner, "reader.export"),
                sql=export_facts.select_fact,
            )
        )
        evidence.append(
            f"line {export_facts.caller_line}: independent pandas-export SELECT from real "
            f"{module}::{class_name}.export.table bound at terminal caller "
            f"{export_caller_owner}; it is not part of the _cursor SELECT/PRAGMA chain "
            "and COPY stays a controlled file artifact (not a SQL fact)"
        )
    lazy = prove_sqlite_lazy_readonly(
        tree,
        module=module,
        class_name=class_name,
        property_name=connection_property,
        project_root=project_root,
        chain_facts=chain_facts,
    )
    if lazy.ok:
        evidence.extend(lazy.evidence)
        evidence.append(f"sqlite receiver: {lazy.owners[0]}")
    else:
        rejections.append(
            f"sqlite receiver property {connection_property} is not proven read-only: "
            + "; ".join(lazy.rejections)
        )
    receivers = {
        ast.unparse(receiver)
        for _function, _param, _target in chain.values()
        for receiver in _execute_receivers(_function)
    }
    for receiver in sorted(receivers):
        if receiver == f"self.{connection_property}":
            continue
        evidence.append(
            f"receiver {receiver}: 只读来源未由本模块证明（caller-owned），"
            "但 SQL 参数本身被证明为 strict SELECT/readonly PRAGMA，语句级不写库"
        )
    duck_owner = f"{module}::{class_name}.__init__.duck"
    evidence.append(
        f"duck 连接 owner {duck_owner} 由调用方提供（只读未证明）；duckdb.read_connection 的"
        "定义审计单独给出（见 duckdb_read_connection proof，含 RW fallback）"
    )
    status = STATUS_UNSUPPORTED if rejections else STATUS_PROVEN
    return Proof(
        "cursor_strict_select",
        status,
        (owner_name, *lazy.owners),
        tuple(bindings),
        tuple(evidence),
        tuple(rejections),
        _PROOF_BOUNDARIES_COMMON
        + (
            "文件内调用点闭包：公共转发方法（row/rows/scalar）若被模块外以未知 SQL 调用，"
            "本证明不覆盖；调用方必须把该边界传播出去",
            "DuckDB 分支的连接由 caller 传入，未证明 read_only；只证明 SQL 语句形状",
        ),
    )


def _execute_receivers(function: ast.FunctionDef) -> list[ast.expr]:
    receivers: list[ast.expr] = []
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
        ):
            receivers.append(node.func.value)
    return receivers


# --------------------------------------------------------------------------- #
# DuckDBStore.read_connection 的真实定义审计（名字/yield 不算证据）
# --------------------------------------------------------------------------- #
def prove_duckdb_read_connection(
    caller_tree: ast.Module,
    *,
    caller_module: str,
    project_root: Path,
    class_name: str = "DuckDBStore",
    method_name: str = "read_connection",
) -> Proof:
    """审计字面 import 的真实定义；connect 的 read_only 不是字面 True 就不算只读。"""
    caller_scope = _Scope.build(caller_tree, caller_module)
    module_name = "app.core.storage.duckdb_store"
    imported = any(
        entry.module == module_name and entry.name == class_name
        for entry in caller_scope.imports.values()
    )
    owners = (f"{module_name}::{class_name}.{method_name}",)
    rejections: list[str] = []
    evidence: list[str] = []
    bindings: list[Binding] = []
    if not imported:
        rejections.append(f"caller has no literal 'from {module_name} import {class_name}'")
        return Proof(
            "duckdb_read_connection",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            tuple(rejections),
            _PROOF_BOUNDARIES_COMMON,
        )
    module_path = project_root.joinpath(*module_name.split(".")).with_suffix(".py")
    if not module_path.is_file():
        rejections.append(f"real module source not found: {module_path}")
        return Proof(
            "duckdb_read_connection",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            tuple(rejections),
            _PROOF_BOUNDARIES_COMMON,
        )
    try:
        target_tree = ast.parse(module_path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as error:
        rejections.append(f"cannot parse {module_path}: {error}")
        return Proof(
            "duckdb_read_connection",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            tuple(rejections),
            _PROOF_BOUNDARIES_COMMON,
        )
    target_scope = _Scope.build(target_tree, module_name)
    klass = target_scope.classes.get(class_name)
    method = _find_method(target_scope, class_name, method_name)
    if klass is None or method is None:
        rejections.append(f"{class_name}.{method_name} not found in real module source")
        return Proof(
            "duckdb_read_connection",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            tuple(rejections),
            _PROOF_BOUNDARIES_COMMON,
        )
    found: list[tuple[ast.Call, tuple[str, ...]]] = []
    visited: set[int] = set()

    def forwarded_expression(node: ast.Call, target: ast.FunctionDef) -> str | None:
        if target.args.kwarg is None:
            return None
        keyword = next((kw for kw in node.keywords if kw.arg == "read_only"), None)
        return ast.unparse(keyword.value) if keyword is not None else None

    forwarded: list[str] = []

    def walk(function: ast.FunctionDef, via: tuple[str, ...], depth: int) -> None:
        if depth > 4 or id(function) in visited:
            return
        visited.add(id(function))
        for node in ast.walk(function):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node.func, target_scope.imports)
            if name == "duckdb.connect":
                found.append((node, via + (function.name,)))
                continue
            if (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"self"}
            ):
                target = _find_method(target_scope, class_name, node.func.attr)
                if target is not None:
                    hint = forwarded_expression(node, target)
                    if hint is not None:
                        forwarded.append(hint)
                    walk(target, via + (function.name,), depth + 1)
                continue
            if isinstance(node.func, ast.Name) and node.func.id in target_scope.functions:
                target_function = target_scope.functions[node.func.id]
                hint = forwarded_expression(node, target_function)
                if hint is not None:
                    forwarded.append(hint)
                walk(target_function, via + (function.name,), depth + 1)

    walk(method, (), 0)
    if not found:
        rejections.append("no duckdb.connect call reachable from the method")
    for call, via in found:
        read_only = next((keyword for keyword in call.keywords if keyword.arg == "read_only"), None)
        forwarded_literal = (
            forwarded[0].strip() == "True"
            if read_only is None
            and any(keyword.arg is None for keyword in call.keywords)
            and forwarded
            else False
        )
        if read_only is not None:
            expression = ast.unparse(read_only.value)
        elif forwarded:
            expression = f"**kwargs forwarded from {forwarded[0]}"
        else:
            expression = "<missing>"
        if (
            read_only is not None
            and isinstance(read_only.value, ast.Constant)
            and read_only.value.value is True
        ) or forwarded_literal:
            evidence.append(
                f"line {call.lineno}: duckdb.connect(read_only=True) via {'->'.join(via)}"
            )
            bindings.append(
                Binding(
                    callee="duckdb.connect",
                    callee_line=call.lineno,
                    parameter="read_only",
                    parameter_owner=f"{module_name}::{class_name}.{method_name}",
                    caller_line=method.lineno,
                    via=via,
                    sql=SqlFact(
                        kind="duckdb_read_only_connect",
                        statements=1,
                        text_preview=expression,
                        evidence="literal True",
                    ),
                )
            )
        elif (
            read_only is not None
            and isinstance(read_only.value, ast.Constant)
            and read_only.value.value is False
        ):
            rejections.append(
                f"line {call.lineno}: duckdb.connect(read_only=False) via {'->'.join(via)}"
            )
        else:
            rejections.append(
                f"line {call.lineno}: duckdb.connect(read_only={expression}) via "
                f"{'->'.join(via)} 不是字面 True；存在 RW fallback，不能凭名字/yield 判只读"
            )
    status = STATUS_PROVEN if evidence and not rejections else STATUS_UNSUPPORTED
    return Proof(
        "duckdb_read_connection",
        status,
        owners,
        tuple(bindings),
        tuple(evidence),
        tuple(rejections),
        _PROOF_BOUNDARIES_COMMON
        + (
            "只审计 read_connection 及其文件内 helper 的 connect 参数；不枚举调用方",
            "caller AST 只用于定位字面 import；caller 的 import 解析注册表/整树 source "
            "identity 不在本 proof 内（这是目标类方法的 readonly-sql fact，不是 "
            "whole-caller source proof）",
            "只有 read_only 字面 True 才算只读；变量/取反/异常回退都不算",
        ),
    )


# --------------------------------------------------------------------------- #
# _RawStore(conn) -> 字面 import 的 schema.py::init_duckdb_schema
# --------------------------------------------------------------------------- #
@dataclass
class _StoreClassSpec:
    class_name: str
    field: str
    methods: dict[str, ast.FunctionDef]
    sql_params: dict[str, str]


def _target_arg(call: ast.Call, *, keywords: tuple[str, ...] = ()) -> ast.expr | None:
    if any(keyword.arg is None for keyword in call.keywords):
        return None
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        return None
    if len(call.args) > 1:
        return None
    if call.args:
        return call.args[0]
    selected = [keyword.value for keyword in call.keywords if keyword.arg in keywords]
    return selected[0] if len(selected) == 1 and len(call.keywords) == 1 else None


def _init_field(klass: ast.ClassDef) -> tuple[str, str] | None:
    inits = [
        node for node in klass.body if isinstance(node, ast.FunctionDef) and node.name == "__init__"
    ]
    if len(inits) != 1:
        return None
    init = inits[0]
    params = [argument.arg for argument in init.args.args]
    if len(params) != 2 or init.args.vararg or init.args.kwarg or init.args.kwonlyargs:
        return None
    field_name = ""
    for statement in init.body:
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            continue
        value: ast.expr | None = None
        targets: list[ast.expr] = []
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign):
            targets, value = [statement.target], statement.value
        else:
            return None
        for target in targets:
            if not (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
            ):
                return None
            if field_name and field_name != target.attr:
                return None
            if not (isinstance(value, ast.Name) and value.id == params[1]):
                return None
            field_name = target.attr
    return (field_name, params[1]) if field_name else None


def _method_param_names(function: ast.FunctionDef) -> list[str] | None:
    arguments = list(function.args.posonlyargs) + list(function.args.args)
    if arguments and arguments[0].arg in {"self", "cls"}:
        arguments = arguments[1:]
    if function.args.vararg or function.args.kwarg or function.args.kwonlyargs:
        return None
    return [argument.arg for argument in arguments]


def _class_lookup(scope: _Scope) -> dict[str, ast.ClassDef]:
    """模块内任意层级（含函数内嵌套类）的唯一类定义；重名视为不可审计。"""
    raw: dict[str, list[ast.ClassDef]] = {}
    for node in ast.walk(scope.tree):
        if isinstance(node, ast.ClassDef):
            raw.setdefault(node.name, []).append(node)
    return {name: nodes[0] for name, nodes in raw.items() if len(nodes) == 1}


_STORE_METHOD_NAMES = frozenset(
    {"__init__", "execute_script", "read_query", "transaction", "write_connection"}
)
_STORE_CONTEXT_METHOD_NAMES = frozenset({"transaction", "write_connection"})


def _plain_store_field_literal(value: ast.expr | None) -> bool:
    """类体里额外允许的只有 literal data field / annotation，不是运行期逻辑。"""
    if value is None:
        return True
    return isinstance(value, ast.Constant) and (
        isinstance(value.value, (str, int, float, bool)) or value.value is None
    )


# canonical contextmanager 的身份不仅由装饰器 import 事件决定：写/删下面这些
# namespace/function/class slot 都能替换运行期真实 decorator，证明必须失效。
_CONTEXTMANAGER_WRITE_SLOTS = _FUNCTION_IDENTITY_SLOTS


def _contextlib_path(expr: ast.expr, subst: dict[str, ast.expr] | None = None) -> str | None:
    """精确 receiver 路径；helper 形参按实际实参替换（有界）。"""
    if subst and isinstance(expr, ast.Name) and expr.id in subst:
        return _contextlib_path(subst[expr.id], None)
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        base = _contextlib_path(expr.value, subst)
        return f"{base}.{expr.attr}" if base is not None else None
    if isinstance(expr, ast.Subscript):
        base = _contextlib_path(expr.value, subst)
        if (
            base is not None
            and isinstance(expr.slice, ast.Constant)
            and isinstance(expr.slice.value, str)
        ):
            return f"{base}[{expr.slice.value!r}]"
    return None


def _contextlib_namespace_helpers(tree: ast.Module) -> dict[str, tuple[list[str], ast.expr]]:
    """file-local getter：唯一 Return 且无其它语句的函数 -> (形参, 返回表达式)。"""
    helpers: dict[str, tuple[list[str], ast.expr]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.decorator_list:
            continue
        if node.args.vararg or node.args.kwarg or node.args.kwonlyargs:
            continue
        params = [argument.arg for argument in node.args.posonlyargs + node.args.args]
        returns = [item for item in node.body if isinstance(item, ast.Return)]
        others = [
            item
            for item in node.body
            if not isinstance(item, (ast.Return, ast.Expr))
        ]
        if len(returns) == 1 and not others and isinstance(returns[0].value, ast.expr):
            helpers[node.name] = (params, returns[0].value)
    return helpers


def _contextlib_namespace_value(
    expr: ast.expr,
    aliases: set[str],
    helpers: dict[str, tuple[list[str], ast.expr]],
    subst: dict[str, ast.expr] | None = None,
    depth: int = 0,
) -> bool:
    """表达式是否受控 contextlib namespace（module / __dict__ / vars / helper 返回）。"""
    if depth > 4:
        return False
    if subst and isinstance(expr, ast.Name) and expr.id in subst:
        return _contextlib_namespace_value(expr, aliases, helpers, None, depth)
    path = _contextlib_path(expr, subst)
    if path is not None and path in aliases:
        return True
    if isinstance(expr, ast.Attribute):
        return expr.attr == "__dict__" and _contextlib_namespace_value(
            expr.value, aliases, helpers, subst, depth + 1
        )
    if not isinstance(expr, ast.Call) or expr.keywords:
        return False
    func = expr.func
    if not isinstance(func, ast.Name):
        return False
    if func.id == "vars" and len(expr.args) == 1:
        return _contextlib_namespace_value(
            expr.args[0], aliases, helpers, subst, depth + 1
        )
    if func.id == "getattr" and len(expr.args) == 2:
        slot = expr.args[1]
        return (
            isinstance(slot, ast.Constant)
            and slot.value == "__dict__"
            and _contextlib_namespace_value(
                expr.args[0], aliases, helpers, subst, depth + 1
            )
        )
    helper = helpers.get(func.id)
    if helper is None or len(expr.args) != len(helper[0]):
        return False
    merged = dict(subst or {})
    merged.update(zip(helper[0], expr.args, strict=True))
    return _contextlib_namespace_value(helper[1], aliases, helpers, merged, depth + 1)


def _contextlib_namespace_aliases(scope: _Scope, root: str) -> set[str]:
    """root 及其受控 alias（Name / tuple 位置 / dict 字面量 / attribute field / getter）。

    只沿 “module namespace / __dict__ / vars()/getattr() / file-local getter”
    的值来源做有界不动点；普通 data mapping（literal dict 等）不并入，避免误杀。
    """
    aliases = {root}
    helpers = _contextlib_namespace_helpers(scope.tree)
    changed = True
    while changed:
        changed = False
        for node in ast.walk(scope.tree):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = list(node.targets), node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            if value is None:
                continue
            if (
                len(targets) == 1
                and isinstance(targets[0], (ast.Tuple, ast.List))
                and isinstance(value, (ast.Tuple, ast.List))
                and len(targets[0].elts) == len(value.elts)
                and not any(isinstance(item, ast.Starred) for item in value.elts)
            ):
                pairs = list(zip(targets[0].elts, value.elts, strict=True))
            else:
                pairs = [(target, value) for target in targets]
            for target, source in pairs:
                if isinstance(source, ast.Dict):
                    base = _contextlib_path(target)
                    if base is None:
                        continue
                    for key, item in zip(source.keys, source.values, strict=True):
                        if (
                            isinstance(key, ast.Constant)
                            and isinstance(key.value, str)
                            and _contextlib_namespace_value(
                                item, aliases, helpers
                            )
                        ):
                            path = f"{base}[{key.value!r}]"
                            if path not in aliases:
                                aliases.add(path)
                                changed = True
                    continue
                path = _contextlib_path(target)
                if path is None or path in aliases:
                    continue
                if _contextlib_namespace_value(source, aliases, helpers):
                    aliases.add(path)
                    changed = True
    return aliases


def _contextlib_namespace_pollution(scope: _Scope, roots: set[str]) -> str | None:
    """任一 contextlib namespace 成员写/删/未知 key 都让 canonical decorator 失效。

    mutation.base 可能是 import 名、受控 alias、__dict__/vars() slot，也可能是
    已被替换的 contextmanager 成员本身；写/删 "contextmanager" 成员时即使 receiver
    provenance 丢失（dynamic/unknown）也不可证（B1 型别名）。普通 data mapping
    （literal_collection）的其它字段写不受影响。
    """
    aliases: set[str] = set()
    for root in roots:
        aliases |= _contextlib_namespace_aliases(scope, root)
    helpers = _contextlib_namespace_helpers(scope.tree)
    slots = set(aliases)
    for alias in aliases:
        slots |= {
            f"{alias}.__dict__",
            f"vars({alias})",
            f'getattr({alias}, "__dict__")',
        }

    def rooted(base: str) -> bool:
        if base in slots:
            return True
        for alias in aliases:
            if base.startswith(alias + ".") or base.startswith(alias + "["):
                return True
            if base.startswith(f"vars({alias})") or base.startswith(f"getattr({alias},"):
                return True
        return False

    for mutation in scope.inventory.mutations():
        # 1) member 名本身：任何对 contextmanager 的写/删/更新都不可证，
        #    不依赖 base 仍可归因（B1 的 alias 已丢 source provenance）。
        if mutation.name == "contextmanager":
            return f"contextlib.contextmanager member is written/deleted: {mutation.target}"
        controlled = rooted(mutation.base)
        if not controlled and mutation.receiver_kind in {"import_module", "native_namespace"}:
            controlled = (mutation.source_kind or "").split(".")[0] == "contextlib"
        if not controlled and mutation.name is None:
            # 未知 key 经 dict/attribute 字面路径承载的 namespace alias（base 已失去
            # source provenance）也按 source expression 的真实结构判定。
            target = mutation.node
            controlled = (
                isinstance(target, ast.Subscript)
                and _contextlib_namespace_value(target.value, aliases, helpers)
            ) or (
                isinstance(target, ast.Call)
                and isinstance(target.func, ast.Attribute)
                and _contextlib_namespace_value(target.func.value, aliases, helpers)
            )
        if not controlled:
            continue
        # 2) 未知 key（setattr/动态下标/update payload）可能命中 contextmanager。
        if mutation.name is None:
            return f"unknown-key namespace write can target contextmanager: {mutation.target}"
        # 3) 替换 namespace/函数/类描述符会改变真实 decorator 的调用身份。
        if mutation.name in _CONTEXTMANAGER_WRITE_SLOTS:
            return f"contextlib namespace slot {mutation.name!r} is written: {mutation.target}"
    return None


def _canonical_contextmanager_decorator(
    scope: _Scope, decorator: ast.expr
) -> tuple[bool, str]:
    """只认真实 contextlib.contextmanager（module attribute 或 from-import alias）。

    装饰器由运行期调用，函数 body 的 yield 形态不能证明装饰器身份：call 形态、
    composed decorator、fake import、rebind、namespace patch 一律 Unsupported。
    """
    if isinstance(decorator, ast.Name):
        if _sys_modules_mutated(scope):
            return False, f"decorator @{decorator.id} contextlib source is mutated"
        if not _module_import_event(scope, decorator.id, "contextlib", "contextmanager"):
            return False, (
                f"decorator @{decorator.id} is not the real from-import "
                "contextlib.contextmanager"
            )
        pollution = _contextlib_namespace_pollution(scope, {decorator.id})
        if pollution is not None:
            return False, f"decorator @{decorator.id}: {pollution}"
        return True, ""
    if isinstance(decorator, ast.Attribute):
        if decorator.attr != "contextmanager" or not isinstance(decorator.value, ast.Name):
            return False, (
                f"decorator @{ast.unparse(decorator)} is not canonical "
                "contextlib.contextmanager"
            )
        root = decorator.value.id
        if not _module_import_event(scope, root, "contextlib", "contextlib"):
            return False, (
                f"decorator @{root}.contextmanager root is not a literal contextlib import"
            )
        if _sys_modules_mutated(scope):
            return False, "contextlib.contextmanager namespace is patched/unknown"
        pollution = _contextlib_namespace_pollution(scope, {root})
        if pollution is not None:
            return False, f"decorator @{root}.contextmanager: {pollution}"
        return True, ""
    return False, (
        f"decorator {ast.unparse(decorator)!r} is not canonical contextlib.contextmanager"
    )


def _audit_store_class_body(
    scope: _Scope, klass: ast.ClassDef, class_name: str
) -> list[str]:
    """强 ClassSpec：只允许已审计方法 + literal data fields/annotations。

    额外方法（含 destructor/dunder/async）都能携带真实 RW SQL 或替换运行时
    行为，禁止进入 pass-through 证明；装饰器只允许 transaction/write_connection
    上唯一的 canonical contextlib.contextmanager。
    """
    rejections: list[str] = []
    seen: set[str] = set()
    for node in klass.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if isinstance(node, ast.FunctionDef):
            name = node.name
            if name not in _STORE_METHOD_NAMES:
                rejections.append(
                    f"{class_name}.{name} is not an audited pass-through method"
                )
                continue
            if name in seen:
                rejections.append(f"{class_name}.{name} is defined more than once")
            seen.add(name)
            if name in _STORE_CONTEXT_METHOD_NAMES:
                decorators = list(node.decorator_list)
                if not decorators:
                    continue
                if len(decorators) != 1:
                    rejections.append(
                        f"{class_name}.{name} has {len(decorators)} decorators; only one "
                        "canonical contextlib.contextmanager is audited"
                    )
                    continue
                ok, note = _canonical_contextmanager_decorator(scope, decorators[0])
                if not ok:
                    rejections.append(f"{class_name}.{name}: {note}")
                continue
            if node.decorator_list:
                rejections.append(
                    f"{class_name}.{name} is decorated; only undecorated pass-through "
                    "is audited"
                )
            continue
        if isinstance(node, ast.AsyncFunctionDef):
            rejections.append(
                f"{class_name}.{node.name} is async; store method runtime behavior not audited"
            )
            continue
        if isinstance(node, ast.AnnAssign):
            if not isinstance(node.target, ast.Name) or not _plain_store_field_literal(
                node.value
            ):
                rejections.append(
                    f"{class_name} body {ast.unparse(node)!r} is not a plain literal "
                    "data field/annotation"
                )
            continue
        if isinstance(node, ast.Assign):
            if (
                len(node.targets) != 1
                or not isinstance(node.targets[0], ast.Name)
                or not _plain_store_field_literal(node.value)
            ):
                rejections.append(
                    f"{class_name} body {ast.unparse(node)!r} is not a plain literal data field"
                )
            continue
        rejections.append(
            f"{class_name} body node {type(node).__name__} is not an audited method "
            "or literal data field"
        )
    return rejections


def _audit_store_class(
    scope: _Scope, class_name: str, module: str
) -> tuple[_StoreClassSpec | None, list[str]]:
    """实际 store 类必须是纯 pass-through：__init__ 只存 conn，方法不改写 SQL。

    方法集合严格限定为 __init__/execute_script/read_query/transaction/
    write_connection；额外方法/dunder/async、field rebind、非 literal 类体节点
    一律 Unsupported。transaction/write_connection 的装饰器必须是唯一 canonical
    contextlib.contextmanager（或为空），函数 body 本身不是运行时行为证明。
    """
    rejections: list[str] = []
    klass = _class_lookup(scope).get(class_name)
    if klass is None:
        return None, [f"store class {class_name} not found in {module}"]
    # class 声明期语义：metaclass/class keywords 会让 `_RawStore(conn)` 实际调用
    # 自定义 __call__ 返回另一个对象（可携带未审计的 DML/DDL）；class decorator
    # 同样能把类对象整体替换。当前合法 store 只有 bare class，全部不建模即拒绝。
    if klass.keywords:
        rejections.append(
            f"{class_name} class keywords/metaclass are not audited: "
            f"{[ast.unparse(keyword) for keyword in klass.keywords]}"
        )
    if klass.decorator_list:
        rejections.append(
            f"{class_name} class decorators may replace the class object: "
            f"{[ast.unparse(decorator) for decorator in klass.decorator_list]}"
        )
    if klass.bases:
        rejections.append(
            f"{class_name} inherits {[ast.unparse(base) for base in klass.bases]}; inheritance not audited"
        )
    rejections.extend(_audit_store_class_body(scope, klass, class_name))
    field_spec = _init_field(klass)
    if field_spec is None:
        return None, rejections + [
            f"{class_name}.__init__ is not a single self.<field> = conn binding"
        ]
    field_name, _param = field_spec
    for node in klass.body:
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        if any(isinstance(target, ast.Name) and target.id == field_name for target in targets):
            rejections.append(
                f"{class_name} class body rebinds the pass-through field {field_name}"
            )
    methods = {
        node.name: node
        for node in klass.body
        if isinstance(node, ast.FunctionDef) and node.name not in {"__init__"}
    }
    if (
        any(node.name == "__init__" for node in klass.body if isinstance(node, ast.FunctionDef))
        and not field_name
    ):
        return None, rejections + [f"{class_name}.__init__ field not proven"]
    sql_params: dict[str, str] = {}

    def statements(function: ast.FunctionDef) -> list[ast.stmt]:
        return [
            statement
            for statement in function.body
            if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant))
        ]

    def self_field(call: ast.Call, method: str) -> bool:
        if not isinstance(call.func, ast.Attribute):
            return False
        receiver = call.func.value
        return (
            call.func.attr == "execute"
            and isinstance(receiver, ast.Attribute)
            and isinstance(receiver.value, ast.Name)
            and receiver.value.id == "self"
            and receiver.attr == field_name
        )

    execute_script = methods.get("execute_script")
    if execute_script is None:
        rejections.append(f"{class_name}.execute_script missing")
    else:
        params = _method_param_names(execute_script)
        body = statements(execute_script)
        if params is None or len(params) != 1:
            rejections.append(f"{class_name}.execute_script signature not a single SQL parameter")
        elif (
            len(body) != 1
            or not isinstance(body[0], ast.Expr)
            or not isinstance(body[0].value, ast.Call)
        ):
            rejections.append(
                f"{class_name}.execute_script body is not exactly self.conn.execute(sql)"
            )
        else:
            call = body[0].value
            if not self_field(call, "execute_script") or len(call.args) != 1 or call.keywords:
                rejections.append(
                    f"{class_name}.execute_script rewrites/passes extra SQL arguments"
                )
            elif not (isinstance(call.args[0], ast.Name) and call.args[0].id == params[0]):
                rejections.append(
                    f"{class_name}.execute_script does not execute the exact sql parameter"
                )
            else:
                sql_params["execute_script"] = params[0]

    read_query = methods.get("read_query")
    if read_query is None:
        rejections.append(f"{class_name}.read_query missing")
    else:
        params = _method_param_names(read_query)
        body = statements(read_query)
        if params is None or len(params) != 2:
            rejections.append(f"{class_name}.read_query signature not (sql, params)")
        elif len(body) != 1 or not isinstance(body[0], ast.Return) or body[0].value is None:
            rejections.append(f"{class_name}.read_query body is not a single return")
        else:
            value = body[0].value
            fetchall = (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Attribute)
                and value.func.attr == "fetchall"
                and not value.args
                and not value.keywords
            )
            execute = value.func.value if fetchall else None
            if not fetchall or not isinstance(execute, ast.Call):
                rejections.append(
                    f"{class_name}.read_query is not self.conn.execute(...).fetchall()"
                )
            elif not self_field(execute, "read_query"):
                rejections.append(f"{class_name}.read_query uses a non-conn sink")
            elif not execute.args or not (
                isinstance(execute.args[0], ast.Name) and execute.args[0].id == params[0]
            ):
                rejections.append(
                    f"{class_name}.read_query does not execute the exact sql parameter"
                )
            else:
                sql_params["read_query"] = params[0]

    for name in ("transaction", "write_connection"):
        function = methods.get(name)
        if function is None:
            rejections.append(f"{class_name}.{name} missing")
            continue
        params = _method_param_names(function)
        body = statements(function)
        yields = [
            statement.value
            for statement in body
            if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Yield)
        ]
        valid_yield = (
            len(yields) == 1
            and isinstance(yields[0].value, ast.Attribute)
            and isinstance(yields[0].value.value, ast.Name)
            and yields[0].value.value.id == "self"
            and yields[0].value.attr == field_name
        )
        if params != [] or len(body) != 1 or not valid_yield:
            rejections.append(
                f"{class_name}.{name} is not a pure 'yield self.{field_name}' context manager"
            )
    if rejections:
        return None, rejections
    return _StoreClassSpec(class_name, field_name, methods, sql_params), []


def _proven_env_get(scope: _Scope, expr: ast.expr) -> tuple[bool, list[str]]:
    """有界 environment retrieval：os.environ.get / os.getenv 的 literal key。

    只证明返回值是非 capability 的环境字符串/已证常量 default；不做
    os.environ 别名/handoff，不把任意 env map 当 data。canonical module/alias
    literal import、无 rebind、无 environ/getenv member 写入才成立。
    """
    evidence: list[str] = []
    if not isinstance(expr, ast.Call):
        return False, ["environment retrieval is not a call"]
    func = expr.func
    getter = ""
    root: ast.expr | None = None
    imported_getenv = ""
    if (
        isinstance(func, ast.Attribute)
        and func.attr == "get"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "environ"
    ):
        root = func.value.value
        getter = "os.environ.get"
    elif isinstance(func, ast.Attribute) and func.attr == "getenv":
        root = func.value
        getter = "os.getenv"
    elif isinstance(func, ast.Name):
        imported_getenv = func.id
        getter = "os.getenv"
    if not getter:
        return False, ["environment retrieval is not os.environ.get/os.getenv"]
    if imported_getenv:
        entry = scope.imports.get(imported_getenv)
        if not (
            entry is not None
            and entry.module == "os"
            and entry.name == "getenv"
            and _module_import_event(scope, imported_getenv, "os", "getenv")
        ):
            return False, [
                f"environment getter {imported_getenv!r} is not a clean literal os.getenv import"
            ]
        env_root = imported_getenv
    else:
        assert isinstance(root, ast.Name)
        if not _module_import_event(scope, root.id, "os", "os"):
            return False, [
                f"environment source {root.id!r} is not a clean literal os import"
            ]
        env_root = root.id
    for mutation in scope.inventory.mutations():
        if mutation.base == env_root and mutation.name in {None, "environ", "getenv"}:
            return False, [f"environment source {env_root!r} is rebound/patched"]
    if expr.keywords or not expr.args:
        return False, [f"{getter} argument shape is not literal positional key"]
    key = expr.args[0]
    if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
        return False, [f"{getter} key is not a literal string"]
    if len(expr.args) > 2:
        return False, [f"{getter} has unexpected extra positional arguments"]
    if len(expr.args) == 2:
        default = expr.args[1]
        if not (
            isinstance(default, ast.Constant)
            and isinstance(default.value, (str, int, float, bool))
        ) and not (isinstance(default, ast.Constant) and default.value is None):
            return False, [f"{getter} default is not a proven non-capability constant"]
        default_note = f" default {ast.unparse(default)} is a literal non-capability constant"
    else:
        default_note = " missing key yields non-capability None"
    evidence.append(
        f"{getter}({key.value!r}) literal environment key; returned value is an "
        f"environment string or non-capability{default_note}"
    )
    return True, evidence


def _connect_config_non_capability(
    scope: _Scope, function: ast.FunctionDef | ast.AsyncFunctionDef | None, value: ast.expr
) -> tuple[bool, list[str]]:
    """duckdb.connect(config=...) 的有限证明：只允许 env 字符串/常量组成的 dict。"""
    evidence: list[str] = []
    rejections: list[str] = []

    def non_capability(expr: ast.expr, depth: int) -> bool:
        if depth > 4:
            rejections.append("connect config value alias depth exceeded")
            return False
        if isinstance(expr, ast.Constant) and (
            isinstance(expr.value, (str, int, float, bool)) or expr.value is None
        ):
            return True
        if isinstance(expr, ast.Call):
            ok, env_evidence = _proven_env_get(scope, expr)
            if ok:
                evidence.extend(env_evidence)
                return True
            rejections.extend(env_evidence)
            return False
        if isinstance(expr, ast.Name):
            events = _name_events(scope, expr.id, function)
            if len(events) != 1 or events[0].value_node is None:
                rejections.append(
                    f"connect config value {expr.id!r} binding is not unique/known"
                )
                return False
            if events[0].conditional or events[0].unproven:
                rejections.append(
                    f"connect config value {expr.id!r} binding is conditional/unproven"
                )
                return False
            return non_capability(events[0].value_node, depth + 1)
        rejections.append(
            f"connect config value {ast.unparse(expr)!r} is not env/constant data"
        )
        return False

    if isinstance(value, ast.Name):
        events = _name_events(scope, value.id, function)
        if len(events) != 1 or events[0].value_node is None:
            return False, [f"connect config {value.id!r} binding is not unique/known"]
        if events[0].conditional or events[0].unproven:
            return False, [f"connect config {value.id!r} binding is conditional/unproven"]
        value = events[0].value_node
    if not isinstance(value, ast.Dict):
        return False, ["connect config is not a literal dict"]
    for key, entry in zip(value.keys, value.values, strict=False):
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            rejections.append("connect config key is not a literal string")
            continue
        if not non_capability(entry, 0):
            rejections.append(f"connect config key {key.value!r} is capability/unknown")
    return (not rejections), _dedupe(evidence)


def _resolve_write_connect(
    scope: _Scope,
    conn_expr: ast.expr,
    call_line: int,
    caller_module: str,
    extra_exempt_ids: frozenset[int] = frozenset(),
) -> tuple[bool, list[str], list[str]]:
    """证明 conn 来自只写 fresh destination：read_only=False 且 dest.exists() 先抛错。"""
    rejections: list[str] = []
    evidence: list[str] = []
    function = _enclosing_function(scope.tree, call_line)
    if function is None:
        return (
            False,
            [],
            ["store construction is not inside a function; fresh destination unproven"],
        )
    if _name_events(scope, "Path", function):
        return False, [], ["caller function locally shadows/redefines Path"]
    if isinstance(conn_expr, ast.Name):
        events = _name_events(scope, conn_expr.id, function)
        values = [event.value_node for event in events if event.value_node is not None]
        if len(events) != 1 or len(values) != 1 or events[0].unproven:
            return (
                False,
                [],
                [
                    f"conn name {conn_expr.id} has {len(values)} assignments; connection provenance unproven"
                ],
            )
        conn_expr = values[0]
    dest_node: ast.Name | None = None
    read_only_ok = False
    connect_line = conn_expr.lineno
    connector_body_line = 0
    connect_node: ast.Call | None = None
    if isinstance(conn_expr, ast.Call) and isinstance(conn_expr.func, ast.Name):
        if _name_events(scope, conn_expr.func.id, function):
            return False, [], [f"caller function locally shadows connector {conn_expr.func.id}"]
        local = scope.functions.get(conn_expr.func.id)
        if local is not None:
            parameters = [
                argument.arg for argument in local.args.posonlyargs + local.args.args
            ]
            if isinstance(local, ast.AsyncFunctionDef):
                rejections.append(
                    f"{local.name} is async; connector runtime behavior not audited"
                )
            if local.decorator_list:
                rejections.append(
                    f"{local.name} is decorated "
                    f"{[ast.unparse(item) for item in local.decorator_list]}; "
                    "connector runtime behavior is not its bare body"
                )
            definition_events = [
                event
                for event in _name_events(scope, local.name, None)
                if event.kind == "def"
            ]
            if len(definition_events) != 1 or definition_events[0].node is not local:
                rejections.append(f"{local.name} definition identity is not unique/unpatched")
            for parameter in parameters:
                events = _name_events(scope, parameter, local)
                if len(events) != 1 or events[0].kind != "param":
                    rejections.append(
                        f"{local.name} parameter {parameter} is rebound/not a plain parameter"
                    )
            if (
                len(parameters) != 2
                or local.args.vararg
                or local.args.kwarg
                or local.args.kwonlyargs
            ):
                rejections.append(f"{local.name} signature is not (path, read_only)")
            else:
                if conn_expr.args and isinstance(conn_expr.args[0], ast.Name):
                    dest_node = conn_expr.args[0]
                keyword = next(
                    (item for item in conn_expr.keywords if item.arg == parameters[1]), None
                )
                if keyword is None and len(conn_expr.args) >= 2:
                    keyword_value: ast.expr | None = conn_expr.args[1]
                else:
                    keyword_value = keyword.value if keyword is not None else None
                if (
                    keyword_value is not None
                    and isinstance(keyword_value, ast.Constant)
                    and keyword_value.value is False
                ):
                    read_only_ok = True
                returns = [node for node in ast.walk(local) if isinstance(node, ast.Return)]
                if len(returns) != 1 or not isinstance(returns[0].value, ast.Call):
                    rejections.append(f"{local.name} is not a single duckdb.connect return")
                else:
                    connect = returns[0].value
                    connect_node = connect
                    connector_body_line = connect.lineno
                    if _call_name(connect.func, scope.imports) != "duckdb.connect":
                        rejections.append(f"{local.name} does not call duckdb.connect")
                    read_keyword = next(
                        (item for item in connect.keywords if item.arg == "read_only"), None
                    )
                    if not (
                        read_keyword is not None
                        and isinstance(read_keyword.value, ast.Name)
                        and read_keyword.value.id == parameters[1]
                    ):
                        rejections.append(f"{local.name} does not forward read_only unchanged")
                    first = connect.args[0] if connect.args else None
                    path_name = ""
                    if isinstance(first, ast.Name):
                        path_name = first.id
                    elif (
                        isinstance(first, ast.Call)
                        and isinstance(first.func, ast.Name)
                        and first.func.id == "str"
                        and first.args
                        and isinstance(first.args[0], ast.Name)
                    ):
                        path_name = first.args[0].id
                    if path_name != parameters[0]:
                        rejections.append(f"{local.name} connect path is not its path parameter")
                    if connect_node is not None:
                        for keyword in connect_node.keywords:
                            if keyword.arg == "read_only":
                                continue
                            if keyword.arg == "config":
                                ok, config_evidence = _connect_config_non_capability(
                                    scope, local, keyword.value
                                )
                                evidence.extend(config_evidence)
                                if not ok:
                                    rejections.append(
                                        f"{local.name} connect config is capability/unknown"
                                    )
                                continue
                            rejections.append(
                                f"{local.name} connect has unexpected keyword "
                                f"{keyword.arg!r}"
                            )
    elif isinstance(conn_expr, ast.Call) and isinstance(conn_expr.func, ast.Attribute):
        if _call_name(conn_expr.func, scope.imports) != "duckdb.connect":
            rejections.append("conn is not duckdb.connect")
        elif not _unpatched_call(conn_expr.func, scope, "duckdb.connect"):
            rejections.append("duckdb.connect native identity is patched")
        else:
            connect_node = conn_expr
            connector_body_line = conn_expr.lineno
            if conn_expr.args and isinstance(conn_expr.args[0], ast.Name):
                dest_node = conn_expr.args[0]
            keyword = next((item for item in conn_expr.keywords if item.arg == "read_only"), None)
            read_only_ok = bool(
                keyword is not None
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is False
            )
            for item in conn_expr.keywords:
                if item.arg in {"read_only", "config"}:
                    if item.arg == "config":
                        ok, config_evidence = _connect_config_non_capability(
                            scope, function, item.value
                        )
                        evidence.extend(config_evidence)
                        if not ok:
                            rejections.append("conn connect config is capability/unknown")
                    continue
                rejections.append(f"conn connect has unexpected keyword {item.arg!r}")
    else:
        rejections.append("conn expression is not a local connector/duckdb.connect")
    if not read_only_ok:
        rejections.append("connection is not opened with a literal read_only=False")
    if dest_node is None:
        rejections.append("destination expression is not a simple Name")
        return False, evidence, rejections
    guarded = False
    guard_line = 0
    for statement in function.body:
        if not isinstance(statement, ast.If):
            continue
        test = statement.test
        if not (
            isinstance(test, ast.Call)
            and not test.args
            and not test.keywords
            and isinstance(test.func, ast.Attribute)
            and test.func.attr == "exists"
            and isinstance(test.func.value, ast.Name)
            and test.func.value.id == dest_node.id
        ):
            continue
        body = [
            item
            for item in statement.body
            if not (isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant))
        ]
        if (
            statement.lineno < connect_line
            and not statement.orelse
            and len(body) == 1
            and isinstance(body[0], ast.Raise)
        ):
            guarded = True
            guard_line = statement.lineno
    if not guarded:
        rejections.append(
            f"no 'if {dest_node.id}.exists(): raise' before connect; destination may already exist"
        )
    dest_events = _name_events(scope, dest_node.id, function)
    if len(dest_events) != 1:
        rejections.append(f"destination {dest_node.id} binding is not unique")
    else:
        dest_value = dest_events[0].value_node
        if not (
            isinstance(dest_value, ast.Call)
            and isinstance(dest_value.func, ast.Name)
            and dest_value.func.id == "Path"
            and not _name_tainted(scope, "Path")
        ):
            rejections.append(
                f"destination {dest_node.id} is not bound from the real imported Path(...)"
            )
        if dest_events[0].conditional or dest_events[0].unproven:
            rejections.append(f"destination {dest_node.id} binding is conditional/unproven")
    stores = [
        node.lineno
        for node in ast.walk(function)
        if isinstance(node, ast.Name)
        and node.id == dest_node.id
        and isinstance(node.ctx, ast.Store)
        and node.lineno < connect_line
    ]
    if len(stores) != 1 or stores[0] >= guard_line:
        rejections.append(
            f"destination {dest_node.id} identity is not one assignment before guard: {stores}"
        )
    deletes = [
        node.lineno
        for node in ast.walk(function)
        if isinstance(node, ast.Delete)
        and any(
            isinstance(target, ast.Name) and target.id == dest_node.id for target in node.targets
        )
    ]
    if deletes:
        rejections.append(f"destination {dest_node.id} deleted before connect: {deletes}")
    if connect_node is not None and not rejections:
        # native identity 只在精确 connector 调用节点已知且其余形状已证后检查：
        # 该节点的 capability 实参（env config）不构成 duckdb.connect 被 patch 的
        # 证据；豁免仅限这一个 node，其它 duckdb.connect 写入/重绑仍会失败。
        previous = getattr(scope.tree, "_write_connect_call_ids", None)
        trial = (
            frozenset(previous or frozenset())
            | extra_exempt_ids
            | {id(connect_node)}
        )
        _set_write_connect_exemption(scope.tree, trial)
        try:
            patched = _attribute_patched(
                scope, "duckdb", {"connect"}
            ) or _sys_modules_mutated(scope)
        finally:
            _set_write_connect_exemption(scope.tree, previous)
        if patched:
            rejections.append("duckdb.connect / sys.modules native identity is patched")
        else:
            _set_write_connect_exemption(scope.tree, trial)
            evidence.append(
                f"duckdb.connect native identity checked with only the proven call node "
                f"line {connect_node.lineno} exempted"
            )
    if not rejections:
        evidence.append(
            f"fresh_destination: line {guard_line} 'if {dest_node.id}.exists(): raise' dominates "
            f"line {connect_line} connector call (duckdb.connect body line {connector_body_line}, "
            "read_only=False)"
        )
    return (not rejections), evidence, rejections


def _enclosing_with(parents: dict[int, ast.AST], node: ast.AST) -> ast.With | None:
    current = parents.get(id(node))
    steps = 0
    while current is not None and steps < 12:
        if isinstance(current, ast.With):
            return current
        current = parents.get(id(current))
        steps += 1
    return None


def _audit_schema_function(
    schema_scope: _Scope,
    function: ast.FunctionDef,
    store_param: str,
    class_spec: _StoreClassSpec,
    caller_module: str,
    *,
    depth: int = 0,
    visited: frozenset[int] = frozenset(),
) -> tuple[list[Binding], list[str], list[str], list[str]]:
    """递归审计 schema 函数内 store.read_query/execute_script 的真实参数绑定。"""
    bindings: list[Binding] = []
    rejections: list[str] = []
    evidence: list[str] = []
    boundaries: list[str] = []
    if depth > 3 or id(function) in visited:
        return bindings, ["schema helper recursion exceeded/cycled"], evidence, boundaries
    visited = visited | {id(function)}
    parents = _parents(schema_scope.tree)
    schema_owner = f"{schema_scope.module}::{function.name}"

    def sql_argument(call: ast.Call) -> ast.expr | None:
        if any(keyword.arg is None for keyword in call.keywords):
            return None
        if any(isinstance(arg, ast.Starred) for arg in call.args):
            return None
        if len(call.args) == 1 and not call.keywords:
            return call.args[0]
        if not call.args:
            selected = [
                keyword.value
                for keyword in call.keywords
                if keyword.arg in {"sql", "script", "query"}
            ]
            if len(selected) == 1 and len(call.keywords) == 1:
                return selected[0]
        return None

    for node in ast.walk(function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node is not function:
            # store 闭包逃逸到嵌套函数：调用时机不可见，拒绝。
            for inner in ast.walk(node):
                if isinstance(inner, ast.Name) and inner.id == store_param:
                    rejections.append(
                        f"line {inner.lineno}: store escapes into nested function {node.name}"
                    )
            continue
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == store_param
        ):
            method = func.attr
            if method in {"read_query", "execute_script"}:
                argument = sql_argument(node)
                if argument is None:
                    rejections.append(
                        f"line {node.lineno}: {method} SQL argument shape not audited"
                    )
                    continue
                patterns = _resolve_patterns(argument, schema_scope, function)
                if patterns is None or len(patterns) != 1:
                    rejections.append(
                        f"line {node.lineno}: {method} actual SQL argument not a single literal"
                    )
                    continue
                fact = _classify_pattern(patterns[0])
                expected = "select" if method == "read_query" else "ddl_script"
                allowed = fact.kind == expected or (
                    method == "execute_script" and fact.kind == "ddl" and fact.statements == 1
                )
                if not allowed:
                    rejections.append(
                        f"line {node.lineno}: schema {method} SQL kind={fact.kind} "
                        f"({fact.evidence}) is not {expected}"
                    )
                    continue
                if method == "read_query" and fact.statements != 1:
                    rejections.append(
                        f"line {node.lineno}: read_query passes {fact.statements} statements"
                    )
                    continue
                class_method = class_spec.methods.get(method)
                parameter = class_spec.sql_params.get(method, "sql")
                bindings.append(
                    Binding(
                        callee=f"{schema_scope.module}::{function.name} -> store.{method}",
                        callee_line=class_method.lineno
                        if class_method is not None
                        else function.lineno,
                        parameter=parameter,
                        parameter_owner=(
                            f"{caller_module}::{class_spec.class_name}.{method}.{parameter}"
                        ),
                        caller_line=node.lineno,
                        via=(schema_owner, f"store.{method}"),
                        sql=fact,
                    )
                )
                continue
            if method in {"transaction", "write_connection"}:
                with_node = _enclosing_with(parents, node)
                if with_node is None:
                    rejections.append(f"line {node.lineno}: {method}() not used in a with block")
                    continue
                conn_name = ""
                if with_node.items and with_node.items[0].optional_vars is not None:
                    optional = with_node.items[0].optional_vars
                    if isinstance(optional, ast.Name):
                        conn_name = optional.id
                if not conn_name:
                    rejections.append(
                        f"line {node.lineno}: {method}() context value not bound to a Name"
                    )
                    continue
                if _missing_method_before(
                    schema_scope, function, store_param, class_spec, node.lineno
                ):
                    evidence.append(
                        f"{schema_owner}: line {node.lineno} {method}() unreachable because a "
                        "preceding store method is absent on the real class (raises AttributeError)"
                    )
                    continue
                (
                    conn_bindings,
                    conn_rejections,
                    conn_evidence,
                ) = _audit_connection_body(
                    schema_scope,
                    function,
                    with_node,
                    conn_name,
                    f"{schema_owner}.{conn_name}",
                    "fresh_destination",
                )
                bindings.extend(conn_bindings)
                rejections.extend(conn_rejections)
                evidence.extend(conn_evidence)
                continue
            if method == "_assert_simple_identifier":
                if method in class_spec.methods:
                    rejections.append(
                        "store._assert_simple_identifier defined on actual store; body not audited"
                    )
                else:
                    evidence.append(
                        f"line {node.lineno}: store.{method} absent on actual {class_spec.class_name}; "
                        "call raises AttributeError before any SQL"
                    )
                continue
            if method not in class_spec.methods:
                evidence.append(
                    f"line {node.lineno}: store.{method} absent on actual {class_spec.class_name}; "
                    "call raises AttributeError before any SQL"
                )
                continue
            rejections.append(f"line {node.lineno}: store method {method} not audited")
            continue
        if (
            isinstance(func, ast.Name)
            and func.id in schema_scope.functions
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == store_param
        ):
            helper = schema_scope.functions[func.id]
            helper_params = [
                argument.arg for argument in helper.args.posonlyargs + helper.args.args
            ]
            if not helper_params or helper.args.vararg or helper.args.kwarg:
                rejections.append(f"line {node.lineno}: helper {func.id} signature not audited")
                continue
            node_bindings, node_rejections, node_evidence, node_boundaries = _audit_schema_function(
                schema_scope,
                helper,
                helper_params[0],
                class_spec,
                caller_module,
                depth=depth + 1,
                visited=visited,
            )
            for binding in node_bindings:
                bindings.append(
                    Binding(
                        callee=binding.callee,
                        callee_line=binding.callee_line,
                        parameter=binding.parameter,
                        parameter_owner=binding.parameter_owner,
                        caller_line=binding.caller_line,
                        via=(schema_owner, f"{func.id}(store)", *binding.via),
                        sql=binding.sql,
                    )
                )
            rejections.extend(node_rejections)
            evidence.extend(node_evidence)
            boundaries.extend(node_boundaries)
            continue
    # store 只能作为 store.<method>/helper(store) 使用，其它形态视为逃逸。
    for node in ast.walk(function):
        if not (isinstance(node, ast.Name) and node.id == store_param):
            continue
        parent = parents.get(id(node))
        if isinstance(parent, ast.Attribute) and parent.value is node:
            grand = parents.get(id(parent))
            if isinstance(grand, ast.Call) and grand.func is parent:
                continue
        if (
            isinstance(parent, ast.Call)
            and node in parent.args
            and isinstance(parent.func, ast.Name)
            and parent.func.id in schema_scope.functions
            and parent.args
            and parent.args[0] is node
        ):
            continue
        rejections.append(
            f"line {node.lineno}: store parameter escapes to "
            f"{type(parent).__name__} / unknown helper"
        )
    rejections.extend(_audit_unproven_sql_sinks(schema_scope, function, store_param, class_spec))
    cap_rejections, cap_evidence = _audit_call_capabilities(
        schema_scope, function, store_param, parents
    )
    rejections.extend(cap_rejections)
    evidence.extend(cap_evidence)
    return bindings, rejections, evidence, boundaries


def prove_schema_init_fresh_store(
    caller_tree: ast.Module,
    *,
    caller_module: str,
    project_root: Path,
    function_name: str = "init_duckdb_schema",
    schema_module: str = "app.core.storage.schema",
) -> Proof:
    """字面 import + real module source + fresh-only destination 的 schema 初始化证明。"""
    caller_scope = _Scope.build(caller_tree, caller_module)
    rejections: list[str] = []
    target = f"{schema_module}.{function_name}"
    owners = (f"{schema_module}::{function_name}",)
    evidence: list[str] = []
    boundaries: list[str] = list(_PROOF_BOUNDARIES_COMMON)
    bindings: list[Binding] = []
    imported = any(
        entry.module == schema_module and entry.name == function_name
        for entry in caller_scope.imports.values()
    )
    if not imported and not any(
        entry.module == schema_module and entry.name is None
        for entry in caller_scope.imports.values()
    ):
        return Proof(
            "fresh_only_schema_init",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            (f"no literal import of {schema_module}.{function_name}",),
            tuple(boundaries),
        )
    import_locals = [
        local
        for local, entry in caller_scope.imports.items()
        if entry.module == schema_module and entry.name == function_name
    ]
    if len(import_locals) != 1:
        return Proof(
            "fresh_only_schema_init",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            (f"schema function import is not a single literal alias: {import_locals}",),
            tuple(boundaries),
        )
    if any(name in _raw_assignments(caller_tree) for name in import_locals):
        return Proof(
            "fresh_only_schema_init",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            ("caller rebinds the imported schema function name",),
            tuple(boundaries),
        )
    if any(
        isinstance(node, ast.FunctionDef) and node.name in import_locals
        for node in ast.walk(caller_tree)
    ):
        return Proof(
            "fresh_only_schema_init",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            ("caller locally shadows the imported schema function name",),
            tuple(boundaries),
        )
    if not _module_import_event(caller_scope, import_locals[0], schema_module, function_name):
        return Proof(
            "fresh_only_schema_init",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            ("schema function name is not a clean literal import binding",),
            tuple(boundaries),
        )
    for required in ("Path", "duckdb"):
        entry = caller_scope.imports.get(required)
        if entry is None or _name_tainted(caller_scope, required):
            return Proof(
                "fresh_only_schema_init",
                STATUS_UNSUPPORTED,
                owners,
                (),
                (),
                (f"caller import/module {required!r} is missing or patched/rebound",),
                tuple(boundaries),
            )
    connect_events = [
        event for event in _name_events(caller_scope, "_connect", None) if event.kind == "def"
    ]
    undecorated_connect = (
        len(connect_events) == 1
        and isinstance(connect_events[0].node, ast.FunctionDef)
        and not connect_events[0].node.decorator_list
    )
    if not undecorated_connect or _name_tainted(caller_scope, "_connect"):
        return Proof(
            "fresh_only_schema_init",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            (
                "local _connect function identity is not a unique/unpatched bare function "
                "(decorated/async/rebound connectors are not their source body)",
            ),
            tuple(boundaries),
        )
    call_sites = [
        node
        for node in ast.walk(caller_tree)
        if isinstance(node, ast.Call) and _call_name(node.func, caller_scope.imports) == target
    ]
    if not call_sites:
        return Proof(
            "fresh_only_schema_init",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            (f"no call to {target} in {caller_module}",),
            tuple(boundaries),
        )
    schema_path = project_root.joinpath(*schema_module.split(".")).with_suffix(".py")
    if not schema_path.is_file():
        return Proof(
            "fresh_only_schema_init",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            (f"real schema module source not found: {schema_path}",),
            tuple(boundaries),
        )
    try:
        schema_tree = ast.parse(schema_path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as error:
        return Proof(
            "fresh_only_schema_init",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            (f"cannot parse {schema_path}: {error}",),
            tuple(boundaries),
        )
    schema_scope = _Scope.build(schema_tree, schema_module)
    rejections.extend(_tree_effect_preflight(schema_scope))
    schema_function = schema_scope.functions.get(function_name)
    if schema_function is None:
        return Proof(
            "fresh_only_schema_init",
            STATUS_UNSUPPORTED,
            owners,
            (),
            (),
            (f"{schema_module}.{function_name} not found in real module source",),
            tuple(boundaries),
        )
    parameters = [
        argument.arg for argument in schema_function.args.posonlyargs + schema_function.args.args
    ]
    if (
        len(parameters) != 1
        or schema_function.args.vararg
        or schema_function.args.kwarg
        or schema_function.args.kwonlyargs
        or any(default is not None for default in schema_function.args.defaults)
    ):
        rejections.append(f"{function_name} must take exactly one plain store parameter")
    else:
        store_param = parameters[0]
        for call in call_sites:
            argument = _target_arg(call, keywords=("store",))
            if argument is None:
                rejections.append(f"line {call.lineno}: {function_name} call shape not audited")
                continue
            if not (isinstance(argument, ast.Call) and isinstance(argument.func, ast.Name)):
                rejections.append(
                    f"line {call.lineno}: store argument is not a local class instantiation"
                )
                continue
            class_name = argument.func.id
            if class_name not in _class_lookup(caller_scope):
                rejections.append(
                    f"line {call.lineno}: store class {class_name} not defined in caller module"
                )
                continue
            if (
                len(argument.args) != 1
                or argument.keywords
                or isinstance(argument.args[0], ast.Starred)
            ):
                rejections.append(
                    f"line {call.lineno}: {class_name}() constructor shape not audited"
                )
                continue
            class_spec, class_rejections = _audit_store_class(
                caller_scope, class_name, caller_module
            )
            rejections.extend(class_rejections)
            if class_spec is None:
                continue
            store_call_ids = _proven_store_internal_call_ids(
                caller_scope, class_name, class_spec.field
            )
            fresh_ok, fresh_evidence, fresh_rejections = _resolve_write_connect(
                caller_scope,
                argument.args[0],
                call.lineno,
                caller_module,
                store_call_ids,
            )
            rejections.extend(fresh_rejections)
            evidence.extend(fresh_evidence)
            if not fresh_ok:
                continue
            evidence.append(
                f"store class {caller_module}::{class_name}: __init__ stores conn; "
                f"execute_script/read_query/transaction pass through self.{class_spec.field}"
            )
            previous = getattr(caller_tree, "_write_connect_call_ids", None)
            _set_write_connect_exemption(
                caller_tree,
                frozenset(previous or ())
                | _proven_store_internal_call_ids(
                    caller_scope, class_name, class_spec.field
                ),
            )
            node_bindings, node_rejections, node_evidence, node_boundaries = _audit_schema_function(
                schema_scope, schema_function, store_param, class_spec, caller_module
            )
            bindings.extend(node_bindings)
            rejections.extend(node_rejections)
            evidence.extend(node_evidence)
            boundaries.extend(node_boundaries)
    # 整树 preflight 在精确 fresh destination connector 节点已证后才运行：只豁免
    # 该节点，未知 native effect/其它 duckdb.connect 重绑仍在入口失败。
    rejections.extend(_tree_effect_preflight(caller_scope))
    script_bindings = [
        binding for binding in bindings if binding.callee.endswith("store.execute_script")
    ]
    query_bindings = [
        binding for binding in bindings if binding.callee.endswith("store.read_query")
    ]
    if not script_bindings:
        rejections.append("no proven execute_script DDL argument reached the real schema function")
    if not query_bindings:
        rejections.append("no proven read_query SELECT argument reached the real schema function")
    if any(binding.sql.kind != "select" for binding in query_bindings):
        rejections.append("schema read_query contains a non-SELECT argument")
    grounded = [
        binding
        for binding in bindings
        if binding.sql.kind in {"dml", "ddl"}
        and binding.sql.targets
        and "fresh_destination" in binding.sql.permissions
    ]
    if not grounded:
        rejections.append(
            "no grounded write schema evidence: need literal target + fresh destination "
            "binding for at least one DML/DDL fact"
        )
    else:
        evidence.append(
            f"grounded schema writes: {len(grounded)} DML/DDL facts carry literal targets "
            "and fresh_destination permission"
        )
    boundaries.append(
        f"{schema_module}.{function_name} 的 transaction()/write_connection() 裸连接体不逐条证明；"
        "只拒绝字面 ATTACH/COPY/未知语句，fresh-only 目的地限定其风险"
    )
    boundaries.append(
        f"只证明 {caller_module} 里这一次 store 绑定；schema 函数的其它调用方（真实 DuckDBStore）不在本证明内"
    )
    status = STATUS_PROVEN if not rejections else STATUS_UNSUPPORTED
    return Proof(
        "fresh_only_schema_init",
        status,
        owners,
        tuple(bindings),
        tuple(_dedupe(evidence)),
        tuple(rejections),
        tuple(boundaries),
    )


def _missing_method_before(
    schema_scope: _Scope,
    function: ast.FunctionDef,
    store_param: str,
    class_spec: _StoreClassSpec,
    before_line: int,
) -> bool:
    """真实类上不存在的方法调用会先抛 AttributeError；其后同一 try 内语句不可达。"""
    for node in ast.walk(function):
        if not isinstance(node, ast.Try) or not (
            node.lineno <= before_line <= (node.end_lineno or 0)
        ):
            continue
        for inner in ast.walk(node):
            if not (isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute)):
                continue
            if not (
                isinstance(inner.func.value, ast.Name)
                and inner.func.value.id == store_param
                and inner.lineno < before_line
            ):
                continue
            method = inner.func.attr
            if method in class_spec.methods:
                continue
            if method in {"read_query", "execute_script", "transaction", "write_connection"}:
                continue
            # 实际 _RawStore 没有该方法且无 __getattr__：调用必然 AttributeError。
            if method in {"_assert_simple_identifier"}:
                return True
    return False


def _audit_connection_body(
    schema_scope: _Scope,
    function: ast.FunctionDef,
    with_node: ast.With,
    conn_name: str,
    parameter_owner: str,
    permission: str,
) -> tuple[list[Binding], list[str], list[str]]:
    """穷尽一个 transaction/write_connection 体内可达 conn 的 execute 与 conn helper。"""
    bindings: list[Binding] = []
    rejections: list[str] = []
    evidence: list[str] = []
    seen: set[int] = set()

    def scan(nodes: list[ast.stmt], param: str, owner_name: str, depth: int) -> None:
        if depth > 3:
            rejections.append(f"{parameter_owner}: conn helper recursion exceeded")
            return
        for statement in nodes:
            for node in ast.walk(statement):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id == param
                ):
                    if func.attr != "execute":
                        rejections.append(
                            f"line {node.lineno}: raw {param}.{func.attr} is not audited"
                        )
                        continue
                    if id(node) in seen:
                        continue
                    seen.add(id(node))
                    argument = node.args[0] if node.args else None
                    if argument is None:
                        rejections.append(f"line {node.lineno}: conn.execute without SQL argument")
                        continue
                    patterns = _resolve_patterns(argument, schema_scope, function)
                    if not patterns:
                        rejections.append(
                            f"line {node.lineno}: conn.execute SQL is not statically resolvable"
                        )
                        continue
                    for pattern in patterns:
                        if _UNKNOWN in pattern:
                            rejections.append(
                                f"line {node.lineno}: conn.execute has a dynamic/unknown SQL hole"
                            )
                            continue
                        fact = _classify_pattern(pattern)
                        if fact.kind in {
                            "attach",
                            "file_write",
                            "unknown",
                            "multi_statement",
                            "write",
                        }:
                            rejections.append(
                                f"line {node.lineno}: conn.execute kind={fact.kind} is refused"
                            )
                            continue
                        if fact.kind == "dml":
                            if not fact.main_only or not fact.targets:
                                rejections.append(
                                    f"line {node.lineno}: DML target/schema not proven "
                                    f"({fact.targets or '<none>'})"
                                )
                                continue
                            if fact.operation not in {"insert"} and not fact.has_where:
                                rejections.append(
                                    f"line {node.lineno}: {fact.operation} on {fact.targets} "
                                    "has no bounded WHERE"
                                )
                                continue
                        if fact.kind == "ddl" and (not fact.main_only or not fact.targets):
                            rejections.append(f"line {node.lineno}: DDL target/schema not proven")
                            continue
                        bindings.append(
                            Binding(
                                callee=f"{schema_scope.module}::{owner_name} -> {param}.execute",
                                callee_line=node.lineno,
                                parameter="sql",
                                parameter_owner=parameter_owner,
                                caller_line=node.lineno,
                                via=(f"{schema_scope.module}::{owner_name}",),
                                sql=SqlFact(
                                    kind=fact.kind,
                                    statements=fact.statements,
                                    main_only=fact.main_only,
                                    text_preview=fact.text_preview,
                                    text_length=fact.text_length,
                                    evidence=fact.evidence,
                                    operation=fact.operation,
                                    targets=fact.targets,
                                    has_where=fact.has_where,
                                    permissions=(permission,),
                                ),
                            )
                        )
                elif (
                    isinstance(func, ast.Name)
                    and func.id in schema_scope.functions
                    and node.args
                    and isinstance(node.args[0], ast.Name)
                    and node.args[0].id == param
                ):
                    helper = schema_scope.functions[func.id]
                    helper_params = [
                        argument.arg for argument in helper.args.posonlyargs + helper.args.args
                    ]
                    if len(helper_params) != 1 or helper.args.vararg or helper.args.kwarg:
                        rejections.append(
                            f"line {node.lineno}: conn helper {func.id} signature not audited"
                        )
                        continue
                    scan(helper.body, helper_params[0], f"{owner_name}->{helper.name}", depth + 1)

    aliases = {conn_name}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(function):
            value: ast.expr | None = None
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign) and node.lineno >= with_node.lineno:
                targets, value = node.targets, node.value
            elif (
                isinstance(node, ast.AnnAssign)
                and node.value is not None
                and node.lineno >= with_node.lineno
            ) or (isinstance(node, ast.NamedExpr) and node.lineno >= with_node.lineno):
                targets, value = [node.target], node.value
            if not isinstance(value, ast.Name) or value.id not in aliases:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in aliases:
                    aliases.add(target.id)
                    changed = True
    scope_id = schema_scope.inventory.scope_id_of(function)
    for alias in sorted(aliases):
        if alias == conn_name:
            continue
        events = schema_scope.inventory.bindings(alias, scope_id)
        if len(events) != 1:
            rejections.append(
                f"line {with_node.lineno}: conn alias {alias} is not a unique binding"
            )
        elif any(event.unproven for event in events):
            rejections.append(f"conn alias {alias} has unproven binding")
    # 只审计该 with body 内真实可达语句：factory 只返回 connection 对象，不能
    # 推断 with 结束后 conn 仍 open；body 外再用同一 conn 必须有 file-local
    # keep-alive 证据，否则 Unsupported（SQL clause 本身不证明连接存活）。
    scoped_statements = list(with_node.body)
    with_context = with_node.items[0].context_expr if with_node.items else None
    store_base = (
        with_context.func.value.id
        if isinstance(with_context, ast.Call)
        and isinstance(with_context.func, ast.Attribute)
        and isinstance(with_context.func.value, ast.Name)
        and with_context.func.attr in {"transaction", "write_connection"}
        else None
    )

    def _is_store_capability_with(candidate: ast.With) -> bool:
        if len(candidate.items) != 1:
            return False
        context = candidate.items[0].context_expr
        return (
            isinstance(context, ast.Call)
            and isinstance(context.func, ast.Attribute)
            and isinstance(context.func.value, ast.Name)
            and context.func.attr in {"transaction", "write_connection"}
            and (store_base is None or context.func.value.id == store_base)
        )

    other_withs = [
        item
        for item in ast.walk(function)
        if isinstance(item, ast.With)
        and item is not with_node
        and any(
            isinstance(binding.optional_vars, ast.Name)
            and binding.optional_vars.id == conn_name
            for binding in item.items
        )
        and _is_store_capability_with(item)
    ]
    # 该 with 连接能力的 Name alias 闭包（c = conn; m = conn.execute; ...）：
    # 只要 live DB capability 在 with 外被使用（不限 DML/不限 conn 原名）即 Unsupported。
    capability_names = set(aliases)
    changed = True
    while changed:
        changed = False
        for item in ast.walk(function):
            targets_list: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(item, ast.Assign):
                targets_list, value = list(item.targets), item.value
            elif isinstance(item, (ast.AnnAssign, ast.NamedExpr)) and item.value is not None:
                targets_list, value = [item.target], item.value
            else:
                continue
            if not any(
                isinstance(name_node, ast.Name) and name_node.id in capability_names
                for name_node in ast.walk(value)
            ):
                continue
            for target in targets_list:
                for name_node in ast.walk(target):
                    if isinstance(name_node, ast.Name) and name_node.id not in capability_names:
                        capability_names.add(name_node.id)
                        changed = True
    with_end = with_node.end_lineno or with_node.lineno
    lifetime_reported: set[str] = set()
    for node in ast.walk(function):
        if not isinstance(node, ast.Name) or node.id not in capability_names:
            continue
        if node.lineno <= with_end:
            continue
        owned_elsewhere = any(
            (other.lineno or 0) <= node.lineno <= (other.end_lineno or 0) for other in other_withs
        )
        if owned_elsewhere:
            continue
        if node.id in lifetime_reported:
            continue
        lifetime_reported.add(node.id)
        rejections.append(
            f"line {node.lineno}: {conn_name} used after its transaction/with context ended "
            "without file-local keep-alive evidence"
        )
    for alias in sorted(aliases):
        scan(scoped_statements, alias, function.name, 0)
    dml = sum(1 for binding in bindings if binding.sql.kind == "dml")
    ddl = sum(1 for binding in bindings if binding.sql.kind == "ddl")
    if bindings:
        evidence.append(
            f"{parameter_owner}: audited {len(bindings)} literal conn statements "
            f"(dml={dml}, ddl={ddl}); every target/schema/bounded-WHERE fact recorded"
        )
    return bindings, rejections, evidence


_SQL_SINK_METHODS = frozenset(
    {
        "execute",
        "executemany",
        "execute_many",
        "query",
        "read_query",
        "execute_script",
        "executescript",
    }
)


def _danger_sql_patterns(patterns: list[str] | None) -> bool:
    if patterns is None:
        return True
    for pattern in patterns:
        if _UNKNOWN in pattern:
            return True
        fact = _classify_pattern(pattern)
        if fact.kind in {"attach", "file_write", "write", "multi_statement", "dml", "ddl"}:
            return True
    return False


_PURE_BUILTINS = frozenset(
    {
        "len",
        "str",
        "int",
        "float",
        "bool",
        "repr",
        "sorted",
        "list",
        "dict",
        "tuple",
        "set",
        "format",
        "text",
    }
)
# 裸 Name callee 允许的真实 builtins/异常类；其余未知来源一律 Unsupported。
_BUILTIN_CALLABLE_NAMES = frozenset(dir(_builtins))


def _sql_literal_patterns_for(argument: ast.expr, scope: _Scope, function: ast.FunctionDef) -> bool:
    patterns = _resolve_patterns(argument, scope, function)
    if patterns is None:
        return False
    for pattern in patterns:
        if _UNKNOWN in pattern:
            continue
        fact = _classify_pattern(pattern)
        if fact.kind != "unknown":
            return True
    return False


def _audit_call_capabilities(
    scope: _Scope,
    function: ast.FunctionDef,
    store_param: str,
    parents: dict[int, ast.AST],
) -> tuple[list[str], list[str]]:
    """对 function 内每个 Call 做 known SQL sink / known value helper / log-data / Unsupported 分类。"""
    rejections: list[str] = []
    evidence: list[str] = []
    bound: dict[str, list[ast.With]] = {}
    for item in ast.walk(function):
        if not (isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)):
            continue
        if not (
            isinstance(item.func.value, ast.Name)
            and item.func.value.id == store_param
            and item.func.attr in {"transaction", "write_connection"}
        ):
            continue
        with_node = _enclosing_with(parents, item)
        if with_node is None or not with_node.items:
            continue
        optional = with_node.items[0].optional_vars
        if isinstance(optional, ast.Name):
            bound.setdefault(optional.id, []).append(with_node)
    bound_names = set(bound)

    cap_returning: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name, helper in scope.functions.items():
            if name in cap_returning or name in {"init_duckdb_schema"}:
                continue
            local_caps: set[str] = set()
            for node in ast.walk(helper):
                if isinstance(node, ast.Return):
                    value = node.value
                    if (
                        isinstance(value, ast.Attribute)
                        and value.attr in _SQL_SINK_METHODS
                        and isinstance(value.value, ast.Name)
                        and (value.value.id in bound_names or value.value.id in local_caps)
                    ) or (isinstance(value, ast.Name) and value.id in local_caps):
                        cap_returning.add(name)
                        changed = True
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    value = node.value
                    if value is None:
                        continue
                    is_cap = (
                        (
                            isinstance(value, ast.Attribute)
                            and value.attr in _SQL_SINK_METHODS
                            and (
                                isinstance(value.value, ast.Name)
                                and (value.value.id in bound_names or value.value.id in local_caps)
                            )
                        )
                        or (isinstance(value, ast.Name) and value.id in local_caps)
                        or (
                            isinstance(value, ast.Call)
                            and isinstance(value.func, ast.Name)
                            and value.func.id in cap_returning
                        )
                    )
                    if is_cap:
                        for target in targets:
                            if isinstance(target, ast.Name):
                                local_caps.add(target.id)
                        changed = True
    cap_names: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in ast.walk(function):
            if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            if value is None:
                continue
            is_cap = (
                (
                    isinstance(value, ast.Attribute)
                    and value.attr in _SQL_SINK_METHODS
                    and isinstance(value.value, ast.Name)
                    and (value.value.id in bound_names or value.value.id in cap_names)
                )
                or (isinstance(value, ast.Name) and value.id in cap_names)
                or (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id in cap_returning
                )
            )
            if is_cap:
                for target in targets:
                    if isinstance(target, ast.Name) and target.id not in cap_names:
                        cap_names.add(target.id)
                        changed = True

    # Bounded capability provenance: a sink method stored in a field/container or
    # returned by a local helper is still the same capability, whatever the receiver
    # name. Unproven callee shapes may not be silently skipped just because they pass
    # a symbol rather than a literal SQL argument.
    cap_paths: set[str] = set(cap_names) | set(bound_names)
    local_classes = _class_lookup(scope)
    class_fields: dict[str, dict[str, str]] = {}
    for class_name, klass in local_classes.items():
        fields: dict[str, str] = {}
        for item in klass.body:
            if not (isinstance(item, ast.FunctionDef) and item.name == "__init__"):
                continue
            for statement in ast.walk(item):
                if not (isinstance(statement, ast.Assign) and len(statement.targets) == 1):
                    continue
                target = statement.targets[0]
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id in {"self", "cls"}
                    and isinstance(statement.value, ast.Name)
                ):
                    fields[target.attr] = statement.value.id
        class_fields[class_name] = fields
    instances: dict[str, list[tuple[str, dict[str, ast.expr]]]] = {}
    for node in ast.walk(function):
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            targets, value = [node.target], node.value
        if (
            value is None
            or not isinstance(value, ast.Call)
            or not isinstance(value.func, ast.Name)
            or value.func.id not in local_classes
        ):
            continue
        init = next(
            (
                item
                for item in local_classes[value.func.id].body
                if isinstance(item, ast.FunctionDef) and item.name == "__init__"
            ),
            None,
        )
        if init is None:
            continue
        mapping = _call_argument_bindings(init, value, skip_first=True)
        if mapping is None:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                instances.setdefault(target.id, []).append((value.func.id, mapping))

    def _field_cap(expr: ast.expr) -> bool:
        if not (isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name)):
            return False
        for class_name, mapping in instances.get(expr.value.id, ()):
            parameter = class_fields.get(class_name, {}).get(expr.attr)
            if (
                parameter is not None
                and parameter in mapping
                and _cap_value(mapping[parameter])
            ):
                return True
        return False

    def _cap_value(expr: ast.expr) -> bool:
        text = ast.unparse(expr)
        if text in cap_paths:
            return True
        if isinstance(expr, ast.Name):
            return expr.id in bound_names or expr.id in cap_names
        if isinstance(expr, ast.Attribute):
            if expr.attr in _SQL_SINK_METHODS:
                return True
            if _field_cap(expr):
                return True
            return _cap_value(expr.value)
        if isinstance(expr, ast.Subscript):
            return _cap_value(expr.value)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            return expr.func.id in cap_returning
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return any(_cap_value(element) for element in expr.elts)
        if isinstance(expr, ast.Dict):
            return any(_cap_value(value) for value in expr.values)
        if isinstance(expr, ast.IfExp):
            return _cap_value(expr.body) or _cap_value(expr.orelse)
        return False

    def _rooted_cap(expr: ast.expr) -> bool:
        text = ast.unparse(expr)
        if text in cap_paths:
            return True
        if isinstance(expr, ast.Name):
            return expr.id in bound_names or expr.id in cap_names
        if isinstance(expr, (ast.Subscript, ast.Attribute)):
            if _field_cap(expr):
                return True
            return _rooted_cap(expr.value)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            return expr.func.id in cap_returning
        if isinstance(expr, ast.IfExp):
            return _rooted_cap(expr.body) or _rooted_cap(expr.orelse)
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return any(_rooted_cap(element) for element in expr.elts)
        if isinstance(expr, ast.Dict):
            return any(_rooted_cap(value) for value in expr.values)
        return False

    changed = True
    while changed:
        changed = False
        for node in ast.walk(function):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr, ast.AugAssign)):
                targets, value = [node.target], node.value
            if value is None or not _cap_value(value):
                continue
            for target in targets:
                text = ast.unparse(target)
                if text not in cap_paths:
                    cap_paths.add(text)
                    changed = True
        for helper_name, helper in scope.functions.items():
            if helper_name in cap_returning:
                continue
            params = {
                argument.arg
                for argument in helper.args.posonlyargs + helper.args.args + helper.args.kwonlyargs
            }
            for item in ast.walk(helper):
                if not isinstance(item, ast.Return) or item.value is None:
                    continue
                value = item.value
                is_cap = (
                    isinstance(value, ast.Attribute)
                    and value.attr in _SQL_SINK_METHODS
                    and isinstance(value.value, ast.Name)
                    and value.value.id in params
                ) or (isinstance(value, ast.Name) and value.id in params)
                if is_cap:
                    cap_returning.add(helper_name)
                    changed = True
                    break

    def is_cap_expr(expr: ast.expr) -> bool:
        return _rooted_cap(expr)

    def benign_helper(helper: ast.FunctionDef, seen: frozenset[str] = frozenset()) -> bool:
        if helper.name in seen:
            return False
        for node in ast.walk(helper):
            if isinstance(node, ast.Call):
                if not isinstance(node.func, ast.Name):
                    return False
                if node.func.id in _SQL_SINK_METHODS:
                    return False
                callee = scope.functions.get(node.func.id)
                if callee is None:
                    if node.func.id not in _PURE_BUILTINS:
                        return False
                elif not benign_helper(callee, seen | {helper.name}):
                    return False
            if isinstance(node, ast.Attribute) and node.attr in _SQL_SINK_METHODS:
                return False
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                for argument in node.args:
                    if isinstance(argument, ast.Name) and argument.id in {
                        a.arg for a in helper.args.args
                    }:
                        return False
        return True

    known_sink = 0
    known_value = 0
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Call):
            rejections.append(
                f"line {node.lineno}: call of a call result is not a proven benign helper"
            )
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr in _SQL_SINK_METHODS:
            known_sink += 1
            continue
        if isinstance(node.func, (ast.Attribute, ast.Subscript)) and _rooted_cap(node.func):
            rejections.append(
                f"line {node.lineno}: stored SQL method "
                f"{ast.unparse(node.func)[:60]!r} invoked indirectly is not a collected sink"
            )
            continue
        if isinstance(node.func, ast.Attribute) and _rooted_cap(node.func.value):
            rejections.append(
                f"line {node.lineno}: SQL capability attribute call is an indirect sink"
            )
            continue
        if isinstance(node.func, ast.Name) and _rooted_cap(node.func):
            rejections.append(
                f"line {node.lineno}: capability alias {node.func.id!r} invoked as "
                "callable; not a collected SQL sink"
            )
            continue
        capability_args = [argument for argument in node.args if _rooted_cap(argument)] + [
            keyword.value for keyword in node.keywords if _rooted_cap(keyword.value)
        ]
        sql_args = [
            argument
            for argument in node.args
            if not isinstance(argument, ast.Starred)
            and _sql_literal_patterns_for(argument, scope, function)
        ] + [
            keyword.value
            for keyword in node.keywords
            if _sql_literal_patterns_for(keyword.value, scope, function)
        ]
        is_store_call = isinstance(node.func, ast.Name) and any(
            isinstance(argument, ast.Name) and argument.id == store_param for argument in node.args
        )
        if store_param in [getattr(argument, "id", None) for argument in node.args]:
            continue
        if not (capability_args or sql_args or is_store_call):
            # 未知 Call path 不能因为“SQL 参数没被解析成 danger”就默认安全：
            # 本地赋值的 callable 若无法归类 callee/return，必须 fail closed。
            if isinstance(node.func, ast.Name):
                callee_name = node.func.id
                if (
                    callee_name not in scope.functions
                    and callee_name not in _PURE_BUILTINS
                    and callee_name not in _class_lookup(scope)
                    and _local_value_nodes(scope, function, callee_name)
                ):
                    rejections.append(
                        f"line {node.lineno}: callable {callee_name!r} has no file-local "
                        "callee/return classification"
                    )
            continue
        callee = scope.functions.get(node.func.id) if isinstance(node.func, ast.Name) else None
        if callee is not None and benign_helper(callee):
            known_value += 1
            continue
        if isinstance(node.func, ast.Name) and node.func.id in _PURE_BUILTINS:
            known_value += 1
            continue
        rejections.append(
            f"line {node.lineno}: call {ast.unparse(node.func)[:50]!r} receives "
            "SQL capability/literal or connection but is not a proven benign value helper"
        )
    evidence.append(
        f"{scope.module}::{function.name}: call classification "
        f"known_sql_sink={known_sink}, known_value_helper={known_value}, "
        f"unsupported={len(rejections)}"
    )
    return rejections, evidence


def _audit_unproven_sql_sinks(
    schema_scope: _Scope,
    function: ast.FunctionDef,
    store_param: str,
    class_spec: _StoreClassSpec,
) -> list[str]:
    """分离“SQL sink 是否存在”与“receiver 是否证明”：unknown/容器 receiver + danger literal 必须拒绝。"""
    rejections: list[str] = []
    parents = _parents(schema_scope.tree)
    bound: dict[str, list[ast.With]] = {}
    for node in ast.walk(function):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if not (
            isinstance(node.func.value, ast.Name)
            and node.func.value.id == store_param
            and node.func.attr in {"transaction", "write_connection"}
        ):
            continue
        with_node = _enclosing_with(parents, node)
        if with_node is None or not with_node.items:
            continue
        optional = with_node.items[0].optional_vars
        if isinstance(optional, ast.Name):
            bound.setdefault(optional.id, []).append(with_node)
    changed = True
    while changed:
        changed = False
        for node in ast.walk(function):
            value: ast.expr | None = None
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif (isinstance(node, ast.AnnAssign) and node.value is not None) or isinstance(
                node, ast.NamedExpr
            ):
                targets, value = [node.target], node.value
            if not isinstance(value, ast.Name) or value.id not in bound:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in bound:
                    bound[target.id] = list(bound[value.id])
                    changed = True
    unknown_context_names: set[str] = set()
    unknown_context_exprs: set[str] = set()
    for item in ast.walk(function):
        if not isinstance(item, ast.With):
            continue
        for binding in item.items:
            if not isinstance(binding.optional_vars, ast.Name):
                continue
            context = binding.context_expr
            is_store = (
                isinstance(context, ast.Call)
                and isinstance(context.func, ast.Attribute)
                and isinstance(context.func.value, ast.Name)
                and context.func.value.id == store_param
                and context.func.attr in {"transaction", "write_connection"}
            )
            if not is_store:
                unknown_context_names.add(binding.optional_vars.id)
                unknown_context_exprs.add(binding.optional_vars.id)

    def _uses_unknown_context(expr: ast.expr) -> bool:
        for node in ast.walk(expr):
            if isinstance(node, ast.Name) and node.id in unknown_context_names:
                return True
            if ast.unparse(node) in unknown_context_exprs:
                return True
        return False

    changed = True
    while changed:
        changed = False
        for item in ast.walk(function):
            targets_list: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(item, ast.Assign):
                targets_list, value = list(item.targets), item.value
            elif isinstance(item, (ast.AnnAssign, ast.NamedExpr)) and item.value is not None:
                targets_list, value = [item.target], item.value
            else:
                continue
            if not _uses_unknown_context(value):
                continue
            for target in targets_list:
                text = ast.unparse(target)
                if text not in unknown_context_exprs:
                    unknown_context_exprs.add(text)
                    changed = True
                for name_node in ast.walk(target):
                    if (
                        isinstance(name_node, ast.Name)
                        and name_node.id not in unknown_context_names
                    ):
                        unknown_context_names.add(name_node.id)
                        changed = True

    def _unknown_context_receiver(expr: ast.expr) -> bool:
        current = expr
        while isinstance(current, (ast.Subscript, ast.Attribute)):
            if ast.unparse(current) in unknown_context_exprs:
                return True
            current = current.value
        return isinstance(current, ast.Name) and current.id in unknown_context_names

    method_aliases: dict[str, str] = {}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(function):
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif (isinstance(node, ast.AnnAssign) and node.value is not None) or isinstance(
                node, ast.NamedExpr
            ):
                targets, value = [node.target], node.value
            if value is None:
                continue
            method: str | None = None
            if isinstance(value, ast.Attribute) and value.attr in _SQL_SINK_METHODS:
                method = value.attr
            elif isinstance(value, ast.Name) and value.id in method_aliases:
                method = method_aliases[value.id]
            if method is None:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in method_aliases:
                    method_aliases[target.id] = method
                    changed = True
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id in method_aliases:
            rejections.append(
                f"line {node.lineno}: bound SQL method alias {node.func.id!r} is an "
                "indirect sink not collected by the typed collector"
            )
            continue
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "__call__"
            and (
                (
                    isinstance(node.func.value, ast.Attribute)
                    and node.func.value.attr in _SQL_SINK_METHODS
                )
                or (isinstance(node.func.value, ast.Name) and node.func.value.id in method_aliases)
            )
        ):
            rejections.append(
                f"line {node.lineno}: SQL method __call__ is an indirect sink, not collected"
            )
            continue
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in _SQL_SINK_METHODS
            and _unknown_context_receiver(node.func.value)
        ):
            rejections.append(
                f"line {node.lineno}: SQL sink on unknown/file context connection "
                f"{ast.unparse(node.func.value)[:60]!r} is not a proven DB capability "
                "even for SELECT"
            )
            continue
        receiver: ast.expr | None = None
        method: str | None = None
        if isinstance(node.func, ast.Attribute):
            if node.func.attr not in _SQL_SINK_METHODS:
                continue
            method = node.func.attr
            receiver = node.func.value
        elif isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2:
            receiver = node.args[0]
            name_arg = node.args[1]
            method = (
                name_arg.value
                if isinstance(name_arg, ast.Constant) and isinstance(name_arg.value, str)
                else "<dynamic>"
            )
        elif (
            isinstance(node.func, ast.Call)
            and isinstance(node.func.func, ast.Attribute)
            and node.func.func.attr == "__getattribute__"
            and node.func.args
            and isinstance(node.func.args[0], ast.Constant)
            and isinstance(node.func.args[0].value, str)
        ):
            receiver = node.func.func.value
            method = node.func.args[0].value
        if receiver is None or method is None:
            continue
        if method != "<dynamic>" and method not in _SQL_SINK_METHODS:
            continue
        if isinstance(receiver, ast.Name) and receiver.id == store_param:
            continue
        if isinstance(receiver, ast.Name) and receiver.id in method_aliases:
            rejections.append(
                f"line {node.lineno}: getattr on bound SQL method alias {receiver.id!r} "
                "is an indirect sink, not collected"
            )
            continue
        argument = node.args[0] if node.args else None
        patterns = (
            _resolve_patterns(argument, schema_scope, function) if argument is not None else None
        )
        if patterns is not None and not _danger_sql_patterns(patterns):
            continue
        indirect = not isinstance(node.func, ast.Attribute)
        proven = False
        if (
            not indirect
            and method != "<dynamic>"
            and isinstance(receiver, ast.Name)
            and receiver.id in bound
        ):
            enclosing = _enclosing_with(parents, node)
            for with_node in bound[receiver.id]:
                if enclosing is with_node and with_node.lineno <= node.lineno <= (
                    with_node.end_lineno or 0
                ):
                    proven = True
                    break
        if indirect:
            proven = False
        if proven and method not in {"execute"}:
            rejections.append(
                f"line {node.lineno}: SQL sink method {method!r} on a proven conn is not "
                "collected as a typed schema fact"
            )
            continue
        if not proven:
            rejections.append(
                f"line {node.lineno}: SQL sink receiver "
                f"{ast.unparse(receiver)[:60]!r} / method {method!r} is not a proven "
                "current transaction/fresh receiver for a danger literal"
            )
    return rejections


# --------------------------------------------------------------------------- #
# 仓库内三个真实目标的便捷入口（主扫描器可 import 后用 fact/evidence 判分）
# --------------------------------------------------------------------------- #
def load_module_tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def audit_repository(project_root: Path) -> tuple[Proof, ...]:
    """对真实目标返回事实（不执行、不写库）；无法解析直接抛 ValueError。"""
    export_path = project_root / "scripts" / "export_data_package.py"
    rebuild_path = project_root / "scripts" / "rebuild_duckdb.py"
    export_tree = load_module_tree(export_path)
    rebuild_tree = load_module_tree(rebuild_path)
    return (
        prove_sqlite_lazy_readonly(
            export_tree,
            module="scripts/export_data_package.py",
            class_name="_Reader",
            property_name="sqlite",
            project_root=project_root,
        ),
        prove_strict_select_cursor(
            export_tree,
            module="scripts/export_data_package.py",
            class_name="_Reader",
            method_name="_cursor",
            project_root=project_root,
        ),
        prove_duckdb_read_connection(
            export_tree,
            caller_module="scripts/export_data_package.py",
            project_root=project_root,
        ),
        prove_schema_init_fresh_store(
            rebuild_tree,
            caller_module="scripts/rebuild_duckdb.py",
            project_root=project_root,
        ),
    )
# --------------------------------------------------------------------------- #
# 真实导出文件副作用的有界证明（task-149）
#
# _Reader.export 是真实文件 artifact 写：SQLite 分支用 pandas 读一次 strict
# SELECT 再写 parquet；DuckDB 分支用 COPY (SELECT ...) 写临时文件。COPY 不是
# readonly_sql_fact（永不进入 strict SELECT/PRAGMA 事实），所以这里只给
# 「固定方法体 + 受控 caller 新建 artifact 路径」同时成立的那一个真实
# reader.export(...) 调用点开 whole-tree effect 豁免；任何额外 SQL、裸路径、
# 未转义目的地、未知 receiver、任意 Path 目的地、写库调用一律拒绝。
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class _FileExportFacts:
    """有界文件导出事实：唯一 export 调用点 + SQLite strict SELECT + 证据。"""

    call_ids: frozenset[int]
    select_fact: SqlFact | None
    callee_line: int
    caller_line: int
    evidence: tuple[str, ...]
    rejections: tuple[str, ...]

    @property
    def proven(self) -> bool:
        return not self.rejections and self.select_fact is not None


def _export_attr(node: ast.expr | None, base: str, attr: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr
        and isinstance(node.value, ast.Name)
        and node.value.id == base
    )


def _export_name(node: ast.expr | None, value: str) -> bool:
    return isinstance(node, ast.Name) and node.id == value


def _export_constant(node: ast.expr | None, value: object) -> bool:
    return isinstance(node, ast.Constant) and node.value == value


def _export_method_statements(method: ast.FunctionDef) -> list[ast.stmt]:
    body = list(method.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    return body


def _export_sqlite_select(
    node: ast.expr, scope: _Scope, param: str
) -> tuple[SqlFact | None, str]:
    """SQLite 分支必须是 pd.read_sql_query(f"SELECT * FROM {_quoted(table)}", self.sqlite)。"""
    if not isinstance(node, ast.Call) or node.keywords:
        return None, "read_sql_query is not a positional-only call"
    if _call_name(node.func, scope.imports) != "pandas.read_sql_query":
        return None, "SQLite export reader is not canonical pandas.read_sql_query"
    if len(node.args) != 2 or not _export_attr(node.args[1], "self", "sqlite"):
        return None, "SQLite export connection is not exactly self.sqlite"
    query = node.args[0]
    if not isinstance(query, ast.JoinedStr) or len(query.values) != 2:
        return None, "SQLite export query is not a two-part f-string"
    prefix, hole = query.values
    if not isinstance(prefix, ast.Constant) or not isinstance(prefix.value, str):
        return None, "SQLite export query has a non-literal prefix"
    if prefix.value != "SELECT * FROM ":
        return None, "SQLite export query is not exactly SELECT * FROM <quoted table>"
    if not (
        isinstance(hole, ast.FormattedValue)
        and hole.format_spec is None
        and isinstance(hole.value, ast.Call)
        and len(hole.value.args) == 1
        and not hole.value.keywords
        and isinstance(hole.value.func, ast.Name)
        and hole.value.func.id in scope.quoted
        and _export_name(hole.value.args[0], param)
    ):
        return None, "SQLite export table hole is not the proven quote helper on the table parameter"
    return _classify_pattern(prefix.value + _QID), ""
def _export_duck_copy(
    assign: ast.stmt,
    call: ast.stmt,
    scope: _Scope,
    table_param: str,
    path_param: str,
) -> tuple[ast.Call | None, str]:
    """DuckDB 分支必须是 escaped temp path + 单句 COPY (SELECT * FROM quoted)。"""
    if (
        not isinstance(assign, ast.Assign)
        or len(assign.targets) != 1
        or not isinstance(assign.targets[0], ast.Name)
    ):
        return None, "DuckDB export temp path is not a single assignment"
    escaped = assign.targets[0].id
    value = assign.value
    if not (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr == "replace"
        and len(value.args) == 2
        and not value.keywords
        and _export_constant(value.args[0], "'")
        and _export_constant(value.args[1], "''")
        and isinstance(value.func.value, ast.Call)
        and isinstance(value.func.value.func, ast.Name)
        and value.func.value.func.id == "str"
        and len(value.func.value.args) == 1
        and not value.func.value.keywords
        and _export_name(value.func.value.args[0], path_param)
    ):
        return None, "DuckDB COPY destination is not a single-quote-doubling escape of temporary"
    if not (
        isinstance(call, ast.Expr)
        and isinstance(call.value, ast.Call)
        and not call.value.keywords
        and len(call.value.args) == 1
        and isinstance(call.value.func, ast.Attribute)
        and call.value.func.attr == "execute"
        and _export_attr(call.value.func.value, "self", "_duck")
    ):
        return None, "DuckDB export sink is not exactly self.execute(<single f-string>)"
    fstring = call.value.args[0]
    if not isinstance(fstring, ast.JoinedStr) or len(fstring.values) != 5:
        return None, "DuckDB COPY statement is not exactly five structural parts"
    expected_literals = (
        "COPY (SELECT * FROM ",
        ") TO '",
        "' (FORMAT PARQUET, COMPRESSION ZSTD)",
    )
    parts = fstring.values
    for index, literal in enumerate(expected_literals):
        if not _export_constant(parts[index * 2], literal):
            return None, "DuckDB COPY literal part is not the audited COPY skeleton"
        if ";" in str(literal):
            return None, "DuckDB COPY literal may add extra statements"
    table_hole, path_hole = parts[1], parts[3]
    if not (
        isinstance(table_hole, ast.FormattedValue)
        and table_hole.format_spec is None
        and isinstance(table_hole.value, ast.Call)
        and len(table_hole.value.args) == 1
        and not table_hole.value.keywords
        and isinstance(table_hole.value.func, ast.Name)
        and table_hole.value.func.id in scope.quoted
        and _export_name(table_hole.value.args[0], table_param)
    ):
        return None, "DuckDB COPY table hole is not the proven quote helper on the table parameter"
    if not (
        isinstance(path_hole, ast.FormattedValue)
        and path_hole.format_spec is None
        and _export_name(path_hole.value, escaped)
    ):
        return None, "DuckDB COPY destination is not the escaped temporary path"
    inner = _classify_pattern("SELECT * FROM " + _QID)
    if inner.kind != "select" or inner.statements != 1 or not inner.main_only:
        return None, "DuckDB COPY inner statement is not a single main-only SELECT"
    return call.value, ""
def _export_method_facts(
    method: ast.FunctionDef, scope: _Scope, rejections: list[str]
) -> tuple[SqlFact, ast.Call] | None:
    parameters = list(method.args.posonlyargs) + list(method.args.args)
    if (
        [argument.arg for argument in parameters] != ["self", "table", "temporary"]
        or method.args.vararg
        or method.args.kwarg
        or method.args.kwonlyargs
        or method.args.defaults
    ):
        rejections.append(
            "_Reader.export signature is not exactly (self, table: str, temporary: Path)"
        )
        return None
    if not (
        isinstance(parameters[1].annotation, ast.Name)
        and parameters[1].annotation.id == "str"
        and isinstance(parameters[2].annotation, ast.Name)
        and parameters[2].annotation.id == "Path"
    ):
        rejections.append("_Reader.export parameters are not annotated str/Path")
        return None
    statements = _export_method_statements(method)
    if (
        len(statements) != 3
        or not isinstance(statements[0], ast.If)
        or statements[0].orelse
        or not isinstance(statements[1], ast.Assign)
        or not isinstance(statements[2], ast.Expr)
    ):
        rejections.append(
            "_Reader.export body is not exactly [sqlite branch, escaped path, duck COPY]"
        )
        return None
    branch = statements[0]
    condition = branch.test
    if not (
        isinstance(condition, ast.Compare)
        and len(condition.ops) == 1
        and isinstance(condition.ops[0], ast.Eq)
        and _export_attr(condition.left, "self", "backend")
        and _export_constant(condition.comparators[0], "sqlite")
    ):
        rejections.append("_Reader.export does not branch on exactly self.backend == 'sqlite'")
        return None
    sqlite_body = list(branch.body)
    if not (
        sqlite_body
        and isinstance(sqlite_body[0], ast.Import)
        and len(sqlite_body[0].names) == 1
        and sqlite_body[0].names[0].name == "pandas"
        and sqlite_body[0].names[0].asname == "pd"
        and len(sqlite_body) == 4
        and isinstance(sqlite_body[1], ast.Assign)
        and isinstance(sqlite_body[2], ast.Expr)
        and isinstance(sqlite_body[3], ast.Return)
        and sqlite_body[3].value is None
    ):
        rejections.append(
            "_Reader.export sqlite branch is not exactly [import pandas, read, to_parquet, return]"
        )
        return None
    read_assign = sqlite_body[1]
    if (
        len(read_assign.targets) != 1
        or not isinstance(read_assign.targets[0], ast.Name)
        or not isinstance(sqlite_body[2].value, ast.Call)
    ):
        rejections.append("_Reader.export sqlite read/parquet shape is not the bounded form")
        return None
    frame = read_assign.targets[0].id
    select_fact, problem = _export_sqlite_select(read_assign.value, scope, "table")
    if problem:
        rejections.append("_Reader.export sqlite read rejected: " + problem)
        return None
    parquet = sqlite_body[2].value
    keyword_map = {keyword.arg: keyword.value for keyword in parquet.keywords}
    if not (
        _export_attr(parquet.func, frame, "to_parquet")
        and len(parquet.args) == 1
        and _export_name(parquet.args[0], "temporary")
        and set(keyword_map) == {"compression", "index"}
        and _export_constant(keyword_map["compression"], "zstd")
        and _export_constant(keyword_map["index"], False)
    ):
        rejections.append(
            "_Reader.export parquet write is not frame.to_parquet(temporary, zstd, index=False)"
        )
        return None
    duck_call, problem = _export_duck_copy(
        statements[1], statements[2], scope, "table", "temporary"
    )
    if duck_call is None:
        rejections.append("_Reader.export duck COPY rejected: " + problem)
        return None
    return select_fact, duck_call
def _export_caller_destination_facts(
    function: ast.FunctionDef,
    scope: _Scope,
    rejections: list[str],
) -> tuple[ast.Call, str, ast.Call, tuple[ast.Call, ...]] | None:
    parameters = list(function.args.posonlyargs) + list(function.args.args)
    if (
        [argument.arg for argument in parameters] != ["reader", "spec", "root"]
        or function.args.vararg
        or function.args.kwarg
        or function.args.kwonlyargs
        or function.args.defaults
    ):
        rejections.append(
            "_export_one signature is not exactly (reader: _Reader, spec: TableSpec, root: Path)"
        )
        return None
    annotations = [
        argument.annotation.id
        for argument in parameters
        if isinstance(argument.annotation, ast.Name)
    ]
    table_spec = _class_unique(scope, "TableSpec")
    if annotations != ["_Reader", "TableSpec", "Path"] or table_spec is None:
        rejections.append("_export_one parameters are not annotated _Reader/TableSpec/Path")
        return None
    for field_name in ("layer", "output", "table"):
        if not _class_field_data(table_spec, field_name):
            rejections.append("TableSpec." + field_name + " is not a native data field")
            return None
    statements = _export_method_statements(function)
    assignments: dict[str, ast.expr] = {}
    export_call: ast.Call | None = None
    cleanup_ok = False
    replace_ok = False
    mkdir_ok = False
    for statement in statements:
        if (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Name)
        ):
            assignments[statement.targets[0].id] = statement.value
        if (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and _export_attr(statement.value.func, "layer_dir", "mkdir")
        ):
            mkdir_ok = True
        if isinstance(statement, ast.Try):
            if statement.handlers or statement.orelse:
                rejections.append("_export_one export try has except/else branches")
                return None
            for item in statement.body:
                if isinstance(item, ast.Expr) and isinstance(item.value, ast.Call):
                    if _export_attr(item.value.func, "reader", "export"):
                        export_call = item.value
                    if _export_attr(item.value.func, "temporary", "replace"):
                        replace_ok = True
            for item in statement.finalbody:
                if (
                    isinstance(item, ast.Expr)
                    and isinstance(item.value, ast.Call)
                    and _export_attr(item.value.func, "temporary", "unlink")
                    and len(item.value.keywords) == 1
                    and item.value.keywords[0].arg == "missing_ok"
                    and _export_constant(item.value.keywords[0].value, True)
                ):
                    cleanup_ok = True
    if not mkdir_ok:
        rejections.append("_export_one does not create the layer directory first")
        return None
    for name in ("layer_dir", "target", "temporary"):
        if name not in assignments:
            rejections.append("_export_one does not define local " + name)
            return None
    layer_dir = assignments["layer_dir"]
    if not (
        isinstance(layer_dir, ast.BinOp)
        and isinstance(layer_dir.op, ast.Div)
        and _export_name(layer_dir.left, "root")
        and _export_attr(layer_dir.right, "spec", "layer")
    ):
        rejections.append("_export_one layer_dir is not root / spec.layer")
        return None
    target = assignments["target"]
    if not (
        isinstance(target, ast.BinOp)
        and isinstance(target.op, ast.Div)
        and _export_name(target.left, "layer_dir")
        and isinstance(target.right, ast.JoinedStr)
        and len(target.right.values) == 2
        and isinstance(target.right.values[0], ast.FormattedValue)
        and _export_attr(target.right.values[0].value, "spec", "output")
        and _export_constant(target.right.values[1], ".parquet")
    ):
        rejections.append("_export_one target is not layer_dir / f'{spec.output}.parquet'")
        return None
    temporary = assignments["temporary"]
    if not (
        isinstance(temporary, ast.BinOp)
        and isinstance(temporary.op, ast.Div)
        and _export_name(temporary.left, "layer_dir")
        and isinstance(temporary.right, ast.JoinedStr)
        and len(temporary.right.values) == 5
        and _export_constant(temporary.right.values[0], ".")
        and isinstance(temporary.right.values[1], ast.FormattedValue)
        and _export_attr(temporary.right.values[1].value, "spec", "output")
        and _export_constant(temporary.right.values[2], ".")
        and isinstance(temporary.right.values[3], ast.FormattedValue)
        and isinstance(temporary.right.values[3].value, ast.Attribute)
        and temporary.right.values[3].value.attr == "hex"
        and isinstance(temporary.right.values[3].value.value, ast.Call)
        and _export_attr(temporary.right.values[3].value.value.func, "uuid", "uuid4")
        and not temporary.right.values[3].value.value.args
        and _export_constant(temporary.right.values[4], ".tmp")
    ):
        rejections.append(
            "_export_one temporary is not layer_dir / f'.{spec.output}.{uuid.uuid4().hex}.tmp'"
        )
        return None
    if not replace_ok or not cleanup_ok:
        rejections.append(
            "_export_one does not atomically replace and finally unlink the temp artifact"
        )
        return None
    if not (
        isinstance(export_call, ast.Call)
        and len(export_call.args) == 2
        and not export_call.keywords
        and _export_attr(export_call.func, "reader", "export")
        and _export_attr(export_call.args[0], "spec", "table")
        and _export_name(export_call.args[1], "temporary")
    ):
        rejections.append(
            "_export_one does not call exactly reader.export(spec.table, temporary)"
        )
        return None
    allowed_ids = {id(export_call)}
    for statement in statements:
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            allowed_ids.add(id(statement.value))
        if isinstance(statement, ast.Try):
            for item in statement.body + statement.finalbody:
                if isinstance(item, ast.Expr) and isinstance(item.value, ast.Call):
                    allowed_ids.add(id(item.value))
    forbidden = {
        "write_text",
        "write_bytes",
        "open",
        "unlink",
        "replace",
        "rename",
        "rmdir",
        "remove",
        "touch",
        "mkdir",
        "export",
        "to_parquet",
        "to_csv",
        "to_sql",
        "execute",
        "executemany",
        "executescript",
        "connect",
        "copy",
        "copyfile",
        "write",
    }
    parquet_call: ast.Call | None = None
    reader_calls: list[ast.Call] = []
    allowed_attrs = {
        "mkdir",
        "export",
        "replace",
        "unlink",
        "stat",
        "columns",
        "latest_date",
        "period_coverage",
    }
    allowed_names = {"_sha256", "pick_date_column", "int"}
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr in forbidden and id(node) not in allowed_ids:
                rejections.append(
                    "line "
                    + str(node.lineno)
                    + ": _export_one performs an unbounded file/db operation "
                    + attr
                    + "()"
                )
                return None
            if _call_name(node.func, scope.imports) == "pyarrow.parquet.ParquetFile":
                if not (
                    len(node.args) == 1
                    and not node.keywords
                    and _export_name(node.args[0], "target")
                ):
                    rejections.append(
                        "line "
                        + str(node.lineno)
                        + ": _export_one ParquetFile does not read exactly target"
                    )
                    return None
                parquet_call = node
                continue
            if _export_attr(node.func, "uuid", "uuid4") and not node.args and not node.keywords:
                # _export_one temporary 的 uuid 工厂：上方已结构性证明其用法。
                continue
            if _export_attr(node.func, "reader", attr) and attr in {
                "columns",
                "latest_date",
                "period_coverage",
            }:
                if node.keywords or any(
                    isinstance(arg, ast.Starred) for arg in node.args
                ):
                    rejections.append(
                        "line "
                        + str(node.lineno)
                        + ": _export_one reader metadata call is not positional data"
                    )
                    return None
                reader_calls.append(node)
                continue
            if attr not in allowed_attrs:
                rejections.append(
                    "line "
                    + str(node.lineno)
                    + ": _export_one calls an unbounded method "
                    + attr
                    + "()"
                )
                return None
        else:
            name = node.func.id if isinstance(node.func, ast.Name) else ""
            if name not in allowed_names:
                rejections.append(
                    "line "
                    + str(node.lineno)
                    + ": _export_one calls an unbounded function "
                    + (name or "<dynamic>")
                    + "()"
                )
                return None
    if parquet_call is None:
        rejections.append("_export_one does not read the new artifact via ParquetFile(target)")
        return None
    return export_call, "uuid", parquet_call, tuple(reader_calls)
def _file_export_facts(scope: _Scope) -> _FileExportFacts | None:
    """有限证明 _Reader.export（真实文件 artifact）+ 真 caller 的受控新建路径。

    只在该模块同时定义 _Reader.export 与 _export_one 时生效；其它模块返回 None
    （不引入新的通用豁免）。任何结构偏差都返回带 rejections 的事实，由调用方
    计入 proof 的 Unsupported，而不是默认放行。
    """
    klass = _class_unique(scope, "_Reader")
    if klass is None:
        return None
    methods = [
        member
        for member in klass.body
        if isinstance(member, ast.FunctionDef) and member.name == "export"
    ]
    caller = scope.functions.get("_export_one")
    if not methods and caller is None:
        return None
    rejections: list[str] = []
    if len(methods) != 1:
        rejections.append("expected exactly one file-local _Reader.export method")
    if caller is None:
        rejections.append("_Reader.export has no bounded _export_one caller")
    if rejections:
        return _FileExportFacts(frozenset(), None, 0, 0, (), tuple(rejections))
    method = methods[0]
    method_facts = _export_method_facts(method, scope, rejections)
    destination = _export_caller_destination_facts(caller, scope, rejections)
    if method_facts is None or destination is None:
        return _FileExportFacts(frozenset(), None, method.lineno, 0, (), tuple(rejections))
    select_fact, copy_call = method_facts
    export_call, _uuid_name, parquet_call, reader_calls = destination
    uuid_import = scope.imports.get("uuid")
    if uuid_import is None or uuid_import.module != "uuid" or uuid_import.name is not None:
        rejections.append("_export_one temporary uses an unimported uuid factory")
        return _FileExportFacts(
            frozenset(), None, method.lineno, export_call.lineno, (), tuple(rejections)
        )
    evidence = (
        "line "
        + str(method.lineno)
        + ": _Reader.export 是受控文件 artifact sink：SQLite -> pandas strict SELECT + "
        "to_parquet(temporary, zstd, index=False)；DuckDB -> COPY (SELECT * FROM quoted) "
        "TO escaped temporary path (FORMAT PARQUET, COMPRESSION ZSTD)",
        "line "
        + str(export_call.lineno)
        + ": _export_one 拥有目的地：root/spec.layer + uuid 临时名 + 原子 replace 到 "
        "<spec.output>.parquet，finally unlink；无 DB 写、无 artifact 之外的路径写",
        "COPY 是受控文件 artifact 写，不是 readonly_sql_fact：不进入 strict SELECT/PRAGMA "
        "绑定，也不改变 fresh schema DML 权限",
    )
    return _FileExportFacts(
        frozenset(
            {id(export_call), id(copy_call), id(parquet_call)}
            | {id(call) for call in reader_calls}
        ),
        select_fact,
        method.lineno,
        export_call.lineno,
        evidence,
        (),
    )


def _register_file_export_facts(
    tree: ast.Module, facts: _FileExportFacts | None
) -> None:
    """把已证的唯一文件 artifact 调用点登记给整树 preflight（失败即清空）。"""
    call_ids = facts.call_ids if facts is not None and facts.proven else frozenset()
    tree._file_export_call_ids = call_ids  # type: ignore[attr-defined]
