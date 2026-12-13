"""`update.py` 拆分进度与"反重构死结"棘轮（reports/140 §13.7 / §14.7）。

## 这个文件钉的是什么

1. **联合结构预算只许收紧**。`update.py` 行数只是存量棘轮；`update.py`、
   `flow.py`、`prices_step.py` 还必须一起接受最长函数、复杂度、owner 依赖与
   薄委托数量检查，避免把同一个长函数搬来搬去就算完成解耦。
   ⚠️ 上限**只许下调**：拆走一块就把它调小；确需上调必须在 PR 说明里写清理由
   （比如搬回一段被别人误删的必要逻辑）。
2. **`inspect.getsource` 调用点只许减**。这类断言防的不是行为，而是"代码写在
   哪个函数体里"——它会让"把方法搬进 `update_parts/`"这种零行为变更的重构
   莫名其妙变红（§13.7 的死结）。新增一处必须在 `GETSOURCE_REGISTRY` 登记
   类别与理由，否则本测试失败。
3. **`_retry_failed_tasks` 必须还是薄委托**，且新模块不许反向 import
   `app.core.update`（循环依赖）。

## 为什么还剩 2 处

上一轮把 13 → 8；本轮把剩下的 7 处**全部**改成非文本断言，只剩
`tests/support/source_guard.py` 里的 1 处 —— 它是**收敛层自身的唯一实现**：
`resolve_body` / `assert_calls` 必须把函数体解析成 AST，绕不开
`inspect.getsource`；它自己就是「位置断言 → 结构断言」的降级实现。
另 1 处是 `test_floating_blacklist_rules.py` 原有的**单一来源约束**：筛选基础池的
`is_financial` 必须复用 `sector.is_financial_sql`，不能在筛选引擎里另写金融股判据。
它不是本轮新增调用，此处补正此前漏掉的登记与总数基线，不改变该守卫的保护口径。

本轮替换对照（7 处文本断言 → 0）：

* **负向耦合 4 处**（`data_quality` 不得引用某域）→
  `source_guard.assert_no_coupling()`：**import 图**（`ast.walk` 收全部
  `import` / `from ... import`，**含函数体内的延迟 import**）+ **AST 符号表**
  （标识符与字符串常量切片，显式排除 docstring）。旧写法拦文本不拦耦合：
  把表名写进注释就假红，真加延迟 import 未必拦得住。
* **保护位置 3 处** → 行为断言：
  - `/indicators` 暴露范围（extended）：真调 `list_available_indicators`，
    把 ready 收窄一列，断言该列**不出现**（接口若按 `EXTENDED_COLUMNS` 铺
    字段就会红）；
  - `/indicators` 不再下发排名派生字段：真调端点，断言没有任何
    `_{RANK_MODES}` 后缀字段，且 `rank_modes` 覆盖全部口径；
  - `reason_distribution` 读稀疏表：真跑两次（空表 / 有数据 + 诱饵表），
    断言分布逐字段等于稀疏表内容、诱饵表字段一条都不出现。
"""

from __future__ import annotations

import ast
import warnings
from pathlib import Path

from app.core.update import IncrementalUpdater
from app.core.update_parts import retry_tasks as retry_tasks_module

REPO_ROOT = Path(__file__).resolve().parents[2]
UPDATE_PY = REPO_ROOT / "app" / "core" / "update.py"
TESTS_ROOT = REPO_ROOT / "tests"

# ── 棘轮 1：update.py 行数（只许降）──────────────────────────────────────
# 2026-11-19（本会话）交付值：6457 → 6156（`_retry_failed_tasks` 306 行搬进
# `update_parts/retry_tasks.py`，原地留 5 行同名委托）。**这个数字只许降。**
UPDATE_PY_MAX_LINES = 5226

