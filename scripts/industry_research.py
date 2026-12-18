"""行业研究入口（只读）— 读取真实 L/P 行业面板 artifact，输出信任分层、覆盖/缺口、ledger 非PIT 声明与筛选结果。

用法（见 --help）::

    uv run --locked python scripts/industry_research.py --mode L
    uv run --locked python scripts/industry_research.py --artifact .planning/.../real-industry-panel-L-capco-20250506-nonpitfix.json --json
    uv run --locked python scripts/industry_research.py --mode L --industry C --metric roic_nopat_median --min-value 0.05 --top 5
    uv run --locked python scripts/industry_research.py --mode P
    uv run --locked python scripts/industry_research.py --run --mode L

信任契约（任何输出都必须成立）:
- L = 探索性 / latest-restated / 非PIT / 不可用于回测认证或 alpha；ROIC/capex/fcf 部分输入来自
  not_mapped 非PIT 派生 ledger，即使指标显示 ok 也不是可信 PIT 值。
- P = PIT 认证标签路径；当前真实 artifact 为 0 行 / FAIL（行业标签未 certified，5146/5146 unknown）。
  审计字段 audit.backtest_eligible=true 只是 P 路径的合约标记，不代表存在可回测面板。
- 任何输出都明确: no trusted PIT industry panel / no usable industry-ROIC backtest。
- 本入口不写 DB、不写 artifact、不认证任何结果；只做描述面板读取 + 探索性筛选。
- 若 artifact 声称 L 却 backtest_eligible/CERTIFIED，或 P 使用 latest-restated，直接拒绝（fail-safe）。

退出码: 0 = 成功（含 P 阻断态正常展示）；2 = 输入/筛选错误（artifact 缺失/损坏、未知行业/指标、
空筛选、L 空面板、信任合约冲突、--run 失败）。错误态不输出任何伪造行业行。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections import Counter
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PLANNING = ROOT / ".planning/2026-12-17-backtest-completion"
DEFAULT_L_ARTIFACT = PLANNING / "real-industry-panel-L-capco-20250506-nonpitfix.json"
DEFAULT_P_ARTIFACT = PLANNING / "real-industry-panel-P-capco-20250506.json"
L_DEFINITION = ROOT / "app/resources/backtest/L_latest_restated_descriptive_only_20250506.json"
P_DEFINITION = ROOT / "app/resources/backtest/P_reject_zero_certified_labels_20250506.json"
DEFAULT_STAGING = PLANNING / "backtest-staging-supplemented-baostock-actions-sina6-terminals"

SCHEMA_VERSION = "industry_research_v1"
TRUST_NOTICE = (
    "本入口绝不认证任何行业面板：L = 探索性 / latest-restated / 非PIT / 不可用于回测认证或alpha；"
    "P 当前 = 0行/FAIL（行业标签未certified）。"
    "NO TRUSTED PIT INDUSTRY PANEL / 无可信 PIT 行业面板；"
    "NO USABLE INDUSTRY-ROIC BACKTEST / 无可用行业 ROIC 回测。"
)
EXPLICIT_CLAIMS = [
    "NO TRUSTED PIT INDUSTRY PANEL — 当前无可信 PIT 行业面板",
    "NO USABLE INDUSTRY-ROIC BACKTEST — 当前无可用行业 ROIC 回测",
    "no trusted PIT industry panel / no usable industry-ROIC backtest",
]
RELATED = {
    "backtest_cli": (
        "uv run --locked python -m app.cli.main backtest run --definition <DEF> "
        "--staging-dir <STAGING> [--output <RUN.json>]  # python -m app.cli.main backtest --help"
    ),
    "primary_evidence": (
        ".planning/2026-12-17-backtest-completion/"
        "cli-real-ab-full-walkforward-200d-baostock-supplemented-actions-sina5-terminals-"
        "entrysusp90-suspbridge-exitdefer500-settlethroughdelist-delistfix.json"
    ),
    "extended_evidence": (
        ".planning/2026-12-17-backtest-completion/"
        "cli-real-ab-full-2025holdout-baostock-supplemented-actions-sina6-terminals-"
        "entrysusp90-suspbridge-exitdefer500-settlethroughdelist-delistfix.json"
    ),
    "forward_preregistration": "app/resources/backtest/preregistration_forward_2027.json",
    "scope_note": (
        "回测 primary 9/9 CERTIFIED（2016–2024）与 extended 10/10 CERTIFIED（2016–2025）仅为"
        "数据/样本门禁证据；extended 是 post-selection 探索、不是前瞻 OOS；两者都不是 alpha，"
        "也不是行业 ROIC 回测。2027 前瞻仅有预注册协议、尚无结果。本 L/P 行业面板不能替代或补充"
        "上述认证，也不构成任何 alpha/可用行业回测声明。"
    ),
}
DEFAULT_SUMMARY_METRICS = (
    "roic_nopat_median",
    "roic_nopat_median_5y",
    "roic_hurdle_share",
    "cr3",
    "pe_median",
)
METRIC_LABELS = {
    "roic_nopat_median": "ROIC(NOPAT)中位",
    "roic_nopat_median_5y": "ROIC(NOPAT)5y中位",
    "roic_operating_median_5y": "ROIC(营业)5y中位",
    "roic_hurdle_share": "ROIC超hurdle占比",
    "profit_loss_year_count": "亏损年数",
    "profit_growth_volatility": "利润增速波动",
    "cr3": "CR3",
    "cr5": "CR5",
    "hhi": "HHI",
    "leader_top3_stability": "Top3稳定性",
    "capex_to_ocf": "capex/OCF",
    "fcf_to_net_profit": "FCF/净利",
    "pe_median": "PE中位",
    "pb_median": "PB中位",
    "pe_percentile": "PE分位",
    "pb_percentile": "PB分位",
}
EXAMPLES = """\
示例（只读，不写 DB）:
  uv run --locked python scripts/industry_research.py --mode L
  uv run --locked python scripts/industry_research.py --mode L --json
  uv run --locked python scripts/industry_research.py --mode L --industry C --metric roic_nopat_median
  uv run --locked python scripts/industry_research.py --mode L --industry 制造 --metric roic_nopat_median --min-value 0.05 --top 5
  uv run --locked python scripts/industry_research.py --mode P
  uv run --locked python scripts/industry_research.py --run --mode L     # 调现有 industry_panel runner（真实 staging，只读）
  uv run --locked python scripts/industry_research.py --artifact <RUN.json> --mode <L|P> [--json]

退出码: 0 = 成功（P 阻断态正常展示）；2 = 输入/筛选错误，不输出任何伪造行业行。
信任声明: L = 探索性 / latest-restated / 非PIT / 不可用于回测认证或alpha；P 当前 = 0行/FAIL
（行业标签未certified）；NO TRUSTED PIT INDUSTRY PANEL / NO USABLE INDUSTRY-ROIC BACKTEST。
"""


class ResearchInputError(ValueError):
    """可读、可结构化输出的输入/筛选/信任合约错误；调用方据此返回退出码 2。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.details = details

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "details": self.details,
        }


