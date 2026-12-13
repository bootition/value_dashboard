"""`update.py` 第 6 块提取（reports/140 §2.5 / 依据 S15）的**守卫**。

## 这次搬了什么

`app/core/update.py` 顶部那 8 个**无状态纯函数**（不碰存储、不持实例、不看时钟）
整体搬到三个新模块，`update.py` 里只留同名别名（与既有
`_NON_RETRYABLE_ERROR_KINDS = NON_RETRYABLE_ERROR_KINDS` 同一模式）：

* `update_parts/source_result.py` ← `_is_duckdb_fatal` / `_source_error_kind` /
  `_source_skipped_codes` / `_source_truncated`
* `update_parts/announcement.py` ← `classify_announcement` / `_announcement_step_result`
  / `_ANNOUNCEMENT_*` 常量
* `update_parts/step_status.py` ← `_as_counter` / `_merge_indicator_steps`

## 本文件钉的三件事

1. **逐值对拍**：`_ref_*` 是**搬移前的原实现**（逐字复制过来，只加 `_ref_` 前缀）。
   新模块对同一组输入（含边界：`None` / 缺字段 / 坏类型 / 空步骤 / 超长 errors）
   必须与它给出**完全相同**的结果——搬移只许改位置，不许改口径。
2. **行数守卫**：`update.py` ≤ 5200 行。既有棘轮
   （`tests/regression/test_update_structure.py::UPDATE_PY_MAX_LINES`）**只许降**，
   本文件**不碰**它，自己读 `wc -l` 口径，防止这次交付的数字又被写回去。
3. **方向守卫**：三个新模块里不许出现 `from app.core.update import`（反向 import
   会成环）。字面量 + AST 双查，把 `import app.core.update` 和函数体内的延迟
   import 一起拦住。
"""

from __future__ import annotations

import ast
import json
import logging
import warnings
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import update as update_module
from app.core.update_parts import announcement, source_result, step_status
from app.core.update_parts.step_progress import StepProgressReporter

REPO_ROOT = Path(__file__).resolve().parents[2]
UPDATE_PY = REPO_ROOT / "app" / "core" / "update.py"

# 本次交付后 `update.py` 的行数预算（≤ 5200，实际交付见 module docstring 与回信）。
# 这是本测试**自己的**守卫，不是 `test_update_structure.py` 那份棘轮的替代品：
# 两份都红才说明真的反弹了。
UPDATE_PY_EXTRACTION_BUDGET = 5200

# 依据 S15 搬出去的新模块（方向守卫逐个查）。
EXTRACTED_MODULES = (
    REPO_ROOT / "app" / "core" / "update_parts" / "source_result.py",
    REPO_ROOT / "app" / "core" / "update_parts" / "announcement.py",
    REPO_ROOT / "app" / "core" / "update_parts" / "step_status.py",
)


# ── 1) 逐值对拍：原实现（搬移前逐字复制，仅加 `_ref_` 前缀）────────────────
# 关键词表也在这里独立写一份：分类口径一改，下面的对拍会立刻红。

_REF_FINANCIAL_KEYWORDS: tuple[str, ...] = (
    "年度报告", "半年度报告", "半年报", "一季报", "第一季度报告",
    "三季报", "第三季度报告", "业绩预告", "业绩快报",
)
_REF_DIVIDEND_KEYWORDS: tuple[str, ...] = (
    "权益分派", "分红", "除权除息", "利润分配",
)


def _ref_is_duckdb_fatal(error: Exception) -> bool:
    text = f"{type(error).__name__} {error}".lower()
    return "fatalexception" in text or "invalidated" in text or "must be restarted" in text


def _ref_source_error_kind(result: Any) -> str:
    metadata = getattr(result, "metadata", None)
    kind = str(getattr(metadata, "error_kind", "") or "").strip()
    if kind and kind != "none":
        return kind
    return "source_unavailable"