# ── 棘轮 2：getsource 调用点（只许减，新增必须登记）──────────────────────
# 键 = 相对仓库根的路径；值 = (允许的调用点数, 类别, 理由)
#   类别 "保护约束" = 保护的是架构/契约约束（单一来源或负向耦合）
#   类别 "保护位置" = 保护的是"这段代码写在哪个函数体里"（反重构死结）
#   类别 "收敛层"   = `tests/support/source_guard.py` 自身的唯一实现调用
#
# 2026-11-19（本轮）清账：剩 7 处中
#   4 处 "保护约束" → `source_guard.assert_no_coupling()`（import 图 + AST 符号表）
#   3 处 "保护位置" → 行为断言（真调 list_available_indicators / reason_distribution）
# 清理后只剩下面这一条收敛层自身；另补登记浮动黑名单测试原有的单一来源守卫。
# 后者没有新增 getsource 调用，真实总量基线应为 2，而不是漏算后的 1。
GETSOURCE_REGISTRY: dict[str, tuple[int, str, str]] = {
    "tests/support/source_guard.py": (
        1, "收敛层",
        "resolve_body/assert_calls 必须把函数体解析成 AST；全仓唯一合法调用点，"
        "它自己就是『位置断言 → 结构断言』的降级实现",
    ),
    "tests/regression/test_floating_blacklist_rules.py": (
        1, "保护约束",
        "筛选基础池的 is_financial 必须复用 sector.is_financial_sql 生成；"
        "守的是金融股判据的单一来源，防止在筛选引擎另写一套，而非放宽黑名单阈值",
    ),
}


def _getsource_calls(path: Path) -> int:
    with warnings.catch_warnings():
        # 有些回归测试文件里的正则字符串不是 raw string（触发 SyntaxWarning），
        # 这里的 ast.parse 只是数调用点，不需要把它们的告警打出来。
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(path.read_text(encoding="utf-8"))
    total = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name == "getsource":
            total += 1
    return total


def test_update_py_line_count_only_goes_down() -> None:
    """`update.py` 行数不得超过交付值；这个数字只许降。"""
    lines = len(UPDATE_PY.read_text(encoding="utf-8").splitlines())
    assert lines <= UPDATE_PY_MAX_LINES, (
        f"app/core/update.py 现有 {lines} 行 > 棘轮上限 {UPDATE_PY_MAX_LINES}："
        "god class 又在长回去了。请把新逻辑放进 app/core/update_parts/，"
        "或在 PR 说明里写明为什么必须上调上限。"
    )


def test_getsource_sites_match_registry() -> None:
    """全仓 `getsource` 调用点必须与登记表逐文件对得上（总量是棘轮）。"""
    found: dict[str, int] = {}
    for path in TESTS_ROOT.rglob("*.py"):
        count = _getsource_calls(path)
        if count:
            found[path.relative_to(REPO_ROOT).as_posix()] = count

    unregistered = sorted(set(found) - set(GETSOURCE_REGISTRY))
    assert not unregistered, (
        f"这些文件新增了 getsource 断言却没登记: {unregistered}。"
        "先问自己「这能用行为断言吗」（tests/support/source_guard.py 里的 "
        "constructed_with / signature_of / spy_calls / assert_calls）；"
        "确实不能，再在 GETSOURCE_REGISTRY 登记类别与理由。"
    )
    stale = sorted(set(GETSOURCE_REGISTRY) - set(found))
    assert not stale, f"登记表里的文件已经没有 getsource 了，请删掉登记: {stale}"

    for path, (allowed, category, reason) in GETSOURCE_REGISTRY.items():
        assert found[path] <= allowed, (
            f"{path} 现有 {found[path]} 处 getsource > 允许 {allowed}"
            f"（类别：{category}／{reason}）"
        )

    total = sum(found.values())
    cap = sum(allowed for allowed, *_ in GETSOURCE_REGISTRY.values())
    assert total <= cap, f"全仓 getsource 调用点 {total} > 棘轮上限 {cap}（只许减）"
    # 交付时基线：**2 处**（收敛层自身 1 处 + 浮动黑名单单一来源约束 1 处）。
    # 演进：13 → 8（reports/140 §13.7 的行为化）→ 1（本轮把 4 处负向耦合改成
    # import 图 + AST 符号表、3 处位置守卫改成行为断言）→ 2（补登记原有漏项，
    # 未增加调用点）。后续这个数字只许往小改。
    assert total == 2, f"全仓 getsource 调用点 {total} != 交付基线 2：棘轮只许往小改"