def _num(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _metric_ok(metric: Any) -> bool:
    return (
        isinstance(metric, dict)
        and metric.get("status") == "ok"
        and metric.get("value") is not None
        and _num(metric.get("value"))
    )


def _null_reason(metric: Any) -> str:
    if not isinstance(metric, dict):
        return "metric_absent"
    reason = metric.get("null_reason")
    if reason:
        return str(reason)
    status = metric.get("status")
    if status == "ok":
        return "status_ok_but_null_value"
    return str(status or "unknown")


def _fmt_int(value: Any) -> str:
    return f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else "-"


def _fmt_counts(counts: Mapping[str, Any]) -> str:
    if not counts:
        return "-"
    return ", ".join(f"{key}={_fmt_int(val)}" for key, val in counts.items())


def _validate_trust_contract(record: Mapping[str, Any], mode: str) -> None:
    payload = record["payload"]
    audit = record.get("audit") if isinstance(record.get("audit"), dict) else {}
    problems: list[str] = []
    if mode == "L":
        if record.get("verdict") == "CERTIFIED":
            problems.append("verdict=CERTIFIED")
        if payload.get("backtest_eligible") is True:
            problems.append("payload.backtest_eligible=true")
        if audit.get("backtest_eligible") is True:
            problems.append("audit.backtest_eligible=true")
        if audit.get("pit_only") is True:
            problems.append("audit.pit_only=true")
        if "latest_restated_used" in audit and audit.get("latest_restated_used") is False:
            problems.append("audit.latest_restated_used=false")
        if problems:
            raise ResearchInputError(
                "trust_contract_violation",
                "L (latest-restated) artifact 违反信任合约: " + "; ".join(problems)
                + "；拒绝作为可信/可回测面板呈现。",
                hint="L 只能是描述性、非PIT、backtest_eligible=false；请重新生成/审查该 artifact。",
                details={"artifact_mode": mode, "violations": problems},
            )
    else:
        if audit.get("latest_restated_used") is True:
            problems.append("audit.latest_restated_used=true")
        if "pit_only" in audit and audit.get("pit_only") is not True:
            problems.append("audit.pit_only=false")
        if payload.get("non_pit_latest_only_derived_inputs"):
            problems.append("payload contains non_pit_latest_only_derived_inputs")
        if problems:
            raise ResearchInputError(
                "trust_contract_violation",
                "P artifact 违反信任合约: " + "; ".join(problems)
                + "；P 不允许使用 latest-restated/非PIT 输入，拒绝呈现。",
                hint="P 必须是 pit_only=true、latest_restated_used=false 且不含 non-PIT ledger；请审查该 artifact。",
                details={"artifact_mode": mode, "violations": problems},
            )


def _validate_rows(rows: Any) -> None:
    if not isinstance(rows, list):
        raise ResearchInputError(
            "artifact_invalid_rows",
            "artifact payload.rows 不是列表；无法读取行业面板。",
            hint="传 --artifact 指向真实 industry_panel run JSON（payload.rows 为行业行列表）。",
        )
    seen_codes: set[str] = set()
    required = (
        "industry_code",
        "industry_name",
        "n_stocks",
        "n_financial_valid",
        "n_price_valid",
        "metrics",
    )
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ResearchInputError(
                "artifact_invalid_row",
                f"payload.rows[{index}] 不是对象。",
                details={"row_index": index},
            )
        missing = [key for key in required if key not in row]
        if missing:
            raise ResearchInputError(
                "artifact_invalid_row",
                f"payload.rows[{index}] 缺少字段: {', '.join(missing)}。",
                details={"row_index": index, "missing": missing},
            )
        code = row["industry_code"]
        if not isinstance(code, str) or not code.strip():
            raise ResearchInputError(
                "artifact_invalid_row",
                f"payload.rows[{index}].industry_code 必须是非空字符串。",
                details={"row_index": index},
            )
        if code in seen_codes:
            raise ResearchInputError(
                "artifact_invalid_row",
                f"payload.rows[{index}] 行业代码重复: {code!r}。",
                details={"row_index": index, "industry_code": code},
            )
        seen_codes.add(code)
        if not isinstance(row["industry_name"], str):
            raise ResearchInputError(
                "artifact_invalid_row",
                f"payload.rows[{index}].industry_name 必须是字符串。",
                details={"row_index": index},
            )
        for key in ("n_stocks", "n_financial_valid", "n_price_valid"):
            value = row[key]
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ResearchInputError(
                    "artifact_invalid_row",
                    f"payload.rows[{index}].{key} 必须是非负整数，实际 {value!r}。",
                    details={"row_index": index, "field": key},
                )
        metrics = row["metrics"]
        if not isinstance(metrics, dict):
            raise ResearchInputError(
                "artifact_invalid_row",
                f"payload.rows[{index}].metrics 必须是对象。",
                details={"row_index": index},
            )
        for name, metric in metrics.items():
            if not isinstance(name, str) or not name:
                raise ResearchInputError(
                    "artifact_invalid_row",
                    f"payload.rows[{index}].metrics 含非法指标名: {name!r}。",
                    details={"row_index": index},
                )
            if not isinstance(metric, dict):
                raise ResearchInputError(
                    "artifact_invalid_metric",
                    f"payload.rows[{index}].metrics[{name!r}] 必须是对象。",
                    details={"row_index": index, "metric": name},
                )
            if "value" not in metric or "status" not in metric:
                raise ResearchInputError(
                    "artifact_invalid_metric",
                    f"payload.rows[{index}].metrics[{name!r}] 缺 value/status。",
                    details={"row_index": index, "metric": name},
                )
            value = metric.get("value")
            if value is not None and not _num(value):
                raise ResearchInputError(
                    "artifact_invalid_metric",
                    f"payload.rows[{index}].metrics[{name!r}].value 非有限数值: {value!r}。",
                    details={"row_index": index, "metric": name},
                )
            if not isinstance(metric.get("status"), str) or not metric["status"]:
                raise ResearchInputError(
                    "artifact_invalid_metric",
                    f"payload.rows[{index}].metrics[{name!r}].status 必须是非空字符串。",
                    details={"row_index": index, "metric": name},
                )
            for key in ("n_effective", "n_total"):
                value = metric.get(key)
                if value is not None and (
                    not isinstance(value, int) or isinstance(value, bool) or value < 0
                ):
                    raise ResearchInputError(
                        "artifact_invalid_metric",
                        f"payload.rows[{index}].metrics[{name!r}].{key} 必须是非负整数或 null。",
                        details={"row_index": index, "metric": name, "field": key},
                    )
            reason = metric.get("null_reason")
            if reason is not None and not isinstance(reason, str):
                raise ResearchInputError(
                    "artifact_invalid_metric",
                    f"payload.rows[{index}].metrics[{name!r}].null_reason 必须是字符串或 null。",
                    details={"row_index": index, "metric": name},
                )


def validate_record(record: Any) -> None:
    """结构 + 信任合约校验；失败即抛 ResearchInputError，绝不静默修补/伪造。"""
    if not isinstance(record, dict):
        raise ResearchInputError(
            "artifact_not_object",
            "artifact 顶层不是 JSON 对象。",
            hint="传真实 industry_panel run JSON（含 payload.mode / payload.rows）。",
        )
    payload = record.get("payload")
    if not isinstance(payload, dict):
        raise ResearchInputError(
            "artifact_missing_payload",
            "artifact 缺少 payload 对象；不是可读取的 run artifact。",
            hint="传真实 industry_panel run JSON（含 payload.mode / payload.rows）。",
        )
    mode = payload.get("mode")
    if mode not in ("L", "P"):
        raise ResearchInputError(
            "artifact_invalid_mode",
            f"payload.mode 必须是 'L' 或 'P'，实际 {mode!r}；无法确定信任分层，拒绝读取。",
            hint="该入口只接受 industry_panel 的 L/P artifact。",
            details={"payload_mode": mode, "top_level_mode": record.get("mode")},
        )
    _validate_trust_contract(record, mode)
    _validate_rows(payload.get("rows"))


def _artifact_meta(target: Path, raw: bytes, record: Mapping[str, Any]) -> dict[str, Any]:
    defn = record.get("definition") if isinstance(record.get("definition"), dict) else {}
    return {
        "kind": "artifact",
        "path": str(target),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "run_id": record.get("run_id"),
        "engine_version": record.get("engine_version"),
        "generated_at": record.get("generated_at"),
        "verdict": record.get("verdict"),
        "reason_codes": list(record.get("reason_codes") or []),
        "config_hash": record.get("config_hash"),
        "snapshot_hash": record.get("snapshot_hash"),
        "result_hash": record.get("result_hash"),
        "definition_name": defn.get("name"),
        "audit": record.get("audit") if isinstance(record.get("audit"), dict) else {},
        "read_only": True,
        "db_written": False,
    }


def load_artifact(path: str | Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """读取并校验真实/合成 artifact JSON；返回 (record, meta)。不写任何文件/DB。"""
    target = Path(path).expanduser()
    if not target.is_file():
        raise ResearchInputError(
            "artifact_not_found",
            f"artifact 不存在或不是文件: {target}",
            hint="传 --artifact PATH（真实 L/P run JSON），或用 --run --mode L|P 调现有 runner。",
            details={"path": str(target)},
        )
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise ResearchInputError(
            "artifact_unreadable",
            f"无法读取 artifact: {target}: {exc}",
            hint="检查文件权限与路径。",
            details={"path": str(target)},
        ) from exc
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ResearchInputError(
            "artifact_invalid_encoding",
            f"artifact 不是合法 UTF-8: {target}: {exc}",
            details={"path": str(target)},
        ) from exc
    try:
        record = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ResearchInputError(
            "artifact_invalid_json",
            f"artifact 不是合法 JSON: {target}: {exc}",
            hint="传真实 industry_panel run JSON；本入口不会对坏 artifact 做任何修补或伪造。",
            details={
                "path": str(target),
                "line": exc.lineno,
                "column": exc.colno,
                "reason": exc.msg,
            },
        ) from exc
    if not isinstance(record, dict):
        raise ResearchInputError(
            "artifact_not_object",
            "artifact 顶层不是 JSON 对象。",
            hint="传真实 industry_panel run JSON（含 payload.mode / payload.rows）。",
            details={"path": str(target)},
        )
    validate_record(record)
    return record, _artifact_meta(target, raw, record)


def _definition_mode(definition_path: Path) -> str:
    if not definition_path.is_file():
        raise ResearchInputError(
            "definition_not_found",
            f"definition 不存在或不是文件: {definition_path}",
            hint="传 --definition PATH 指向现有 industry_panel 定义（L/P），或省略以用默认真实定义。",
            details={"path": str(definition_path)},
        )
    try:
        definition = json.loads(definition_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ResearchInputError(
            "definition_invalid",
            f"definition 无法读取/解析: {definition_path}: {exc}",
            details={"path": str(definition_path)},
        ) from exc
    if not isinstance(definition, dict):
        raise ResearchInputError(
            "definition_invalid",
            f"definition 顶层不是对象: {definition_path}",
            details={"path": str(definition_path)},
        )
    panel = definition.get("panel")
    if not isinstance(panel, dict):
        raise ResearchInputError(
            "definition_invalid",
            f"definition 缺少 panel 对象: {definition_path}",
            hint="该入口只支持 mode=industry_panel 的 L/P 定义。",
            details={"path": str(definition_path)},
        )
    mode = panel.get("mode")
    if mode is None:
        mode = "P"  # 与 engine.run_backtest 的 panel.mode 默认值一致
    if mode not in ("L", "P"):
        raise ResearchInputError(
            "definition_invalid",
            f"definition panel.mode 必须是 'L' 或 'P'，实际 {mode!r}: {definition_path}",
            details={"path": str(definition_path), "panel_mode": mode},
        )
    return str(mode)


def run_panel_definition(
    definition_path: str | Path, staging_dir: str | Path
) -> tuple[dict[str, Any], dict[str, Any]]:
    """可选 --run：调用现有 industry_panel runner（读取真实 staging；不写 DB/不写输出 JSON）。"""
    def_file = Path(definition_path).expanduser()
    stage_dir = Path(staging_dir).expanduser()
    if not stage_dir.is_dir():
        raise ResearchInputError(
            "staging_dir_not_found",
            f"staging 目录不存在或不是目录: {stage_dir}",
            hint="用 --staging-dir 指向真实 backtest-staging 目录（含 financial.parquet 等）。",
            details={"path": str(stage_dir)},
        )
    from app.core.backtest.contracts import BacktestError
    from app.core.backtest.runner import run_definition_from_staging

    try:
        envelope = run_definition_from_staging(def_file, stage_dir)
    except BacktestError as exc:
        raise ResearchInputError(
            "run_failed",
            f"调用现有 industry_panel runner 失败: {exc}",
            hint="检查 definition、staging 目录完整性；也可直接读取已有 artifact（--artifact）。",
            details={"definition": str(def_file), "staging_dir": str(stage_dir)},
        ) from exc
    record = envelope.get("result") if isinstance(envelope, dict) else None
    if not isinstance(record, dict):
        raise ResearchInputError(
            "run_failed",
            "现有 runner 未返回可解析的 result 记录。",
            details={"definition": str(def_file), "staging_dir": str(stage_dir)},
        )
    validate_record(record)
    defn = record.get("definition") if isinstance(record.get("definition"), dict) else {}
    meta = {
        "kind": "run",
        "path": str(def_file),
        "sha256": None,
        "definition_path": str(def_file),
        "staging_dir": str(stage_dir),
        "run_id": record.get("run_id"),
        "engine_version": record.get("engine_version"),
        "generated_at": record.get("generated_at"),
        "verdict": record.get("verdict"),
        "reason_codes": list(record.get("reason_codes") or []),
        "config_hash": record.get("config_hash"),
        "snapshot_hash": record.get("snapshot_hash"),
        "result_hash": record.get("result_hash"),
        "definition_name": defn.get("name"),
        "audit": record.get("audit") if isinstance(record.get("audit"), dict) else {},
        "staging_manifest": envelope.get("staging_manifest"),
        "staging_warnings": envelope.get("staging_warnings"),
        "price_window": envelope.get("price_window"),
        "read_only": True,
        "db_written": False,
    }
    return record, meta


def _metric_catalog(rows: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for name in row["metrics"]:
            if name not in seen:
                seen.add(name)
                names.append(name)
    return names


def _coverage(rows: list[dict[str, Any]], payload: Mapping[str, Any]) -> dict[str, Any]:
    names = _metric_catalog(rows)
    metrics_out: list[dict[str, Any]] = []
    for name in names:
        ok_industries = 0
        missing_rows = 0
        n_eff_sum = 0
        n_total_all = 0
        values: list[float] = []
        reasons: Counter[str] = Counter()
        units: Counter[str] = Counter()
        for row in rows:
            metric = row["metrics"].get(name)
            if not isinstance(metric, dict):
                missing_rows += 1
                reasons["metric_absent"] += 1
                continue
            if metric.get("unit"):
                units[str(metric["unit"])] += 1
            nt = metric.get("n_total")
            if isinstance(nt, int) and not isinstance(nt, bool) and nt >= 0:
                n_total_all += nt
            if _metric_ok(metric):
                ok_industries += 1
                values.append(float(metric["value"]))
                ne = metric.get("n_effective")
                if isinstance(ne, int) and not isinstance(ne, bool) and ne >= 0:
                    n_eff_sum += ne
            else:
                reasons[_null_reason(metric)] += 1
        metric_out: dict[str, Any] = {
            "metric": name,
            "unit": units.most_common(1)[0][0] if units else None,
            "ok_industries": ok_industries,
            "null_industries": len(rows) - ok_industries,
            "n_industries": len(rows),
            "ok_ratio": round(ok_industries / len(rows), 4) if rows else None,
            "n_effective_sum_ok_rows": n_eff_sum,
            "n_total_sum_all_rows": n_total_all,
            "value_min": min(values) if values else None,
            "value_max": max(values) if values else None,
            "null_reason_counts": dict(sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))),
        }
        if missing_rows:
            metric_out["rows_missing_metric"] = missing_rows
        metrics_out.append(metric_out)

    industries_out: list[dict[str, Any]] = []
    for row in rows:
        ok_count = 0
        reasons: Counter[str] = Counter()
        for name in names:
            metric = row["metrics"].get(name)
            if _metric_ok(metric):
                ok_count += 1
            else:
                reasons[_null_reason(metric)] += 1
        industries_out.append(
            {
                "industry_code": row["industry_code"],
                "industry_name": row["industry_name"],
                "n_stocks": row["n_stocks"],
                "n_financial_valid": row["n_financial_valid"],
                "n_price_valid": row["n_price_valid"],
                "ok_metrics": ok_count,
                "null_metrics": len(names) - ok_count,
                "null_reason_counts": dict(sorted(reasons.items())),
            }
        )

    cells = len(rows) * len(names)
    ok_cells = sum(m["ok_industries"] for m in metrics_out)
    all_reasons: Counter[str] = Counter()
    for metric in metrics_out:
        for reason, count in metric["null_reason_counts"].items():
            all_reasons[reason] += count

    n_stocks_total = sum(row["n_stocks"] for row in rows)
    n_fin_valid_total = sum(row["n_financial_valid"] for row in rows)
    n_price_valid_total = sum(row["n_price_valid"] for row in rows)
    universe = payload.get("n_universe_listed_asof")
    unknown = payload.get("n_industry_unknown")
    return {
        "metrics": metrics_out,
        "industries": industries_out,
        "totals": {
            "n_industries": len(rows),
            "n_metrics": len(names),
            "cells": cells,
            "ok_cells": ok_cells,
            "null_cells": cells - ok_cells,
            "ok_cells_ratio": round(ok_cells / cells, 4) if cells else None,
            "null_reason_counts": dict(sorted(all_reasons.items())),
            "n_stocks_total": n_stocks_total,
            "n_financial_valid_total": n_fin_valid_total,
            "n_price_valid_total": n_price_valid_total,
            "n_universe_listed_asof": universe,
            "n_industry_unknown": unknown,
            "stock_membership_ratio": (
                round(n_stocks_total / universe, 4) if isinstance(universe, int) and universe else None
            ),
        },
    }


def _ledger_notice(payload: Mapping[str, Any]) -> dict[str, Any]:
    mode = payload.get("mode")
    raw = payload.get("non_pit_latest_only_derived_inputs")
    if not isinstance(raw, dict) or not raw.get("present"):
        notice = (
            "该 P artifact 不含 latest-only 派生输入 ledger；P 路径未使用 latest-restated/"
            "latest-only 输入（audit.latest_restated_used=false）。"
            if mode == "P"
            else "该 L artifact 未声明 latest-only 派生输入 ledger；仍仅为 latest-restated 描述、"
            "非PIT、不可用于回测认证或alpha。"
        )
        return {"present": False, "mode": mode, "notice": notice}
    ledger = raw.get("ledger") if isinstance(raw.get("ledger"), dict) else {}
    used = raw.get("fields_stock_year_counts") if isinstance(raw.get("fields_stock_year_counts"), dict) else {}
    raw_fields = ledger.get("fields") if isinstance(ledger.get("fields"), dict) else {}
    review = ledger.get("review_status") if isinstance(ledger.get("review_status"), dict) else {}
    n_rows = ledger.get("n_rows")
    notice = (
        f"L 描述面板实际消费非PIT latest-only 派生输入: {_fmt_counts(used)}; "
        f"独立 ledger {_fmt_int(n_rows)} 行（原始字段 {_fmt_counts(raw_fields)}）; "
        f"review_status={_fmt_counts(review)}; 涉及 {_fmt_int(raw.get('n_stocks'))} 只; "
        f"sha256={ledger.get('sha256')}; "
        "仅L描述，非PIT，不可用于回测认证或alpha。"
    )
    return {
        "present": True,
        "mode": mode,
        "notice": notice,
        "source": raw.get("source"),
        "policy": raw.get("policy") or ledger.get("policy"),
        "n_stocks": raw.get("n_stocks"),
        "fields_stock_year_counts": dict(used),
        "ledger": {
            "present": ledger.get("present"),
            "n_rows": ledger.get("n_rows"),
            "fields": dict(raw_fields),
            "review_status": dict(review),
            "source": ledger.get("source"),
            "allowed_fields": list(ledger.get("allowed_fields") or []),
            "policy": ledger.get("policy"),
            "sha256": ledger.get("sha256"),
        },
    }


def _build_trust(record: Mapping[str, Any]) -> dict[str, Any]:
    payload = record["payload"]
    mode = payload["mode"]
    rows = payload["rows"]
    verdict = str(record.get("verdict") or "UNKNOWN")
    reasons = [str(x) for x in (record.get("reason_codes") or [])]
    audit = record.get("audit") if isinstance(record.get("audit"), dict) else {}
    unknown = payload.get("n_industry_unknown")
    universe = payload.get("n_universe_listed_asof")
    blocked = mode == "P" and len(rows) == 0
    trust: dict[str, Any] = {
        "mode": mode,
        "tier": "",
        "mode_banner": "",
        "explicit_claims": list(EXPLICIT_CLAIMS),
        "latest_restated": mode == "L",
        "non_pit": mode == "L",
        "pit": mode == "P" and len(rows) > 0,
        "intended_pit": mode == "P",
        "artifact_audit_backtest_eligible": audit.get("backtest_eligible"),
        "backtest_eligible": False,
        "usable_for_backtest_certification": False,
        "usable_for_alpha": False,
        "trusted_pit_industry_panel": False,
        "usable_industry_roic_backtest": False,
        "descriptive_only": mode == "L",
        "blocked": blocked,
        "verdict": verdict,
        "reason_codes": reasons,
        "notes": [],
    }
    if mode == "L":
        trust["tier"] = "T2_EXPLORATORY_DESCRIPTIVE_NON_PIT"
        trust["mode_banner"] = "L = 探索性 / latest-restated / 非PIT / 不可用于回测认证或alpha"
        trust["notes"] = [
            "L 为 latest-restated（非PIT）描述面板：仅可用于探索性描述/覆盖检查；"
            "不可用于回测认证、行业ROIC可用性判断或alpha结论。",
            "ROIC/capex/fcf 的部分输入来自 not_mapped 非PIT latest-only ledger；"
            "即使指标显示 ok，也不是可信PIT值。",
            "该面板未经过独立PIT认证；任何行业排名/筛选命中只是探索性观察，不是投资/策略证据。",
        ]
        if not isinstance(payload.get("non_pit_latest_only_derived_inputs"), dict):
            trust["notes"][1] = "该 L artifact 未声明 latest-only ledger，但仍为 latest-restated 非PIT描述，"
            trust["notes"][1] += "不可用于回测认证或alpha。"
    elif blocked:
        trust["tier"] = "T3_OPEN_DATA_GAP_P_BLOCKED"
        trust["mode_banner"] = (
            "P = 0行/FAIL / 行业标签未certified / PIT路径被阻断 — "
            "不可用作可信PIT面板、回测认证或alpha"
        )
        reason_text = ", ".join(reasons) if reasons else "no rows"
        block = {
            "verdict": verdict,
            "reason_codes": reasons,
            "n_universe_listed_asof": universe,
            "n_industry_unknown": unknown,
            "explanation": (
                f"行业标签未certified -> certified_only 的P路径无认证标签 -> "
                f"n_industry_unknown={_fmt_int(unknown)}/{_fmt_int(universe)} -> rows=0 -> "
                f"FAIL({reason_text})；未伪造行业行。"
            ),
        }
        trust["p_block"] = block
        trust["notes"] = [
            "P 路径要求 certified=True 的PIT行业标签；artifact 显示 0 行 / FAIL，"
            "不是可用面板，也不存在可用行业ROIC回测。",
            "audit.backtest_eligible=true 仅是P路径按PIT约束的合约标记，不代表存在可回测面板；"
            "0行/FAIL 下无任何可回测结果。",
            "解除阻断需行业标签认证（P0-2）与PIT有息负债/capex等输入认证；本入口不授予任何认证。",
        ]
    else:
        trust["tier"] = "P_UNREVIEWED_NOT_CERTIFIED_BY_THIS_READER"
        trust["mode_banner"] = (
            f"P = PIT认证标签路径；artifact 报告 {len(rows)} 行, verdict={verdict}；"
            "本入口不授予认证 — 不可据此声称可信PIT面板、回测认证或alpha"
        )
        trust["notes"] = [
            "本入口只是 artifact 读取器，不授予认证；未经独立认证/审查前不得称可信PIT面板"
            "或可用行业ROIC回测。",
            f"P artifact 报告 {len(rows)} 行、verdict={verdict}、reason_codes={reasons}；"
            "如实转述，不升格为认证结论。",
        ]
    return trust


def _resolve_industry(
    rows: list[dict[str, Any]], mode: str, industry: str, filter_info: dict[str, Any]
) -> list[dict[str, Any]]:
    query = industry.strip()
    if not query:
        raise ResearchInputError(
            "empty_industry",
            "--industry 不能为空或纯空白。",
            hint="用行业代码（如 C）或行业名称（如 制造业 / 制造）查询。",
        )
    lowered = query.casefold()
    matches = [
        row
        for row in rows
        if row["industry_code"].casefold() == lowered or lowered in row["industry_name"].casefold()
    ]
    if matches:
        filter_info["industry_matched"] = len(matches)
        return matches
    available = [
        {"industry_code": row["industry_code"], "industry_name": row["industry_name"], "n_stocks": row["n_stocks"]}
        for row in rows
    ]
    if mode == "P" and not rows:
        filter_info["empty_reason"] = "p_blocked_zero_certified_rows"
        filter_info["note"] = (
            "P 阻断：0行/FAIL（行业标签未certified），无法按行业筛选；未伪造任何行业行。"
        )
        return []
    available_text = "; ".join(f"{item['industry_code']} {item['industry_name']}" for item in available)
    raise ResearchInputError(
        "unknown_industry",
        f"未知/无匹配行业: {industry!r}；当前面板没有匹配的行业行（可用 {len(rows)} 个行业）。",
        hint=f"可用行业: {available_text}",
        details={"available_industries": available},
    )


def _filter_and_sort(
    rows: list[dict[str, Any]],
    mode: str,
    *,
    industry: str | None,
    metric: str | None,
    min_value: float | None,
    top: int | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    names = _metric_catalog(rows)
    filter_info: dict[str, Any] = {
        "industry": industry,
        "metric": metric,
        "min_value": min_value,
        "top": top,
        "available_rows": len(rows),
        "available_metrics": names,
        "excluded_not_ok": 0,
        "excluded_below": 0,
        "matched_before_top": 0,
        "returned": 0,
        "truncated_by_top": False,
    }
    if top is not None and top < 1:
        raise ResearchInputError(
            "invalid_top",
            f"--top 必须是 >= 1 的整数，实际 {top!r}。",
            hint="例如 --top 5 返回排序后的前 5 个行业。",
        )
    if min_value is not None:
        if metric is None:
            raise ResearchInputError(
                "min_value_requires_metric",
                "--min-value 必须与 --metric 一起使用。",
                hint="例如 --metric roic_nopat_median --min-value 0.05。",
            )
        if not _num(min_value):
            raise ResearchInputError(
                "invalid_min_value",
                f"--min-value 必须是有限数值，实际 {min_value!r}。",
                hint="ratio 指标用小数阈值（如 0.05 = 5%）。",
            )
    if metric is not None and rows and metric not in names:
        raise ResearchInputError(
            "unknown_metric",
            f"未知指标: {metric!r}；当前 artifact 不存在该指标（可用 {len(names)} 个）。",
            hint="可用指标: " + ", ".join(names),
            details={"available_metrics": names},
        )

    if industry is not None:
        selected = _resolve_industry(rows, mode, industry, filter_info)
    else:
        selected = list(rows)

    if metric is not None and min_value is not None and rows and selected:
        kept: list[dict[str, Any]] = []
        for row in selected:
            metric_value = row["metrics"].get(metric)
            if not _metric_ok(metric_value):
                filter_info["excluded_not_ok"] += 1
                continue
            if float(metric_value["value"]) >= float(min_value):
                kept.append(row)
            else:
                filter_info["excluded_below"] += 1
        if not kept:
            all_rows_ok = [
                float(row["metrics"][metric]["value"])
                for row in rows
                if _metric_ok(row["metrics"].get(metric))
            ]
            cand_ok = [
                float(row["metrics"][metric]["value"])
                for row in selected
                if _metric_ok(row["metrics"].get(metric))
            ]
            range_values = cand_ok or all_rows_ok
            cand = len(selected)
            hint = (
                "可降低 --min-value 或换指标；ratio 指标用小数（0.05 = 5%）。"
                if range_values
                else "该指标在当前 artifact 中没有任何 ok 行业（全部 null/uncomputable），无法筛选。"
            )
            raise ResearchInputError(
                "no_matching_industries",
                f"没有行业满足 {metric} >= {min_value}（候选 {cand} 个；null/非ok 排除 "
                f"{filter_info['excluded_not_ok']} 个，低于阈值排除 {filter_info['excluded_below']} 个）。",
                hint=hint,
                details={
                    "metric": metric,
                    "min_value": min_value,
                    "candidates": cand,
                    "excluded_not_ok": filter_info["excluded_not_ok"],
                    "excluded_below": filter_info["excluded_below"],
                    "ok_industries": len(cand_ok),
                    "ok_value_min": min(range_values) if range_values else None,
                    "ok_value_max": max(range_values) if range_values else None,
                    "artifact_ok_industries": len(all_rows_ok),
                    "artifact_ok_value_min": min(all_rows_ok) if all_rows_ok else None,
                    "artifact_ok_value_max": max(all_rows_ok) if all_rows_ok else None,
                },
            )
        selected = kept

    if metric is not None and rows:
        def _sort_key(row: dict[str, Any]) -> tuple[int, float, str]:
            metric_value = row["metrics"].get(metric)
            if _metric_ok(metric_value):
                return (0, -float(metric_value["value"]), row["industry_code"])
            return (1, 0.0, row["industry_code"])

        selected.sort(key=_sort_key)
    else:
        selected.sort(key=lambda row: row["industry_code"])

    filter_info["matched_before_top"] = len(selected)
    if top is not None and len(selected) > top:
        selected = selected[:top]
        filter_info["truncated_by_top"] = True
    filter_info["returned"] = len(selected)
    filter_info["applied"] = any(
        value is not None for value in (industry, metric, min_value, top)
    )
    if mode == "P" and not rows:
        filter_info["empty_reason"] = "p_blocked_zero_certified_rows"
        filter_info.setdefault(
            "note", "P 阻断：0行/FAIL（行业标签未certified），无法筛选；未伪造任何行业行。"
        )
    return selected, filter_info


def analyze_record(
    record: dict[str, Any],
    meta: dict[str, Any],
    *,
    industry: str | None = None,
    metric: str | None = None,
    min_value: float | None = None,
    top: int | None = None,
) -> dict[str, Any]:
    """把已校验的 L/P artifact 转为带信任分层、覆盖/缺口、ledger 声明与筛选结果的结构化报告。"""
    validate_record(record)
    payload = record["payload"]
    mode = payload["mode"]
    rows: list[dict[str, Any]] = payload["rows"]
    if mode == "L" and not rows:
        raise ResearchInputError(
            "empty_panel",
            "L artifact 的行业面板为 0 行，无可输出的描述面板；不会伪造行业行。",
            hint="检查 artifact 是否完整，或用 --run --mode L 重新运行真实 staging 生成面板。",
            details={"mode": mode, "artifact_path": meta.get("path"), "n_universe_listed_asof": payload.get("n_universe_listed_asof")},
        )
    selected, filter_info = _filter_and_sort(
        rows,
        mode,
        industry=industry,
        metric=metric,
        min_value=min_value,
        top=top,
    )
    trust = _build_trust(record)
    coverage = _coverage(rows, payload)
    ledger = _ledger_notice(payload)
    panel = {
        "mode": mode,
        "as_of_date": payload.get("as_of_date"),
        "cutoff": payload.get("cutoff"),
        "taxonomy": payload.get("taxonomy"),
        "level": payload.get("level"),
        "target_year": payload.get("target_year"),
        "lookback_years": payload.get("lookback_years"),
        "hurdle": payload.get("hurdle"),
        "hurdle_basis": payload.get("hurdle_basis"),
        "price_date": payload.get("price_date"),
        "formula_version": payload.get("formula_version"),
        "n_universe_listed_asof": payload.get("n_universe_listed_asof"),
        "n_industry_unknown": payload.get("n_industry_unknown"),
        "n_industry_unknown_rows": len(payload.get("industry_unknown_codes") or []),
        "backtest_eligible_claimed": payload.get("backtest_eligible"),
        "warnings": list(payload.get("warnings") or []),
        "panel_notes": payload.get("panel_notes") if isinstance(payload.get("panel_notes"), dict) else {},
    }
    messages = list(trust["explicit_claims"])
    if mode == "L":
        messages.append("L = 探索性 / latest-restated / 非PIT / 不可用于回测认证或alpha")
        messages.append(ledger["notice"])
        messages.append(
            "筛选/排序命中仅代表 latest-restated 描述数据中的观察，不是可信行业ROIC结论、"
            "不是回测信号、不是alpha。"
        )
    elif trust["blocked"]:
        messages.append("P = 0行/FAIL / 行业标签未certified；未伪造任何行业行。")
        messages.append(trust["p_block"]["explanation"])
    else:
        messages.append(
            f"P artifact 报告 {len(rows)} 行、verdict={trust['verdict']}；本入口不授予认证，"
            "不是可信PIT面板或可用回测。"
        )
    return {
        "ok": True,
        "tool": "industry_research",
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "read_only": True,
        "db_written": False,
        "mode": mode,
        "trust": trust,
        "source": meta,
        "panel": panel,
        "ledger": ledger,
        "coverage": coverage,
        "filter": filter_info,
        "rows": selected,
        "links": dict(RELATED),
        "messages": messages,
    }


def _render_value(metric: Any) -> str:
    if not _metric_ok(metric):
        return "NULL"
    value = float(metric["value"])
    unit = metric.get("unit")
    if unit == "ratio":
        return f"{value * 100:.2f}%"
    if unit == "x":
        return f"{value:.2f}x"
    if unit == "percentile_0_100":
        return f"{value:.1f}"
    if unit == "index_points_0_10000":
        return f"{value:.1f}"
    if unit == "count":
        return f"{value:.2f}" if value != int(value) else f"{int(value)}"
    return f"{value:.4g}"


def _render_cell(metric: Any) -> str:
    if _metric_ok(metric):
        return f"{_render_value(metric)}({metric.get('n_effective')}/{metric.get('n_total')})"
    return f"NULL({_null_reason(metric)})"


def _render_filter_lines(report: Mapping[str, Any], lines: list[str]) -> None:
    filt = report["filter"]
    trust = report["trust"]
    if not filt.get("applied"):
        lines.append(
            f"[筛选条件] 无 — 展示全部 {report['coverage']['totals']['n_industries']} 个行业行"
            + ("（P 阻断态 0 行）" if trust["blocked"] else "")
        )
        if trust["blocked"]:
            lines.append("  P 阻断：0行/FAIL（行业标签未certified）；筛选未命中，未伪造任何行业行。")
        return
    lines.append("[筛选条件与命中]")
    if filt.get("industry") is not None:
        lines.append(
            f"  industry={filt['industry']!r}（按代码精确或名称子串，大小写不敏感）"
            + (f" -> 匹配 {filt['industry_matched']} 行" if "industry_matched" in filt else "")
        )
    if filt.get("metric") is not None:
        lines.append(f"  metric={filt['metric']}（按值降序，NULL 置后）")
    if filt.get("min_value") is not None:
        lines.append(
            f"  min_value={filt['min_value']}（仅 status=ok 且 value >= 阈值；"
            f"null/非ok 排除 {filt['excluded_not_ok']} 个，低于阈值排除 {filt['excluded_below']} 个）"
        )
    if filt.get("top") is not None:
        lines.append(
            f"  top={filt['top']} -> 返回 {filt['returned']}/{filt['matched_before_top']}；"
            f"truncated_by_top={filt['truncated_by_top']}"
        )
    if filt.get("note"):
        lines.append(f"  说明: {filt['note']}")
    lines.append(
        f"  命中 {filt['returned']} 个行业行（全panel {filt['available_rows']} 行）"
        + ("；按 --top 截断" if filt.get("truncated_by_top") else "")
    )


def render_human(report: Mapping[str, Any]) -> str:
    """渲染研究员可读输出；信任声明始终在首屏，不依赖 --json。"""
    lines: list[str] = []
    trust = report["trust"]
    source = report["source"]
    panel = report["panel"]
    coverage = report["coverage"]
    ledger = report["ledger"]
    mode = report["mode"]
    rows = report["rows"]
    totals = coverage["totals"]
    lines.append("行业研究入口 (industry_research, read-only, 不写DB)")
    lines.append("=" * 78)
    lines.append("[信任分层] " + trust["mode_banner"])
    for claim in trust["explicit_claims"]:
        lines.append("[明确结论] " + claim)
    lines.append(f"[Tier] {trust['tier']}")
    for note in trust["notes"]:
        lines.append("[说明] " + note)
    lines.append("-" * 78)
    lines.append(f"来源: {source['kind']}  {source['path']}")
    if source.get("sha256"):
        lines.append(f"artifact sha256: {source['sha256']}")
    if source.get("definition_path"):
        lines.append(f"definition: {source['definition_path']}  staging: {source.get('staging_dir')}")
    lines.append(
        f"run_id={source.get('run_id')}  engine_version={source.get('engine_version')}  "
        f"generated_at={source.get('generated_at')}"
    )
    lines.append(
        f"verdict={source.get('verdict')}  reason_codes={json.dumps(source.get('reason_codes'), ensure_ascii=False)}"
    )
    lines.append(f"audit={json.dumps(source.get('audit'), ensure_ascii=False, default=str)}")
    lines.append(
        f"面板: mode={mode} as_of={panel.get('as_of_date')} taxonomy={panel.get('taxonomy')} "
        f"level={panel.get('level')} target_year={panel.get('target_year')} "
        f"lookback={panel.get('lookback_years')} hurdle={panel.get('hurdle')} "
        f"({panel.get('hurdle_basis')})"
    )
    lines.append(
        f"全市场: universe={_fmt_int(panel.get('n_universe_listed_asof'))} 只; "
        f"n_industry_unknown={_fmt_int(panel.get('n_industry_unknown'))}; "
        f"行业行={totals['n_industries']}; 指标数={totals['n_metrics']}"
    )

    if trust["blocked"]:
        block = trust.get("p_block") or {}
        lines.append("")
        lines.append("[P 阻断态 — 0行 / FAIL；行业标签未certified]")
        lines.append(
            f"  verdict={block.get('verdict')}  reason_codes={json.dumps(block.get('reason_codes'), ensure_ascii=False)}"
        )
        lines.append(
            f"  n_universe_listed_asof={_fmt_int(block.get('n_universe_listed_asof'))}; "
            f"n_industry_unknown={_fmt_int(block.get('n_industry_unknown'))}; rows=0"
        )
        lines.append("  " + str(block.get("explanation")))
        lines.append(
            "  audit.backtest_eligible=true 仅是P路径合约标记，不代表存在可回测面板；"
            "0行/FAIL 下无可用行业ROIC回测。"
        )
        if panel.get("warnings"):
            lines.append("  panel warnings: " + "; ".join(str(w) for w in panel["warnings"]))
        lines.append("")
        lines.append("[非PIT latest-only 派生输入 / ledger notice]")
        lines.append("  " + ledger["notice"])
        lines.append("")
        _render_filter_lines(report, lines)
        _render_links(report, lines)
        return "\n".join(lines)

    if panel.get("warnings"):
        lines.append("Panel warnings: " + "; ".join(str(w) for w in panel["warnings"]))
    lines.append("")
    lines.append("[覆盖 / 缺口]")
    membership = totals["stock_membership_ratio"]
    membership_text = f" ({membership * 100:.2f}%)" if isinstance(membership, (int, float)) else ""
    lines.append(
        f"行业行: {totals['n_industries']}; 指标数: {totals['n_metrics']}; "
        f"股票 membership 合计 n_stocks={_fmt_int(totals['n_stocks_total'])}/"
        f"{_fmt_int(totals['n_universe_listed_asof'])}{membership_text}; "
        f"n_financial_valid 合计={_fmt_int(totals['n_financial_valid_total'])}; "
        f"n_price_valid 合计={_fmt_int(totals['n_price_valid_total'])}"
    )
    ok_ratio = totals["ok_cells_ratio"]
    ok_ratio_text = f" ({ok_ratio * 100:.2f}%)" if isinstance(ok_ratio, (int, float)) else ""
    lines.append(
        f"指标单元: ok={totals['ok_cells']}/{totals['cells']}{ok_ratio_text}; "
        f"null/uncomputable={totals['null_cells']}; "
        f"全panel空值原因: {_fmt_counts(totals['null_reason_counts'])}"
    )
    lines.append("指标覆盖明细（ok行业/总行业; n_effective合计(ok行); n_total合计(全行); 值域; 空值原因）:")
    for metric in coverage["metrics"]:
        if metric["value_min"] is None:
            value_range = "-"
        else:
            value_range = f"{metric['value_min']:.4g}..{metric['value_max']:.4g}"
        lines.append(
            f"  - {metric['metric']} [{metric['unit'] or '-'}]: ok {metric['ok_industries']}/"
            f"{metric['n_industries']}; n_eff={_fmt_int(metric['n_effective_sum_ok_rows'])}; "
            f"n_total={_fmt_int(metric['n_total_sum_all_rows'])}; 值域 {value_range}; "
            f"null: {_fmt_counts(metric['null_reason_counts'])}"
        )
    lines.append("")
    lines.append("[非PIT latest-only 派生输入 / ledger notice]")
    lines.append("  " + ledger["notice"])
    if ledger.get("present"):
        led = ledger.get("ledger") or {}
        lines.append(
            f"  policy: {ledger.get('policy')}; allowed_fields={led.get('allowed_fields')}; "
            f"fields_stock_year_counts={json.dumps(ledger.get('fields_stock_year_counts'), ensure_ascii=False)}; "
            f"n_stocks={ledger.get('n_stocks')}"
        )

    lines.append("")
    _render_filter_lines(report, lines)

    if not rows:
        lines.append("")
        lines.append("[行业面板] 无匹配行（未伪造任何行业行）。")
        _render_links(report, lines)
        return "\n".join(lines)

    if report["filter"].get("metric"):
        metric_name = str(report["filter"]["metric"])
        selected_metric_cov = next(
            (m for m in coverage["metrics"] if m["metric"] == metric_name), {}
        )
        lines.append("")
        lines.append(
            f"[指标明细 — {metric_name}]（单位: {selected_metric_cov.get('unit') or '-'}; "
            "按值降序、NULL 置后）"
        )
        lines.append("代码 | 行业 | 股票数 | 财务有效 | 价格有效 | 值(显示) | 原始value | n_effective | n_total | status | null_reason")
        for row in rows:
            metric = row["metrics"].get(metric_name)
            if _metric_ok(metric):
                raw = f"{float(metric['value']):.6g}"
                value_text = _render_value(metric)
                status = str(metric.get("status"))
                reason = "-"
            else:
                raw = "-"
                value_text = "NULL"
                status = str(metric.get("status")) if isinstance(metric, dict) else "metric_absent"
                reason = _null_reason(metric)
            lines.append(
                f"{row['industry_code']} | {row['industry_name']} | {row['n_stocks']} | "
                f"{row['n_financial_valid']} | {row['n_price_valid']} | {value_text} | {raw} | "
                f"{metric.get('n_effective') if isinstance(metric, dict) else '-'}/"
                f"{metric.get('n_total') if isinstance(metric, dict) else '-'} | {status} | {reason}"
            )
        lines.append("说明: value 原始小数用于复算；ratio 显示为百分比（value×100）；NULL 行的原始 value 不存在。")
    else:
        coverage_by_code = {item["industry_code"]: item for item in coverage["industries"]}
        lines.append("")
        lines.append(f"[行业面板 — 行业 / 股票数 / 有效覆盖] 共 {len(rows)} 行")
        lines.append("代码 | 行业 | 股票数 | 财务有效 | 价格有效 | ok指标")
        for row in rows:
            cov_item = coverage_by_code.get(row["industry_code"], {})
            lines.append(
                f"{row['industry_code']} | {row['industry_name']} | {row['n_stocks']} | "
                f"{row['n_financial_valid']} | {row['n_price_valid']} | "
                f"{cov_item.get('ok_metrics', '-')}/{totals['n_metrics']}"
            )
        metric_names = [item["metric"] for item in coverage["metrics"]]
        summary_names = [name for name in DEFAULT_SUMMARY_METRICS if name in metric_names]
        if not summary_names:
            summary_names = metric_names[:5]
        if summary_names:
            lines.append("")
            lines.append("[行业面板 — 核心指标 value(n_effective/n_total) 或 NULL(null_reason)]")
            lines.append(
                "代码 | " + " | ".join(METRIC_LABELS.get(name, name) for name in summary_names)
            )
            for row in rows:
                cells = [_render_cell(row["metrics"].get(name)) for name in summary_names]
                lines.append(f"{row['industry_code']} | " + " | ".join(cells))
            lines.append(
                "说明: ratio 显示为百分比（原始小数见 --json / --metric）；"
                "--metric <name> 查看任一指标逐行业 value/n_effective/n_total/null_reason；"
                "--min-value 做阈值筛选。"
            )

    if panel.get("panel_notes"):
        lines.append("")
        lines.append("[Panel notes / 口径提示]")
        for key, value in panel["panel_notes"].items():
            lines.append(f"  {key}: {value}")
    _render_links(report, lines)
    return "\n".join(lines)


def _render_links(report: Mapping[str, Any], lines: list[str]) -> None:
    links = report["links"]
    lines.append("")
    lines.append("[相关回测入口 / 证据边界（不等于本行业面板可用）]")
    lines.append("  backtest CLI: " + links["backtest_cli"])
    lines.append("  primary 证据: " + links["primary_evidence"])
    lines.append("  extended 证据: " + links["extended_evidence"])
    lines.append("  2027 前瞻预注册（仅协议、无结果）: " + links["forward_preregistration"])
    lines.append("  边界: " + links["scope_note"])


def _emit_error(error: ResearchInputError, as_json: bool) -> None:
    if as_json:
        payload = {
            "ok": False,
            "tool": "industry_research",
            "schema_version": SCHEMA_VERSION,
            "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "read_only": True,
            "db_written": False,
            "error": error.as_dict(),
            "trust_claim": list(EXPLICIT_CLAIMS),
            "trust_notice": TRUST_NOTICE,
            "rows": [],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"错误[{error.code}]: {error.message}", file=sys.stderr)
        if error.hint:
            print(f"提示: {error.hint}", file=sys.stderr)
        print(f"信任声明: {TRUST_NOTICE}", file=sys.stderr)


def _resolve_source(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any]]:
    if args.run and args.artifact is not None:
        raise ResearchInputError(
            "conflicting_source_args",
            "--run 与 --artifact 不能同时使用：--run 调现有 runner 生成面板，--artifact 读取已有 run JSON。",
            hint="二选一；优先读取已有真实 artifact（更快、可复现）。",
        )
    if not args.run and (args.definition is not None or args.staging_dir is not None):
        raise ResearchInputError(
            "run_only_args",
            "--definition / --staging-dir 只能与 --run 一起使用。",
            hint="加 --run，或删除这两个参数改用 --artifact 读取已有 run JSON。",
        )
    if args.run:
        mode = args.mode
        if args.definition is not None:
            definition = args.definition
            def_mode = _definition_mode(definition)
            if mode is not None and def_mode != mode:
                raise ResearchInputError(
                    "mode_mismatch",
                    f"definition 的 panel.mode 是 {def_mode}，但 --mode {mode} 被请求；"
                    "拒绝把 L/P 重新贴标签。",
                    hint="使用与 definition 一致的 --mode，或换正确 definition。",
                    details={"definition_mode": def_mode, "requested_mode": mode},
                )
            mode = def_mode
        if mode is None:
            mode = "L"  # 默认给描述性 L 面板；--mode P 才展示 P 阻断态
        if args.definition is None:
            definition = L_DEFINITION if mode == "L" else P_DEFINITION
        staging_dir = args.staging_dir if args.staging_dir is not None else DEFAULT_STAGING
        return run_panel_definition(definition, staging_dir)

    mode = args.mode
    if args.artifact is not None:
        target = args.artifact
    else:
        target = DEFAULT_L_ARTIFACT if mode in (None, "L") else DEFAULT_P_ARTIFACT
        if not target.is_file():
            raise ResearchInputError(
                "default_artifact_missing",
                f"默认真实 artifact 不存在: {target}",
                hint="显式传 --artifact PATH（真实 L/P run JSON），或用 --run --mode L|P 调现有 runner。",
                details={"path": str(target)},
            )
    record, meta = load_artifact(target)
    artifact_mode = record["payload"]["mode"]
    if mode is not None and artifact_mode != mode:
        raise ResearchInputError(
            "mode_mismatch",
            f"artifact 的实际模式是 {artifact_mode}，但 --mode {mode} 被请求；"
            "拒绝把 artifact 重新贴标签（L/P 信任分层不同）。",
            hint="使用与 artifact 一致的 --mode，或改用该模式对应的正确 artifact。",
            details={"artifact_mode": artifact_mode, "requested_mode": mode, "path": str(target)},
        )
    return record, meta


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts/industry_research.py",
        description=(
            "行业研究入口（只读）：读取真实 L/P 行业面板 artifact 或 --run 调现有 industry_panel runner，"
            "输出信任分层、指标 value/n_effective/null_reason、覆盖/缺口、ledger 非PIT声明与行业筛选。"
            "不写 DB、不认证任何面板、不伪造行业行。"
        ),
        epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--artifact",
        type=Path,
        default=None,
        metavar="PATH",
        help="已有 industry_panel L/P run JSON（真实 artifact 或结构性合成 artifact）。默认读取真实 L artifact。",
    )
    parser.add_argument(
        "--mode",
        type=lambda value: value.upper(),
        choices=("L", "P"),
        default=None,
        help="L=探索性/latest-restated/非PIT描述；P=PIT认证标签路径（当前0行/FAIL）。与 --artifact 实际 mode 不符即报错。",
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="可选：调用现有 industry_panel runner 在真实 staging 上重算（只读，不写输出 JSON）；需 --mode 或 --definition。",
    )
    parser.add_argument(
        "--definition",
        type=Path,
        default=None,
        metavar="PATH",
        help="仅配合 --run：industry_panel 定义 JSON；省略时按 --mode 选默认 L/P 真实定义。",
    )
    parser.add_argument(
        "--staging-dir",
        type=Path,
        default=None,
        metavar="DIR",
        help="仅配合 --run：真实 backtest-staging 目录；省略时用 sina6-terminals 真实 staging。",
    )
    parser.add_argument(
        "--industry",
        default=None,
        metavar="CODE|NAME",
        help="按行业代码精确（如 C）或行业名称子串（如 制造 / 制造业）筛选；未知/无匹配即报错。",
    )
    parser.add_argument(
        "--metric",
        default=None,
        metavar="NAME",
        help="查看/筛选指标（如 roic_nopat_median）；未知指标报错并列出可用指标。",
    )
    parser.add_argument(
        "--min-value",
        type=float,
        default=None,
        metavar="X",
        help="与 --metric 联用：仅保留 status=ok 且 value >= X 的行业；ratio 用小数（0.05=5%%）。",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=None,
        metavar="N",
        help="截断排序后的前 N 个行业（需 >=1）；带 --metric 时按值降序，否则按行业代码。",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="输出结构化 JSON（含 trust/source/panel/ledger/coverage/filter/rows/links/messages）。",
    )
    return parser


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        with suppress(AttributeError, OSError, ValueError):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        record, meta = _resolve_source(args)
        report = analyze_record(
            record,
            meta,
            industry=args.industry,
            metric=args.metric,
            min_value=args.min_value,
            top=args.top,
        )
    except ResearchInputError as error:
        _emit_error(error, args.as_json)
        return 2
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_human(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
