"""`onboarding_metrics` 必须量到真实代码面，不能只报 app/（reports/226）。

旧输出只计 app/ 的 86,899 行，漏掉 scripts、tests/regression、frontend/src；
于是“单文件缩小/脚本搬到另一个目录”会被误读为项目真的变轻。这里钉住新增字段、
前端 CSS 不混入源码行、以及 Day-1 必读文档的逐份拆分。
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
_SCRIPT = PROJECT_ROOT / "scripts" / "onboarding_metrics.py"


def _load():
    spec = importlib.util.spec_from_file_location("_vd_onboarding_metrics_scope", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_collect_counts_real_code_face_and_day1_docs(tmp_path: pathlib.Path) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "s.py").write_text("# s1\n# s2\n# s3\n", encoding="utf-8")
    (tmp_path / "tests" / "regression").mkdir(parents=True)
    (tmp_path / "tests" / "regression" / "test_a.py").write_text(
        "# t1\n# t2\n# t3\n# t4\n", encoding="utf-8",
    )
    (tmp_path / "frontend" / "src").mkdir(parents=True)
    (tmp_path / "frontend" / "src" / "a.ts").write_text(
        "const a = 1;\nconst b = 2;\nconst c = 3;\nconst d = 4;\nconst e = 5;\n",
        encoding="utf-8",
    )
    # CSS 不是 TS/Vue 源码，不能把它混入 frontend_src LOC。
    (tmp_path / "frontend" / "src" / "style.css").write_text("a\n" * 10, encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("abc\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "STATUS.md").write_text("state\n", encoding="utf-8")

    metrics = _load().collect(tmp_path)

    assert metrics.app_files == 1 and metrics.app_loc == 2
    assert metrics.scripts_files == 1 and metrics.scripts_loc == 3
    assert metrics.tests_regression_files == 1 and metrics.tests_regression_loc == 4
    assert metrics.frontend_src_files == 1 and metrics.frontend_src_loc == 5
    assert metrics.code_face_files == 4 and metrics.code_face_loc == 14
    assert metrics.day1_docs_chars == 10
    assert metrics.day1_docs["AGENTS.md"] == 4
    assert metrics.day1_docs["docs/STATUS.md"] == 6

    flat = _load()._flat(metrics)
    assert flat["scripts_loc"] == 3
    assert flat["tests_regression_loc"] == 4
    assert flat["frontend_src_loc"] == 5
    assert flat["code_face_loc"] == 14