def test_retry_failed_tasks_is_a_thin_delegate() -> None:
    """`_retry_failed_tasks` 必须保留同名委托，实现体在 update_parts 里。"""
    from tests.support import source_guard

    body = source_guard.resolve_body(IncrementalUpdater._retry_failed_tasks)

    assert body is retry_tasks_module.retry_failed_tasks, (
        "_retry_failed_tasks 不再是『同名委托 → update_parts.retry_tasks』："
        "要么逻辑被搬回了 update.py（god class 反弹），要么委托被改坏"
    )


def test_retry_tasks_module_has_no_reverse_dependency() -> None:
    """`update_parts/**` 禁止 `from app.core.update import ...`（循环依赖）。"""
    offenders: list[str] = []
    for path in (REPO_ROOT / "app" / "core" / "update_parts").rglob("*.py"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            module = None
            if isinstance(node, ast.ImportFrom):
                module = node.module
            elif isinstance(node, ast.Import):
                module = ",".join(alias.name for alias in node.names)
            if module and "app.core.update" in module.split(","):
                offenders.append(f"{path.name}:{node.lineno} -> {module}")
    assert not offenders, (
        f"update_parts 反向 import 了 app.core.update（会成循环依赖）: {offenders}"
    )


# ── 棘轮 4：三个更新入口联合接受职责与复杂度预算 ─────────────────────────
# 值取自 c98e588 接线后的 AST 实测。这里不再给 flow/prices_step 单设文件行数
# 棘轮：真正要阻止的是长函数和分支增加，而不是注释、类型契约或小步骤函数。
# (最长函数行数, 最大圈复杂度, IncrementalUpdater 方法数, 单行 return 委托数)
_JOINT_STRUCTURE_BUDGETS: dict[str, tuple[int, int, int | None, int | None]] = {
    "app/core/update.py": (292, 47, 144, 31),
    "app/core/update_parts/flow.py": (678, 64, None, None),
    "app/core/update_parts/prices_step.py": (472, 62, None, None),
}
_MAIN_FLOW_MAX_OWNER_CALLS = 50


def _cyclomatic_complexity(function: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """便宜且可复算的决策点计数；包括布尔短路、推导式过滤和异常分支。"""
    score = 1
    for node in ast.walk(function):
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.IfExp, ast.Assert)):
            score += 1
        elif isinstance(node, ast.BoolOp):
            score += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            score += len(node.ifs)
        elif isinstance(node, ast.ExceptHandler):
            score += 1
        elif isinstance(node, ast.Match):
            score += len(node.cases)
    return score


