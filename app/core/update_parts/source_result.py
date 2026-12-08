"""抓取结果的**纯判读**（契约 §1）：给我一个 FetchResult / 异常，我告诉你是哪种结果。

## 为什么单独一个模块（依据 S15，reports/140 §2.5 拆分第 6 块）

这四个函数原本躺在 `app/core/update.py` 顶部（`_is_duckdb_fatal` /
`_source_error_kind` / `_source_skipped_codes` / `_source_truncated`），
全是无状态判定：**不碰存储、不持实例、不看时钟**，因此可以整块平移，
风险只在于"口径被别人抄第二份"。分类错一处的代价已经付过：
reports/118 D 里 `source_unsupported` 被上层结算成 missing 并删 retry，
环境故障于是伪装成"该票永远没数据"。所以口径必须只有一份，并且放在
最容易被逐值对拍的地方（`tests/regression/test_source_result_contract.py`）。

## 搬移约定

* 函数体（含 docstring）逐字平移，只把私有名前缀去掉：搬出去之后它们是
  这个模块的**公开 API**，`update.py` 再用导入别名把旧私有名接回去
  （`_source_error_kind = source_error_kind`），于是
  `update_parts/prices_step.py` 里 `update_module._source_error_kind` 拿到的
  仍是**同一个函数对象**，既有调用点与测试一行都不用改。
* 本包铁律：**禁止** `from app.core.update import ...`（会成循环依赖）。
  本模块不 import 任何 `app.*`。
"""

from __future__ import annotations

from typing import Any


def is_duckdb_fatal(error: Exception) -> bool:
    """DuckDB 致命错误（连接失效类）检测，用于 retry 隔离时的原因标注。

    2026-08-14 红队 F1：ART 索引损坏时 DELETE 抛 FatalException 且连接
    随后 invalidated；此类错误重试无意义，应在原因里引导重建索引。
    """
    text = f"{type(error).__name__} {error}".lower()
    return "fatalexception" in text or "invalidated" in text or "must be restarted" in text


def source_error_kind(result: Any) -> str:
    """Read a fetch result's ``metadata.error_kind`` (contract §1).

    只有明确的分类才被采用：``none``（"没错误"）出现在失败路径上说明适配器
    漏标，按 ``source_unavailable`` 处理——真故障宁可贵一点也不能被当成合法空。
    用 ``getattr`` 容错，``error_kind`` 字段缺失时同样回落到旧行为。
    """
    metadata = getattr(result, "metadata", None)
    kind = str(getattr(metadata, "error_kind", "") or "").strip()
    if kind and kind != "none":
        return kind
    return "source_unavailable"


def source_skipped_codes(result: Any) -> dict[str, str]:
    """Read a fetch result's ``metadata.skipped_codes`` (code → reason), if any."""
    metadata = getattr(result, "metadata", None)
    skipped = getattr(metadata, "skipped_codes", None)
    if not isinstance(skipped, dict):
        return {}
    return {str(code): str(reason or "") for code, reason in skipped.items() if code}


def source_truncated(result: Any) -> bool:
    """Whether a fetch result is a legitimate-but-truncated response (contract §1)."""
    metadata = getattr(result, "metadata", None)
    return bool(getattr(metadata, "truncated", False)) or (
        source_error_kind(result) == "truncated_ok"
    )