def _ref_source_skipped_codes(result: Any) -> dict[str, str]:
    metadata = getattr(result, "metadata", None)
    skipped = getattr(metadata, "skipped_codes", None)
    if not isinstance(skipped, dict):
        return {}
    return {str(code): str(reason or "") for code, reason in skipped.items() if code}


def _ref_source_truncated(result: Any) -> bool:
    metadata = getattr(result, "metadata", None)
    return bool(getattr(metadata, "truncated", False)) or (
        _ref_source_error_kind(result) == "truncated_ok"
    )


def _ref_classify_announcement(title: str | None) -> str:
    if not title:
        return "other"
    if any(kw in title for kw in _REF_FINANCIAL_KEYWORDS):
        return "financial"
    if any(kw in title for kw in _REF_DIVIDEND_KEYWORDS):
        return "dividend"
    return "other"


def _ref_as_counter(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _ref_merge_indicator_steps(*steps: dict[str, Any] | None) -> dict[str, Any]:
    from app.core.job_status import merge_step_status

    merged = merge_step_status(*steps)
    for counter in ("success", "failed"):
        merged[counter] = sum(
            _ref_as_counter(step.get(counter)) for step in steps if isinstance(step, dict)
        )
    return merged


def _ref_announcement_step_result(check: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(check, dict):
        return {"status": "skipped", "reason": "announcements_not_checked"}
    raw_status = str(check.get("status") or "partial")
    truncated = bool(check.get("truncated"))
    errors = [str(error) for error in check.get("errors") or []]
    warnings = [str(warning) for warning in check.get("warnings") or []]
    if raw_status in {"deferred", "skipped"}:
        status = "skipped"
    elif raw_status in {"unavailable", "failed", "error"}:
        status = "failed"
    elif truncated or errors or raw_status == "partial":
        status = "partial"
    elif raw_status in {"available", "success", "ok"}:
        status = "success"
    else:
        status = "partial"
    reason = check.get("reason")
    if not reason and status == "partial":
        reason = "announcements_truncated" if truncated else "announcements_partial"
    if not reason and status == "failed":
        reason = "announcement_source_unavailable"
    return {
        "status": status,
        "reason": reason,
        "checked_remote": bool(check.get("checked_remote")),
        "truncated": truncated,
        "truncated_categories": list(check.get("truncated_categories") or []),
        "affected_count": len(check.get("affected_stock_codes") or []),
        "new_announcement_count": sum(
            len(items) for items in (check.get("all_new_announcements") or {}).values()
        ),
        "errors": errors[:5],
        "warnings": warnings[:5],
    }


def _result(**metadata: Any) -> SimpleNamespace:
    """造一个带 `metadata` 的假 FetchResult（字段缺失的边界用 `SimpleNamespace()`）。"""
    return SimpleNamespace(metadata=SimpleNamespace(**metadata))


class FatalException(Exception):
    """名字里带 FatalException —— `_is_duckdb_fatal` 的第一条判据。"""


# ── 2) source_result：三种判读 + DuckDB 致命错误分类 ──────────────────────

_SOURCE_ERROR_KIND_CASES = (
    ("explicit_timeout", _result(error_kind="timeout"), "timeout"),
    ("explicit_stripped", _result(error_kind="  source_unsupported  "), "source_unsupported"),
    # 边界：失败路径上的 "none" 说明适配器漏标 → 按 source_unavailable 处理
    ("none_marker_is_unavailable", _result(error_kind="none"), "source_unavailable"),
    ("blank_is_unavailable", _result(error_kind="   "), "source_unavailable"),
    ("missing_field", SimpleNamespace(metadata=SimpleNamespace()), "source_unavailable"),
    ("no_metadata_at_all", SimpleNamespace(), "source_unavailable"),
)


@pytest.mark.parametrize(
    ("result", "expected"),
    [(result, expected) for _, result, expected in _SOURCE_ERROR_KIND_CASES],
    ids=[case_id for case_id, _, _ in _SOURCE_ERROR_KIND_CASES],
)
def test_source_error_kind_matches_pre_move_implementation(
    result: Any, expected: str
) -> None:
    """`_source_error_kind` 搬到 source_result 后逐值不变（含 "none" / 缺字段边界）。"""
    assert source_result.source_error_kind(result) == expected
    assert source_result.source_error_kind(result) == _ref_source_error_kind(result)


_SOURCE_SKIPPED_CASES = (
    (
        "mixed_codes",
        _result(skipped_codes={"600519": "suspended", "": "empty", "000001": None}),
        {"600519": "suspended", "000001": ""},
    ),
    ("not_a_dict", _result(skipped_codes=["600519"]), {}),
    ("none_value", _result(skipped_codes=None), {}),
    ("missing_metadata", SimpleNamespace(), {}),
)


@pytest.mark.parametrize(
    ("result", "expected"),
    [(result, expected) for _, result, expected in _SOURCE_SKIPPED_CASES],
    ids=[case_id for case_id, _, _ in _SOURCE_SKIPPED_CASES],
)
def test_source_skipped_codes_matches_pre_move_implementation(
    result: Any, expected: dict[str, str]
) -> None:
    """`_source_skipped_codes` 只收非空 code、非 dict 一律空表（逐值不变）。"""
    assert source_result.source_skipped_codes(result) == expected
    assert source_result.source_skipped_codes(result) == _ref_source_skipped_codes(result)


_SOURCE_TRUNCATED_CASES = (
    ("flag_true", _result(truncated=True), True),
    ("flag_false", _result(truncated=False), False),
    # 边界：没有 flag、但 error_kind=truncated_ok 也算"合法但被截断"
    ("truncated_ok_kind", _result(error_kind="truncated_ok"), True),
    ("other_kind", _result(truncated=False, error_kind="timeout"), False),
    ("no_metadata_at_all", SimpleNamespace(), False),
)


@pytest.mark.parametrize(
    ("result", "expected"),
    [(result, expected) for _, result, expected in _SOURCE_TRUNCATED_CASES],
    ids=[case_id for case_id, _, _ in _SOURCE_TRUNCATED_CASES],
)
def test_source_truncated_matches_pre_move_implementation(result: Any, expected: bool) -> None:
    """`_source_truncated` 的两条判据（flag / truncated_ok）逐值不变。"""
    assert source_result.source_truncated(result) is expected
    assert source_result.source_truncated(result) is _ref_source_truncated(result)


_DUCKDB_FATAL_CASES = (
    ("fatal_class_name", FatalException("ART index corrupted"), True),
    ("invalidated_text", ConnectionError("database has been invalidated"), True),
    ("must_be_restarted", RuntimeError("Connection must be restarted"), True),
    ("ordinary_timeout", ConnectionError("connection timeout"), False),
    ("empty_message", ValueError(""), False),
)


@pytest.mark.parametrize(
    ("error", "expected"),
    [(error, expected) for _, error, expected in _DUCKDB_FATAL_CASES],
    ids=[case_id for case_id, _, _ in _DUCKDB_FATAL_CASES],
)
def test_is_duckdb_fatal_matches_pre_move_implementation(
    error: Exception, expected: bool
) -> None:
    """`_is_duckdb_fatal` 的三条子串判据逐值不变（retry 隔离的原因标注靠它）。"""
    assert source_result.is_duckdb_fatal(error) is expected
    assert source_result.is_duckdb_fatal(error) is _ref_is_duckdb_fatal(error)


# ── 3) announcement：标题分类与公告步骤入册 ───────────────────────────────

_CLASSIFY_CASES = (
    ("none_title", None, "other"),
    ("empty_title", "", "other"),
    ("semi_annual_report", "2026年半年度报告", "financial"),
    ("q3_report", "2026年第三季度报告", "financial"),
    ("dividend_implementation", "2025年度权益分派实施公告", "dividend"),
    ("irrelevant_notice", "关于召开临时股东大会的通知", "other"),
)


@pytest.mark.parametrize(
    ("title", "expected"),
    [(title, expected) for _, title, expected in _CLASSIFY_CASES],
    ids=[case_id for case_id, _, _ in _CLASSIFY_CASES],
)
def test_classify_announcement_matches_pre_move_implementation(
    title: str | None, expected: str
) -> None:
    """公告分类口径（财务关键词优先于分红）逐值不变，含 `None` / 空串边界。"""
    assert announcement.classify_announcement(title) == expected
    assert announcement.classify_announcement(title) == _ref_classify_announcement(title)
    assert update_module.classify_announcement(title) == expected


_ANNOUNCEMENT_STEP_CASES = (
    (
        "not_checked",
        None,
        {"status": "skipped", "reason": "announcements_not_checked"},
    ),
    (
        "available_counts",
        {
            "status": "available",
            "checked_remote": True,
            "affected_stock_codes": ["600519", "000001"],
            "all_new_announcements": {"600519": [{"id": 1}, {"id": 2}], "000001": [{"id": 3}]},
        },
        {"status": "success", "reason": None, "affected_count": 2, "new_announcement_count": 3},
    ),
    (
        "truncated_financial",
        {
            "status": "partial",
            "truncated": True,
            "truncated_categories": ["annual"],
            "errors": ["boom"],
        },
        {"status": "partial", "reason": "announcements_truncated", "truncated": True},
    ),
    (
        "source_unavailable",
        {"status": "unavailable"},
        {"status": "failed", "reason": "announcement_source_unavailable"},
    ),
    (
        "deferred_is_skipped",
        {"status": "deferred", "reason": "budget"},
        {"status": "skipped", "reason": "budget"},
    ),
    # 边界：errors/warnings 只留前 5 条（job_logs 不能被打爆）
    (
        "errors_capped_at_five",
        {"status": "failed", "errors": [f"e{i}" for i in range(7)], "warnings": ["w"] * 7},
        {"status": "failed", "reason": "announcement_source_unavailable"},
    ),
)


@pytest.mark.parametrize(
    ("check", "expected_subset"),
    [(check, expected) for _, check, expected in _ANNOUNCEMENT_STEP_CASES],
    ids=[case_id for case_id, _, _ in _ANNOUNCEMENT_STEP_CASES],
)
def test_announcement_step_result_matches_pre_move_implementation(
    check: dict[str, Any] | None, expected_subset: dict[str, Any]
) -> None:
    """公告入册的整份字典逐值不变（并额外钉住关键字段）。"""
    got = announcement.announcement_step_result(check)
    ref = _ref_announcement_step_result(check)

    assert got == ref, "搬移改变了 steps.announcements 的字段/取值"
    for key, value in expected_subset.items():
        assert got[key] == value, f"{key} 变了：{got[key]!r} != {value!r}"
    if isinstance(check, dict):
        assert len(got["errors"]) == min(5, len(check.get("errors") or []))
        assert len(got["warnings"]) == min(5, len(check.get("warnings") or []))


# ── 4) step_status：计数强转与多子步骤归并 ────────────────────────────────

_COUNTER_CASES = (
    ("none", None, 0),
    ("empty_string", "", 0),
    ("numeric_string", "12", 12),
    ("non_numeric_string", "abc", 0),
    ("float_truncates", 3.7, 3),
    ("list_is_zero", [], 0),
    ("bool_true", True, 1),
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(value, expected) for _, value, expected in _COUNTER_CASES],
    ids=[case_id for case_id, _, _ in _COUNTER_CASES],
)
def test_as_counter_matches_pre_move_implementation(value: Any, expected: int) -> None:
    """坏计数不得让整次归并炸掉：逐值等于原实现的强转口径。"""
    assert step_status.as_counter(value) == expected
    assert step_status.as_counter(value) == _ref_as_counter(value)


_MERGE_CASES = (
    (
        "rejected_beats_success",
        ({"status": "success", "success": 3, "failed": 0},
         {"status": "rejected", "success": 0, "failed": 1}),
        {"status": "rejected", "success": 3, "failed": 1},
    ),
    (
        "partial_beats_success",
        ({"status": "success", "success": 2, "failed": 0},
         {"status": "partial", "success": 1, "failed": 4}),
        {"status": "partial", "success": 3, "failed": 4},
    ),
    (
        "all_success_sums_counters",
        ({"status": "success", "success": 2, "failed": 0},
         {"status": "success", "success": 5, "failed": 1}),
        {"status": "success", "success": 7, "failed": 1},
    ),
    # 边界：一个子步骤都没有 → skipped，计数为 0（不能凭空 success）
    ("no_sub_steps", (), {"status": "skipped", "success": 0, "failed": 0}),
    # 边界：混入 None 子步骤 → 不许炸，计数只统计真 dict
    (
        "none_sub_step_ignored",
        (None, {"status": "failed", "success": 0, "failed": 2}),
        {"status": "failed", "success": 0, "failed": 2},
    ),
)


@pytest.mark.parametrize(
    ("steps", "expected"),
    [(steps, expected) for _, steps, expected in _MERGE_CASES],
    ids=[case_id for case_id, _, _ in _MERGE_CASES],
)
def test_merge_indicator_steps_matches_pre_move_implementation(
    steps: tuple[dict[str, Any] | None, ...], expected: dict[str, Any]
) -> None:
    """归并结果（状态 + 计数）逐值不变：rejected 永远赢，计数照样汇总。"""
    got = step_status.merge_indicator_steps(*steps)

    assert got == _ref_merge_indicator_steps(*steps), "搬移改变了多子步骤归并的取值"
    for key, value in expected.items():
        assert got[key] == value, f"{key} 变了：{got[key]!r} != {value!r}"


# ── 5) 兼容壳：`update.py` 里必须还是**同一个函数对象** ────────────────────
# 名字留在 update 上（外部 `from app.core.update import ...` 与
# `update_parts/prices_step.py::update_module._source_error_kind` 都靠它），
# 但实现只有新模块那一份——别名关系一断，说明有人在 update.py 里抄了第二份。
_COMPAT_ALIASES = (
    ("_is_duckdb_fatal", source_result.is_duckdb_fatal),
    ("_source_error_kind", source_result.source_error_kind),
    ("_source_skipped_codes", source_result.source_skipped_codes),
    ("_source_truncated", source_result.source_truncated),
    ("classify_announcement", announcement.classify_announcement),
    ("_announcement_step_result", announcement.announcement_step_result),
    ("_as_counter", step_status.as_counter),
    ("_merge_indicator_steps", step_status.merge_indicator_steps),
)


@pytest.mark.parametrize(
    ("name", "impl"), _COMPAT_ALIASES, ids=[name for name, _ in _COMPAT_ALIASES]
)
def test_update_py_alias_is_still_the_moved_implementation(name: str, impl: Any) -> None:
    """`update.py` 里同名别名必须仍指向新模块的实现（不是第二份拷贝）。"""
    assert getattr(update_module, name) is impl, (
        f"update.{name} 不再是 update_parts 里的同一个函数对象：要么别名断了，"
        "要么判定逻辑被抄回了 god class"
    )


# ── 6) 行数守卫（本次交付 ≤ 5200；既有棘轮只许降，本文件不去动它）────────
def test_update_py_stays_under_the_extraction_budget() -> None:
    """`update.py` 行数必须 ≤ 预算，否则这次搬出去的量又被写回来了。"""
    lines = len(UPDATE_PY.read_text(encoding="utf-8").splitlines())

    assert lines <= UPDATE_PY_EXTRACTION_BUDGET, (
        f"app/core/update.py 现有 {lines} 行 > 本次提取后的预算 "
        f"{UPDATE_PY_EXTRACTION_BUDGET}：新逻辑请放进 app/core/update_parts/，"
        "不要加回 IncrementalUpdater"
    )


# ── 7) 方向守卫：新模块不许反向 import `app.core.update` ──────────────────
def _code_lines(source: str) -> list[tuple[int, str]]:
    """去掉 docstring 与整行注释后的源码行 —— 文本检查不该被"只是写了一句"误红。"""
    tree = ast.parse(source)
    docstring_lines: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            docstring_lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    return [
        (lineno, line)
        for lineno, line in enumerate(source.splitlines(), start=1)
        if lineno not in docstring_lines and not line.lstrip().startswith("#")
    ]


def test_extracted_modules_do_not_reverse_import_update() -> None:
    """字面量 + AST + 收敛层三重查：新模块反向 import `app.core.update` 即循环依赖。"""
    from tests.support import source_guard

    assert len(EXTRACTED_MODULES) == 3
    offenders: list[str] = []

    for path in EXTRACTED_MODULES:
        source = path.read_text(encoding="utf-8")

        # (a) 逐行字面量（docstring/注释已剔除，只查真正的代码行）
        for lineno, line in _code_lines(source):
            assert "from app.core.update import" not in line, (
                f"{path.name}:{lineno} 里出现了 `from app.core.update import`"
                "（反向依赖 → 循环 import）"
            )
        # (b) 收敛层：import 图（含函数体内的延迟 import），docstring 提及不算耦合
        source_guard.assert_no_coupling(
            source,
            forbidden_modules=("app.core.update",),
            why=f"{path.name} 在 update_parts/ 里，反向 import 会构成循环依赖",
        )
        # (c) 自己再走一遍 AST，把 offenders 攒起来给一条可读的失败信息
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source)
        for node in ast.walk(tree):
            module: str | None = None
            if isinstance(node, ast.ImportFrom):
                module = node.module
            elif isinstance(node, ast.Import):
                module = ",".join(alias.name for alias in node.names)
            if module and "app.core.update" in module.split(","):
                offenders.append(f"{path.name}:{node.lineno} -> {module}")

    assert not offenders, f"update_parts 反向 import 了 app.core.update: {offenders}"