def _function_span(function: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    return (function.end_lineno or function.lineno) - function.lineno + 1


def _assert_function_budget(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    label: str,
    max_lines: int,
    max_complexity: int,
) -> None:
    lines = _function_span(function)
    complexity = _cyclomatic_complexity(function)
    assert lines <= max_lines, f"{label} 长 {lines} 行 > 联合预算 {max_lines}"
    assert complexity <= max_complexity, (
        f"{label} 圈复杂度 {complexity} > 联合预算 {max_complexity}"
    )


def _thin_delegate_names(class_node: ast.ClassDef) -> set[str]:
    """识别『docstring + return call(...)』壳，专门防止按文件拆分制造转发层。"""
    found: set[str] = set()
    for node in class_node.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = node.body[1:] if ast.get_docstring(node, clean=False) is not None else node.body
        if (
            len(body) == 1
            and isinstance(body[0], ast.Return)
            and isinstance(body[0].value, ast.Call)
        ):
            found.add(node.name)
    return found


def test_update_modules_share_one_structure_budget() -> None:
    """三个热点文件联合防长函数/复杂度反弹，不能只把债搬到邻近模块。"""
    for relative, (line_cap, complexity_cap, method_cap, delegate_cap) in (
        _JOINT_STRUCTURE_BUDGETS.items()
    ):
        tree = ast.parse((REPO_ROOT / relative).read_text(encoding="utf-8"))
        functions = [
            node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        for function in functions:
            _assert_function_budget(
                function,
                label=f"{relative}::{function.name}:{function.lineno}",
                max_lines=line_cap,
                max_complexity=complexity_cap,
            )
        if method_cap is not None and delegate_cap is not None:
            owner_class = next(
                node for node in tree.body
                if isinstance(node, ast.ClassDef) and node.name == "IncrementalUpdater"
            )
            methods = [
                node for node in owner_class.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            assert len(methods) <= method_cap, "IncrementalUpdater 又新增了需要接手的实例方法"
            assert len(_thin_delegate_names(owner_class)) <= delegate_cap, (
                "update.py 的 return-call 委托壳增加；请迁移真实调用方，不要为行数加壳"
            )


def _main_flow_node(tree: ast.Module) -> ast.FunctionDef:
    return next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "run_incremental_update_flow"
    )


def _flow_progress_boundary_violations(tree: ast.Module) -> list[str]:
    main = _main_flow_node(tree)
    violations = [
        f"nested:{node.name}"
        for node in main.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in {"persist_step_progress", "report_step"}
    ]
    for node in ast.walk(main):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and ("details_json" in node.value or "job_logs" in node.value)
        ):
            violations.append(f"persistence:{node.lineno}")
    return violations


def test_flow_delegates_progress_without_hiding_real_orchestration() -> None:
    """主流程只保留 report_step 字面量序列；JSON/SQLite 细节在类型边界外。"""
    tree = ast.parse((REPO_ROOT / "app/core/update_parts/flow.py").read_text(encoding="utf-8"))
    main = _main_flow_node(tree)
    assert not _flow_progress_boundary_violations(tree)
    aliases = [
        node for node in main.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "report_step" for target in node.targets)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "record"
    ]
    assert len(aliases) == 1, "report_step 必须直接绑定 StepProgressReporter.record，不得再造壳"
    owner_calls = {
        node.func.attr for node in ast.walk(main)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "owner"
    }
    assert len(owner_calls) <= _MAIN_FLOW_MAX_OWNER_CALLS, (
        "主流程又直接了解了更多 owner 方法；新增领域职责应使用窄协议而不是扩大 Any 依赖"
    )


def test_structure_budgets_go_red_on_long_branchy_and_proxy_mutants() -> None:
    """反向用例：长函数/分支膨胀及重建 report_step 壳必须真的被判红。"""
    import pytest

    oversized = ast.parse("def sampled():\n" + "    value = 1\n" * 7)
    with pytest.raises(AssertionError, match="长 8 行"):
        _assert_function_budget(
            next(node for node in oversized.body if isinstance(node, ast.FunctionDef)),
            label="long-mutant", max_lines=5, max_complexity=100,
        )
    branchy = "def sampled(owner):\n" + "".join(
        f"    if owner.flag_{index}:\n        owner.run()\n" for index in range(65)
    )
    with pytest.raises(AssertionError, match="圈复杂度"):
        _assert_function_budget(
            _main_flow_node(ast.parse(branchy.replace("def sampled", "def run_incremental_update_flow"))),
            label="mutant", max_lines=1000, max_complexity=64,
        )
    nested_proxy = ast.parse(
        "def run_incremental_update_flow(owner):\n"
        "    def report_step(name, step):\n"
        "        return step\n"
    )
    assert "nested:report_step" in _flow_progress_boundary_violations(nested_proxy)
    persistence = ast.parse(
        "def run_incremental_update_flow(owner):\n"
        "    sql = 'UPDATE job_logs SET details_json = ?'\n"
    )
    assert _flow_progress_boundary_violations(persistence)
    proxy_class = ast.parse(
        "class IncrementalUpdater:\n"
        "    def sample(self):\n"
        "        return self.owner.run()\n"
    ).body[0]
    assert isinstance(proxy_class, ast.ClassDef)
    assert _thin_delegate_names(proxy_class) == {"sample"}


