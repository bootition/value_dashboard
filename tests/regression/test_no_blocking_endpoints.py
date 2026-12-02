"""路由不许用 `async def` 包同步重活（2026-12-02，reports/202 §3、审计 D2）。

FastAPI 的 `async def` 路由跑在**事件循环线程**里；里面但凡有一次同步 DuckDB
查询，整个进程在这一段时间里**别的请求都发不出去** —— 包括 `/api/health`。
真实观感就是"页面卡死、探活超时"，而进程其实活着。

2026-12-02 实测到的四处（全部无 `await`，纯同步干活）：
* `/api/ready`       —— 真读一次 `SELECT 1` 做可用性闸，撞写锁时要退避重试约 5s；
* `/api/health`      —— 双库探针（reports/201 之后仍是同步读）；
* `/api/db/status`   —— `information_schema` 查询；
* `POST /api/etf-strategy/meta` —— 同步写库。

改成普通 `def` 就够了：FastAPI 会把它们丢进线程池，事件循环继续服务其它请求。
本用例钉住两件事：
1. 上面这四条已知路由**必须不是** `async def`（保留原专项断言）；
2. 扫描 `app/web/**/*.py` 的**所有** `AsyncFunctionDef`：只要函数体里没有
   `Await`，又调用了 DuckDB/SQLite/TTL 缓存等同步重活，就失败并报
   `文件:行号 函数名`。这样以后新写的 async 路由不会再漏网。
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WEB_ROOT = REPO / "app" / "web"

#: (文件, 函数名) —— 已确认无 await 且做同步重活的四条路由。
SYNC_ONLY_HANDLERS = [
    ("app/web/main.py", "readiness_probe"),
    ("app/web/main.py", "health_check"),
    ("app/web/main.py", "db_status"),
    ("app/web/api/etf_strategy.py", "post_meta"),
]

#: 显式白名单：`文件::函数名` -> 必须保留 async 的理由。**为空最优**：
#: 当前仓库里没有"无 await 又必须 async"的路由。
ALLOWED_ASYNC_BLOCKING: dict[str, str] = {}

#: 精确名：DB 访问、就绪探针、`TTLCache.get_or_compute` 单飞工厂。
HEAVY_CALL_NAMES = frozenset({
    "read_query",
    "query",
    "execute",
    "execute_script",
    "minimum_data_readiness",
    "screening_readiness",
    "get_or_compute",
})

#: 前缀规则（比较前先去掉前导下划线，`_compute_overview` 也算 `compute_*`）：
#: `build_*` / `compute_*` / `load_*`（含 `load_*cache`）/ `_cached*`。
HEAVY_CALL_PREFIXES = ("build_", "compute_", "load_", "cached")

#: `app.core` 下这些模块是纯内存/时间工具，调用它们不算同步重活；
#: 其余 `app.core.*` 函数默认按"同步数据访问/计算"处理。
NON_BLOCKING_CORE_MODULES = frozenset({
    "app.core.config",
    "app.core.financial_period",
})


def _module_functions(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """模块顶层函数表：用来把同文件 helper 的调用展开一层层看下去。"""
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _core_imports(tree: ast.Module) -> dict[str, str]:
    """本地名 -> 来源模块，只收集 `app.core.*` 的函数导入。"""
    imports: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "app.core" or node.module.startswith("app.core."):
                for alias in node.names:
                    imports[alias.asname or alias.name] = node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "app.core" or alias.name.startswith("app.core."):
                    imports[alias.asname or alias.name.split(".")[0]] = alias.name
    return imports


def _walk_own_scope(node: ast.AST):
    """遍历函数**自身作用域**的节点，不进入嵌套的 def/async def。

    嵌套函数里再 await 或查库，不算外层函数的同步重活；Lambda 不是函数定义
    （`lambda: erp_detail(duck, code)` 的调用必须算进来）。
    """
    stack = list(ast.iter_child_nodes(node))
    while stack:
        child = stack.pop()
        yield child
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        stack.extend(ast.iter_child_nodes(child))


def _is_heavy_name(raw: str) -> bool:
    name = raw.lstrip("_")
    return name in HEAVY_CALL_NAMES or name.startswith(HEAVY_CALL_PREFIXES)


def _blocking_calls(
    node: ast.AST,
    module_functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    core_imports: dict[str, str],
    seen: frozenset[int] = frozenset(),
) -> list[str]:
    """找出函数体里直接/经同文件 helper 传递的同步重活调用。"""
    hits: list[str] = []
    for child in _walk_own_scope(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        if isinstance(func, ast.Attribute):
            if _is_heavy_name(func.attr):
                hits.append(f".{func.attr}")
            continue
        if not isinstance(func, ast.Name):
            continue
        raw = func.id
        if _is_heavy_name(raw):
            hits.append(raw)
            continue
        source = core_imports.get(raw)
        if source and source not in NON_BLOCKING_CORE_MODULES:
            hits.append(f"{raw} (from {source})")
            continue
        target = module_functions.get(raw)
        if target is not None and id(target) not in seen:
            hits.extend(
                _blocking_calls(target, module_functions, core_imports, seen | {id(node)})
            )
    return hits


def _scan_blocking_async_functions() -> list[str]:
    offenders: list[str] = []
    for path in sorted(WEB_ROOT.rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module_functions = _module_functions(tree)
        core_imports = _core_imports(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            key = f"{rel}::{node.name}"
            if key in ALLOWED_ASYNC_BLOCKING:
                continue
            if any(isinstance(child, ast.Await) for child in _walk_own_scope(node)):
                continue
            hits = sorted(set(_blocking_calls(node, module_functions, core_imports)))
            if hits:
                offenders.append(f"{rel}:{node.lineno} {node.name} -> {', '.join(hits)}")
    return offenders


def test_blocking_handlers_are_plain_def() -> None:
    """四个已确认的重活路由必须是 `def`，不许回到 `async def`。"""
    offenders: list[str] = []
    for rel, name in SYNC_ONLY_HANDLERS:
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
        found = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == name
        ]
        if found:
            offenders.append(f"{rel}::{name}(L{found[0].lineno}) 仍是 async def")
    assert not offenders, (
        "这些路由做同步 DuckDB 查询，必须是 `def`（交给线程池），否则会堵住事件循环、"
        "把 /api/health 一起拖死：\n" + "\n".join(offenders)
    )


def test_sync_handlers_do_not_await() -> None:
    """顺带保证它们确实没有 await（有 await 就不能是 def）。"""
    for rel, name in SYNC_ONLY_HANDLERS:
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                assert not any(isinstance(n, ast.Await) for n in ast.walk(node)), (
                    f"{rel}::{name} 里有 await，不能改成同步 def"
                )


def test_no_blocking_work_in_async_functions() -> None:
    """扫描式规则：无 await 的 async 函数不许调用同步重活。"""
    offenders = _scan_blocking_async_functions()
    assert not offenders, (
        "这些 async 函数没有 await，却调用 DuckDB/SQLite/TTL 缓存等同步重活："
        "事件循环会被占住，/api/health 一起假死。改成普通 `def`（FastAPI 自动"
        "丢线程池）；确需保留 async 的，写进 ALLOWED_ASYNC_BLOCKING 并说明理由。\n"
        + "\n".join(offenders)
    )