def test_reverse_import_guard_goes_red_on_lazy_import() -> None:
    """变异自检：函数体内的延迟反向 import 也必须被判红（守卫不许是永远绿的摆设）。"""

    def _scan(source: str) -> list[str]:
        found: list[str] = []
        for node in ast.walk(ast.parse(source)):
            module: str | None = None
            if isinstance(node, ast.ImportFrom):
                module = node.module
            elif isinstance(node, ast.Import):
                module = ",".join(alias.name for alias in node.names)
            if module and "app.core.update" in module.split(","):
                found.append(module)
        return found

    mutant = (
        "from __future__ import annotations\n"
        "\n"
        "\n"
        "def probe(owner):\n"
        "    from app.core.update import IncrementalUpdater  # 延迟反向 import\n"
        "    return IncrementalUpdater is not None and owner\n"
    )
    assert _scan(mutant) == ["app.core.update"]


# ── 8) 有类型的进度职责边界：回调/持久化顺序与异常方向逐字保持 ─────────
class _ProgressStore:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.events: list[str] = []
        self.executions: list[tuple[str, list[Any]]] = []
        self.query_error: Exception | None = None
        self.execute_error: Exception | None = None

    def query(self, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        self.events.append("query")
        if self.query_error is not None:
            raise self.query_error
        return self.rows

    def execute(self, sql: str, params: list[Any] | None = None) -> None:
        self.events.append("execute")
        if self.execute_error is not None:
            raise self.execute_error
        self.executions.append((sql, params or []))


def _progress_reporter(
    store: _ProgressStore,
    steps: dict[str, Any],
    callback: Any = None,
) -> StepProgressReporter:
    return StepProgressReporter(
        steps=steps,
        job_id="job-current",
        store=store,
        registered_steps={"prices", "business_overview"},
        progress_cb=callback,
        logger=logging.getLogger("tests.step_progress"),
        clock=lambda: datetime(2026, 12, 13, 4, 5, 6, tzinfo=UTC),
    )


def test_step_progress_record_preserves_identity_order_and_compact_payload() -> None:
    store = _ProgressStore([
        {"id": 7, "details_json": json.dumps({"job_id": "job-current", "max_stocks": 0})},
        {"id": 8, "details_json": json.dumps({"job_id": "another-job"})},
        {"id": 9, "details_json": "not-json"},
        {"id": 10, "details_json": "[]"},
    ])
    steps: dict[str, Any] = {}

    def callback(name: str, step: dict[str, Any]) -> None:
        assert name == "prices"
        assert steps[name] is step
        store.events.append("callback")

    reporter = _progress_reporter(store, steps, callback)
    result = {
        "status": "partial", "reason": "重试", "success": 3, "failed": 1,
        "large_payload": [{"rows": "not persisted"}],
    }

    assert reporter.record("prices", result) is result
    assert store.events == ["callback", "query", "execute"]
    assert len(store.executions) == 1
    sql, params = store.executions[0]
    assert "status = 'running'" in sql
    assert params[1] == 7
    assert "重试" in params[0]
    details = json.loads(params[0])
    assert details["max_stocks"] == 0
    assert details["current_step"] == "prices"
    assert details["current_step_state"] == "finished"
    assert details["progress_at"] == "2026-12-13T04:05:06+00:00"
    assert details["steps"] == {
        "prices": {
            "status": "partial", "reason": "重试", "success": 3, "failed": 1,
        }
    }

    # retry-only 等路径会直接写共享 steps；下一次 started 快照必须看见它。
    steps["universe"] = {"status": "skipped", "skipped": 5, "hidden": "omit"}
    reporter.persist("business_overview", state="started")
    details = json.loads(store.executions[-1][1][0])
    assert details["current_step_state"] == "started"
    assert details["steps"]["universe"] == {"status": "skipped", "skipped": 5}


@pytest.mark.parametrize("failure_point", ["query", "execute"])
def test_step_progress_persistence_is_non_fatal(
    failure_point: str, caplog: pytest.LogCaptureFixture,
) -> None:
    store = _ProgressStore([
        {"id": 7, "details_json": json.dumps({"job_id": "job-current"})},
    ])
    setattr(store, f"{failure_point}_error", RuntimeError("sqlite unavailable"))
    steps: dict[str, Any] = {}
    reporter = _progress_reporter(store, steps)

    with caplog.at_level(logging.WARNING, logger="tests.step_progress"):
        result = reporter.record("prices", {"status": "success", "success": 1})

    assert result == {"status": "success", "success": 1}
    assert steps["prices"] is result
    assert "步骤进度回写 job_logs 失败（不影响更新）" in caplog.text
    assert "sqlite unavailable" in caplog.text


def test_step_progress_callback_exception_still_precedes_and_skips_persistence() -> None:
    store = _ProgressStore([
        {"id": 7, "details_json": json.dumps({"job_id": "job-current"})},
    ])
    steps: dict[str, Any] = {}

    def broken_callback(name: str, step: dict[str, Any]) -> None:
        raise RuntimeError("consumer failed")

    reporter = _progress_reporter(store, steps, broken_callback)
    result = {"status": "success"}
    with pytest.raises(RuntimeError, match="consumer failed"):
        reporter.record("prices", result)

    assert steps["prices"] is result
    assert store.events == [], "旧流程中回调先于落盘；回调失败不得伪装成已完成持久化"


def test_step_progress_unknown_name_is_still_only_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _ProgressStore([])
    steps: dict[str, Any] = {}
    reporter = _progress_reporter(store, steps)

    with caplog.at_level(logging.WARNING, logger="tests.step_progress"):
        reporter.record("not_registered", {"status": "success"})

    assert steps["not_registered"] == {"status": "success"}
    assert "未登记在 app/core/update_steps.py::STEP_ORDER" in caplog.text