# ── 棘轮 3：替代品自身必须能红（变异自检）────────────────────────────────
#
# 本轮把 7 处 `getsource` 文本断言换成了 import 图 / 行为断言。**替代品失效**
# 是这类"清扫"最常见的返工原因（守卫变成永远绿的摆设），所以这里用**喂源码
# 字符串**的方式做等价变异：`source_guard.assert_no_coupling()` 对真实模块和
# 对这段字符串走的是**同一个函数**，因此"含函数体内延迟 import 的源码会被判红"
# 等价于"给真实模块加一处延迟 import 会被判红"。
#
# 为什么不在 `app/core/data_quality.py` 上真做这条变异：该文件正被另一个会话
# 改（内容纪元方案），跨租约改写别人正在编辑的文件会制造假冲突（AGENTS W8）。

_LAZY_IMPORT_MUTANT = '''
"""docstring 里提到 treasury_yield_curve 不算耦合（要能被排除）"""

from __future__ import annotations


def _probe(readiness: dict) -> dict:
    from app.core import treasury  # 函数体内的延迟 import —— 必须被判红

    return {**readiness, "treasury": treasury}
'''

_COMMENT_ONLY_CONTROL = '''
"""模块 docstring：这里说明为什么 data_quality 不得读 treasury_yield_curve。"""

from __future__ import annotations


def _probe(readiness: dict) -> dict:
    # 只是在注释里提一句 treasury_yield_curve —— 不是耦合，不许假红
    return readiness
'''


def test_import_graph_guard_goes_red_on_lazy_import() -> None:
    """喂"含函数体内延迟 import 的源码"给 import 图断言 → 必须红（变异自检）。"""
    import pytest

    from tests.support import source_guard

    with pytest.raises(AssertionError, match="app.core.treasury"):
        source_guard.assert_no_coupling(
            _LAZY_IMPORT_MUTANT,
            forbidden_modules=("app.core.treasury",),
            forbidden_symbols=("treasury_yield_curve",),
        )
    # 函数体内的 import 确实进了 import 图（这就是"上一轮的坑"）
    assert "app.core.treasury" in source_guard.imported_modules(_LAZY_IMPORT_MUTANT)


def test_import_graph_guard_stays_green_on_docstring_mention() -> None:
    """同结构但只出现在 docstring/注释里 → 必须绿（重构改文案不许假红）。"""
    from tests.support import source_guard

    source_guard.assert_no_coupling(
        _COMMENT_ONLY_CONTROL,
        forbidden_modules=("app.core.treasury",),
        forbidden_symbols=("treasury_yield_curve",),
    )


def test_coupling_guard_goes_red_on_sql_literal() -> None:
    """不 import 模块、直接在 SQL 字符串里查该域的表 → 也必须红。"""
    import pytest

    from tests.support import source_guard

    mutant = '''
"""空 docstring"""

from __future__ import annotations


def readiness(store) -> list:
    return store.read_query("SELECT COUNT(*) FROM treasury_yield_curve")
'''

    with pytest.raises(AssertionError, match="treasury_yield_curve"):
        source_guard.assert_no_coupling(
            mutant,
            forbidden_modules=("app.core.treasury",),
            forbidden_symbols=("treasury_yield_curve",),
        )
