"""行业研究最小入口回归：真实 L/P artifact、合成 L/P payload、筛选/阈值/排序、失败安全与信任分层。

对应 2026-12-18 P0-3（ws-industry-entry）：`scripts/industry_research.py` 只读读取行业面板；
不写 DB、不认证面板、不伪造行业行。测试不读正式库；真实 artifact 不存在时真实段自动 skip。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts import industry_research as ir

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/industry_research.py"


def _metric(
    name: str,
    value: float | None,
    *,
    unit: str = "ratio",
    n_eff: int = 0,
    n_total: int = 0,
    null_reason: str | None = None,
) -> dict[str, Any]:
    if value is None:
        return {
            "metric": name,
            "value": None,
            "unit": unit,
            "n_effective": n_eff,
            "n_total": n_total,
            "null_reason": null_reason or "uncomputable",
            "status": "uncomputable",
            "formula_version": "test_panel_v1",
        }
    return {
        "metric": name,
        "value": float(value),
        "unit": unit,
        "n_effective": n_eff,
        "n_total": n_total,
        "null_reason": None,
        "status": "ok",
        "formula_version": "test_panel_v1",
    }


def _row(
    code: str,
    name: str,
    n_stocks: int,
    n_fin_valid: int,
    n_price_valid: int,
    metrics: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    return {
        "as_of_date": "2025-05-06",
        "mode": "L",
        "backtest_eligible": False,
        "cutoff": None,
        "taxonomy": "capco_association",
        "taxonomy_version": "capco_association_v1",
        "level": "L1",
        "industry_code": code,
        "industry_name": name,
        "n_stocks": n_stocks,
        "n_financial_valid": n_fin_valid,
        "n_price_valid": n_price_valid,
        "metrics": metrics,
        "annual_metric_value_source_counts": {},
        "details": {},
        "warnings": [],
        "formula_version": "test_panel_v1",
    }


def _cx_metrics() -> dict[str, dict[str, Any]]:
    return {
        "roic_nopat_median": _metric("roic_nopat_median", 0.06, n_eff=3, n_total=6),
        "roic_nopat_median_5y": _metric("roic_nopat_median_5y", 0.07, n_eff=6, n_total=30),
        "roic_hurdle_share": _metric("roic_hurdle_share", 0.50, n_eff=3, n_total=6),
        "cr3": _metric("cr3", 0.50, n_eff=6, n_total=6),
        "pe_median": _metric("pe_median", 20.0, unit="x", n_eff=4, n_total=6),
        "pb_median": _metric("pb_median", 2.0, unit="x", n_eff=6, n_total=6),
        "capex_to_ocf": _metric(
            "capex_to_ocf", None, n_eff=0, n_total=6, null_reason="missing_ocf_or_capex"
        ),
    }


def _kx_metrics() -> dict[str, dict[str, Any]]:
    return {
        "roic_nopat_median": _metric("roic_nopat_median", 0.02, n_eff=2, n_total=3),
        "roic_nopat_median_5y": _metric(
            "roic_nopat_median_5y", None, n_eff=0, n_total=15, null_reason="missing_periods:2020,2021"
        ),
        "roic_hurdle_share": _metric("roic_hurdle_share", 0.0, n_eff=2, n_total=3),
        "cr3": _metric(
            "cr3", None, n_eff=0, n_total=3, null_reason="fewer_than_3_revenue_observations"
        ),
        "pe_median": _metric(
            "pe_median", None, unit="x", n_eff=0, n_total=3, null_reason="no_positive_earnings_or_price"
        ),
        "pb_median": _metric("pb_median", 1.0, unit="x", n_eff=3, n_total=3),
        "capex_to_ocf": _metric("capex_to_ocf", 0.30, n_eff=3, n_total=3),
    }


def _jx_metrics() -> dict[str, dict[str, Any]]:
    return {
        "roic_nopat_median": _metric(
            "roic_nopat_median", None, n_eff=0, n_total=1, null_reason="no_effective_roic_nopat"
        ),
        "roic_nopat_median_5y": _metric(
            "roic_nopat_median_5y", None, n_eff=0, n_total=5, null_reason="missing_periods:2020,2021"
        ),
        "roic_hurdle_share": _metric(
            "roic_hurdle_share", None, n_eff=0, n_total=1, null_reason="no_effective_roic"
        ),
        "cr3": _metric(
            "cr3", None, n_eff=0, n_total=1, null_reason="fewer_than_3_revenue_observations"
        ),
        "pe_median": _metric("pe_median", 10.0, unit="x", n_eff=1, n_total=1),
        "pb_median": _metric("pb_median", 0.8, unit="x", n_eff=1, n_total=1),
        "capex_to_ocf": _metric(
            "capex_to_ocf", None, n_eff=0, n_total=1, null_reason="missing_ocf_or_capex"
        ),
    }


def _synthetic_l() -> dict[str, Any]:
    rows = [
        _row("C", "制造业", 6, 6, 6, _cx_metrics()),
        _row("K", "房地产业", 3, 3, 3, _kx_metrics()),
        _row("J", "金融业", 1, 1, 1, _jx_metrics()),
    ]
    payload: dict[str, Any] = {
        "as_of_date": "2025-05-06",
        "mode": "L",
        "backtest_eligible": False,
        "cutoff": None,
        "taxonomy": "capco_association",
        "level": "L1",
        "target_year": 2024,
        "lookback_years": 5,
        "hurdle": 0.08,
        "hurdle_basis": "after_tax",
        "price_date": "2025-05-06",
        "n_universe_listed_asof": 10,
        "n_industry_unknown": 0,
        "industry_unknown_codes": [],
        "rows": rows,
        "warnings": [
            "latest_restated_view",
            "backtest_eligible=false",
            "latest_restated_uses_not_mapped_derived_inputs:capex,interest_bearing_debt;NON_PIT;NOT_backtest_eligible",
        ],
        "formula_version": "test_panel_v1",
        "panel_notes": {
            "units": "ratios are decimals (0.10 == 10%); percentile is 0..100; HHI is 0..10000 points",
            "latest_only_derived_inputs": "L mode only; non-PIT ledger; never backtest eligible",
        },
        "non_pit_latest_only_derived_inputs": {
            "present": True,
            "n_stocks": 9,
            "source": "staging:financial_latest_only_not_mapped",
            "policy": "L latest-restated descriptive only; review_status=not_mapped derived inputs; NOT PIT; NOT backtest eligible",
            "fields_stock_year_counts": {"capex": 2, "interest_bearing_debt": 3},
            "ledger": {
                "present": True,
                "n_rows": 9,
                "fields": {"capex": 4, "interest_bearing_debt": 5},
                "review_status": {"not_mapped": 9},
                "source": "staging:financial_latest_only_not_mapped",
                "allowed_fields": ["interest_bearing_debt", "capex"],
                "policy": "L latest-restated descriptive only; review_status=not_mapped; NOT PIT; NOT backtest eligible",
                "sha256": hashlib.sha256(b"synthetic-ledger").hexdigest(),
            },
        },
    }
    return {
        "run_id": "bt-test-L",
        "engine_version": "test_engine_v1",
        "mode": "industry_panel",
        "generated_at": "2026-12-18T00:00:00+08:00",
        "verdict": "PARTIAL",
        "reason_codes": ["latest_restated_descriptive_only", "backtest_eligible=false"],
        "definition": {"name": "test_L", "mode": "industry_panel", "panel": {"mode": "L"}},
        "config_hash": "cfg-L",
        "snapshot_hash": "snap-L",
        "result_hash": "res-L",
        "payload": payload,
        "audit": {
            "lookahead_guard": True,
            "pit_only": False,
            "latest_restated_used": True,
            "backtest_eligible": False,
        },
    }


def _synthetic_p(*, with_rows: bool = False) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    if with_rows:
        row = _row("C", "制造业", 6, 6, 6, _cx_metrics())
        row["mode"] = "P"
        rows = [row]
    payload: dict[str, Any] = {
        "as_of_date": "2025-05-06",
        "mode": "P",
        "backtest_eligible": True,
        "cutoff": "2025-05-06T15:00:00",
        "taxonomy": "capco_association",
        "level": "L1",
        "target_year": 2024,
        "lookback_years": 5,
        "hurdle": 0.08,
        "hurdle_basis": "after_tax",
        "price_date": "2025-05-06",
        "n_universe_listed_asof": 10,
        "n_industry_unknown": 0 if with_rows else 10,
        "industry_unknown_codes": [] if with_rows else [f"0000{i:02d}" for i in range(1, 11)],
        "rows": rows,
        "warnings": [] if with_rows else ["industry_unknown:10"],
        "formula_version": "test_panel_v1",
        "panel_notes": {"units": "ratios are decimals (0.10 == 10%)"},
    }
    return {
        "run_id": "bt-test-P",
        "engine_version": "test_engine_v1",
        "mode": "industry_panel",
        "generated_at": "2026-12-18T00:00:00+08:00",
        "verdict": "CERTIFIED" if with_rows else "FAIL",
        "reason_codes": [] if with_rows else ["no_industry_panel_rows"],
        "definition": {"name": "test_P", "mode": "industry_panel", "panel": {"mode": "P"}},
        "config_hash": "cfg-P",
        "snapshot_hash": "snap-P",
        "result_hash": "res-P",
        "payload": payload,
        "audit": {
            "lookahead_guard": True,
            "pit_only": True,
            "latest_restated_used": False,
            "backtest_eligible": True,
        },
    }


def _write(tmp_path: Path, record: Any, name: str = "artifact.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return path


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=180,
        check=False,
    )


# ---------------------------------------------------------------------------
# 真实 artifact（存在时；不存在 skip，合成用例仍独立覆盖）
# ---------------------------------------------------------------------------


def test_real_L_artifact_trust_coverage_and_ledger() -> None:
    if not ir.DEFAULT_L_ARTIFACT.is_file():
        pytest.skip("真实 L artifact 不在当前工作树 .planning（合成用例已覆盖）")
    record, meta = ir.load_artifact(ir.DEFAULT_L_ARTIFACT)
    report = ir.analyze_record(record, meta)

    assert report["ok"] is True and report["mode"] == "L"
    assert report["read_only"] is True and report["db_written"] is False
    trust = report["trust"]
    assert trust["tier"] == "T2_EXPLORATORY_DESCRIPTIVE_NON_PIT"
    assert trust["mode_banner"] == "L = 探索性 / latest-restated / 非PIT / 不可用于回测认证或alpha"
    assert trust["explicit_claims"] == ir.EXPLICIT_CLAIMS
    assert "no trusted PIT industry panel / no usable industry-ROIC backtest" in trust["explicit_claims"]
    assert trust["latest_restated"] is True and trust["non_pit"] is True and trust["pit"] is False
    assert trust["backtest_eligible"] is False
    assert trust["usable_for_backtest_certification"] is False
    assert trust["usable_for_alpha"] is False
    assert trust["trusted_pit_industry_panel"] is False
    assert trust["usable_industry_roic_backtest"] is False
    assert trust["blocked"] is False

    source = report["source"]
    assert source["verdict"] == "PARTIAL"
    assert source["reason_codes"] == ["latest_restated_descriptive_only", "backtest_eligible=false"]
    assert source["audit"] == {
        "lookahead_guard": True,
        "pit_only": False,
        "latest_restated_used": True,
        "backtest_eligible": False,
    }
    assert source["sha256"] == hashlib.sha256(ir.DEFAULT_L_ARTIFACT.read_bytes()).hexdigest()
    assert report["panel"]["n_universe_listed_asof"] == 5146
    assert report["panel"]["n_industry_unknown"] == 0

    rows = report["rows"]
    assert len(rows) == 19
    assert all(len(row["metrics"]) == 16 for row in rows)
    coverage = report["coverage"]
    totals = coverage["totals"]
    assert totals["n_industries"] == 19 and totals["n_metrics"] == 16
    assert totals["cells"] == 304 and totals["ok_cells"] == 284 and totals["null_cells"] == 20
    assert totals["n_stocks_total"] == 5146 == totals["n_universe_listed_asof"]
    assert totals["stock_membership_ratio"] == 1.0
    assert totals["n_financial_valid_total"] == 5114
    assert totals["n_price_valid_total"] == 5096

    roic = next(m for m in coverage["metrics"] if m["metric"] == "roic_nopat_median")
    assert roic["unit"] == "ratio"
    assert roic["ok_industries"] == 18 and roic["null_industries"] == 1
    assert roic["null_reason_counts"] == {"no_effective_roic_nopat": 1}
    assert roic["n_effective_sum_ok_rows"] == 1956
    assert roic["n_total_sum_all_rows"] == 5146
    assert roic["value_min"] == pytest.approx(0.01846, rel=1e-3)
    assert roic["value_max"] == pytest.approx(0.1534, rel=1e-3)

    ledger = report["ledger"]
    assert ledger["present"] is True
    assert ledger["ledger"]["n_rows"] == 97828
    assert ledger["ledger"]["fields"] == {"capex": 57611, "interest_bearing_debt": 40217}
    assert ledger["ledger"]["review_status"] == {"not_mapped": 97828}
    assert ledger["fields_stock_year_counts"] == {"capex": 28457, "interest_bearing_debt": 19192}
    assert ledger["n_stocks"] == 5139
    assert ledger["ledger"]["sha256"] == "8fb36218e083d779778015d0efbd7cb7ea19222abc43b027d8088d7f81a44934"
    assert "非PIT" in ledger["notice"] and "不可用于回测认证或alpha" in ledger["notice"]
    assert "97,828" in ledger["notice"] and "not_mapped" in ledger["notice"]

    human = ir.render_human(report)
    for text in (
        "L = 探索性 / latest-restated / 非PIT / 不可用于回测认证或alpha",
        "NO TRUSTED PIT INDUSTRY PANEL",
        "NO USABLE INDUSTRY-ROIC BACKTEST",
        "[覆盖 / 缺口]",
        "ledger notice",
        "非PIT latest-only 派生输入",
        "roic_nopat_median [ratio]: ok 18/19",
        "C | 制造业 | 3462",
    ):
        assert text in human
    # 结构化可序列化
    assert json.loads(json.dumps(report, ensure_ascii=False))["ok"] is True


def test_real_P_artifact_blocked_zero_rows() -> None:
    if not ir.DEFAULT_P_ARTIFACT.is_file():
        pytest.skip("真实 P artifact 不在当前工作树 .planning")
    record, meta = ir.load_artifact(ir.DEFAULT_P_ARTIFACT)
    report = ir.analyze_record(record, meta)

    assert report["ok"] is True and report["mode"] == "P"
    trust = report["trust"]
    assert trust["blocked"] is True
    assert trust["tier"] == "T3_OPEN_DATA_GAP_P_BLOCKED"
    assert "0行/FAIL" in trust["mode_banner"] and "行业标签未certified" in trust["mode_banner"]
    assert trust["verdict"] == "FAIL"
    assert trust["reason_codes"] == ["no_industry_panel_rows"]
    assert trust["explicit_claims"] == ir.EXPLICIT_CLAIMS
    assert trust["trusted_pit_industry_panel"] is False
    assert trust["usable_industry_roic_backtest"] is False
    assert trust["backtest_eligible"] is False
    assert trust["pit"] is False and trust["intended_pit"] is True
    assert trust["artifact_audit_backtest_eligible"] is True

    block = trust["p_block"]
    assert block["n_universe_listed_asof"] == 5146
    assert block["n_industry_unknown"] == 5146
    assert "no_industry_panel_rows" in block["explanation"]
    assert "5,146/5,146" in block["explanation"]
    assert "未伪造" in block["explanation"]

    assert report["rows"] == []
    assert report["panel"]["n_industry_unknown"] == 5146
    assert report["panel"]["n_universe_listed_asof"] == 5146
    assert report["coverage"]["totals"]["n_industries"] == 0
    assert report["coverage"]["totals"]["cells"] == 0
    assert report["coverage"]["metrics"] == []
    assert report["ledger"]["present"] is False
    assert "不含 latest-only 派生输入 ledger" in report["ledger"]["notice"]
    assert report["filter"]["empty_reason"] == "p_blocked_zero_certified_rows"

    human = ir.render_human(report)
    for text in (
        "P 阻断态 — 0行 / FAIL；行业标签未certified",
        "reason_codes=[\"no_industry_panel_rows\"]",
        "n_industry_unknown=5,146",
        "audit.backtest_eligible=true 仅是P路径合约标记",
        "0行/FAIL 下无可用行业ROIC回测",
        "NO TRUSTED PIT INDUSTRY PANEL",
        "NO USABLE INDUSTRY-ROIC BACKTEST",
        "未伪造任何行业行",
    ):
        assert text in human


def test_real_cli_end_to_end_json_and_human() -> None:
    if not ir.DEFAULT_L_ARTIFACT.is_file() or not ir.DEFAULT_P_ARTIFACT.is_file():
        pytest.skip("真实 L/P artifact 不在当前工作树 .planning")
    # L 全量 JSON
    proc = _run_cli("--mode", "L", "--json")
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    data = json.loads(proc.stdout)
    assert data["ok"] is True and data["mode"] == "L"
    assert data["trust"]["mode_banner"] == "L = 探索性 / latest-restated / 非PIT / 不可用于回测认证或alpha"
    assert data["trust"]["explicit_claims"] == ir.EXPLICIT_CLAIMS
    assert data["trust"]["backtest_eligible"] is False
    assert len(data["rows"]) == 19
    assert data["source"]["verdict"] == "PARTIAL"

    # L 筛选：制造业 + ROIC 中位 >= 5%
    proc = _run_cli(
        "--mode", "L", "--industry", "制造", "--metric", "roic_nopat_median",
        "--min-value", "0.05", "--top", "5", "--json",
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["filter"]["returned"] == 1
    assert data["rows"][0]["industry_code"] == "C"
    assert data["rows"][0]["metrics"]["roic_nopat_median"]["value"] >= 0.05
    assert data["trust"]["backtest_eligible"] is False
    assert data["trust"]["usable_for_alpha"] is False

    # L 人类可读输出（首屏必须含信任分层）
    proc = _run_cli("--mode", "L", "--industry", "C", "--metric", "roic_nopat_median")
    assert proc.returncode == 0, proc.stderr
    assert "L = 探索性 / latest-restated / 非PIT / 不可用于回测认证或alpha" in proc.stdout
    assert "NO TRUSTED PIT INDUSTRY PANEL" in proc.stdout
    assert "NO USABLE INDUSTRY-ROIC BACKTEST" in proc.stdout
    assert "指标明细 — roic_nopat_median" in proc.stdout
    assert "C | 制造业 | 3462" in proc.stdout

    # P：0 行/FAIL 阻断态正常退出 0，不伪造行
    proc = _run_cli("--mode", "P", "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True and data["trust"]["blocked"] is True
    assert data["rows"] == []
    assert data["trust"]["verdict"] == "FAIL"
    assert data["trust"]["reason_codes"] == ["no_industry_panel_rows"]
    assert data["trust"]["explicit_claims"] == ir.EXPLICIT_CLAIMS
    assert "0行/FAIL" in data["trust"]["mode_banner"]

    proc = _run_cli("--mode", "P", "--industry", "C")
    assert proc.returncode == 0, proc.stderr
    assert "P 阻断态 — 0行 / FAIL；行业标签未certified" in proc.stdout
    assert "未伪造任何行业行" in proc.stdout


# ---------------------------------------------------------------------------
# 合成 L：面板/覆盖/ledger + 筛选/阈值/排序/top + 错误
# ---------------------------------------------------------------------------


def test_synthetic_L_panel_coverage_ledger_and_human(tmp_path: Path) -> None:
    record = _synthetic_l()
    path = _write(tmp_path, record)
    loaded, meta = ir.load_artifact(path)
    assert loaded == record
    assert meta["kind"] == "artifact"
    assert meta["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    report = ir.analyze_record(loaded, meta)

    assert [row["industry_code"] for row in report["rows"]] == ["C", "J", "K"]
    assert report["trust"]["mode_banner"] == (
        "L = 探索性 / latest-restated / 非PIT / 不可用于回测认证或alpha"
    )
    assert report["trust"]["blocked"] is False
    assert report["trust"]["tier"] == "T2_EXPLORATORY_DESCRIPTIVE_NON_PIT"
    assert report["trust"]["explicit_claims"] == ir.EXPLICIT_CLAIMS
    for key in (
        "latest_restated", "non_pit", "pit", "backtest_eligible",
        "usable_for_backtest_certification", "usable_for_alpha",
        "trusted_pit_industry_panel", "usable_industry_roic_backtest",
    ):
        assert report["trust"][key] in (True, False)
    assert report["trust"]["pit"] is False
    assert report["trust"]["backtest_eligible"] is False
    assert report["trust"]["usable_for_alpha"] is False
    assert "not_mapped" in report["trust"]["notes"][1]

    coverage = report["coverage"]
    totals = coverage["totals"]
    assert totals["n_industries"] == 3 and totals["n_metrics"] == 7
    assert totals["cells"] == 21 and totals["ok_cells"] == 12 and totals["null_cells"] == 9
    assert totals["n_stocks_total"] == 10
    assert totals["n_universe_listed_asof"] == 10
    assert totals["stock_membership_ratio"] == 1.0
    assert totals["n_financial_valid_total"] == 10
    assert totals["n_price_valid_total"] == 10
    assert totals["null_reason_counts"] == {
        "fewer_than_3_revenue_observations": 2,
        "missing_ocf_or_capex": 2,
        "missing_periods:2020,2021": 2,
        "no_effective_roic": 1,
        "no_effective_roic_nopat": 1,
        "no_positive_earnings_or_price": 1,
    }
    metrics = {item["metric"]: item for item in coverage["metrics"]}
    assert metrics["roic_nopat_median"]["ok_industries"] == 2
    assert metrics["roic_nopat_median"]["null_reason_counts"] == {"no_effective_roic_nopat": 1}
    assert metrics["roic_nopat_median"]["n_effective_sum_ok_rows"] == 5
    assert metrics["roic_nopat_median"]["n_total_sum_all_rows"] == 10
    assert metrics["roic_nopat_median"]["value_min"] == pytest.approx(0.02)
    assert metrics["roic_nopat_median"]["value_max"] == pytest.approx(0.06)
    assert metrics["capex_to_ocf"]["ok_industries"] == 1
    assert metrics["capex_to_ocf"]["null_reason_counts"] == {"missing_ocf_or_capex": 2}
    industries = {item["industry_code"]: item for item in coverage["industries"]}
    assert industries["C"]["ok_metrics"] == 6
    assert industries["J"]["ok_metrics"] == 2
    assert industries["K"]["ok_metrics"] == 4
    assert industries["J"]["null_reason_counts"]["no_effective_roic_nopat"] == 1

    ledger = report["ledger"]
    assert ledger["present"] is True
    assert ledger["ledger"]["n_rows"] == 9
    assert ledger["ledger"]["fields"] == {"capex": 4, "interest_bearing_debt": 5}
    assert ledger["fields_stock_year_counts"] == {"capex": 2, "interest_bearing_debt": 3}
    assert ledger["n_stocks"] == 9
    assert "ledger 9 行" in ledger["notice"]
    assert "非PIT" in ledger["notice"] and "不可用于回测认证或alpha" in ledger["notice"]

    human = ir.render_human(report)
    for text in (
        "L = 探索性 / latest-restated / 非PIT / 不可用于回测认证或alpha",
        "NO TRUSTED PIT INDUSTRY PANEL",
        "NO USABLE INDUSTRY-ROIC BACKTEST",
        "行业行: 3; 指标数: 7; 股票 membership 合计 n_stocks=10/10 (100.00%)",
        "指标单元: ok=12/21 (57.14%); null/uncomputable=9",
        "roic_nopat_median [ratio]: ok 2/3",
        "ledger 9 行",
        "C | 制造业 | 6 | 6 | 6 | 6/7",
        "J | 金融业 | 1 | 1 | 1 | 2/7",
        "NULL(no_effective_roic_nopat)",
        "null: missing_ocf_or_capex=2",
    ):
        assert text in human


def test_synthetic_L_filters_thresholds_sort_and_top(tmp_path: Path) -> None:
    record = _synthetic_l()
    path = _write(tmp_path, record)
    loaded, meta = ir.load_artifact(path)

    # 行业代码精确 / 名称子串 / 大小写不敏感
    by_code = ir.analyze_record(loaded, meta, industry="C")
    assert [r["industry_code"] for r in by_code["rows"]] == ["C"]
    assert by_code["filter"]["industry_matched"] == 1
    assert by_code["filter"]["returned"] == 1
    by_name = ir.analyze_record(loaded, meta, industry="房地产")
    assert [r["industry_code"] for r in by_name["rows"]] == ["K"]
    by_lower = ir.analyze_record(loaded, meta, industry="c")
    assert [r["industry_code"] for r in by_lower["rows"]] == ["C"]
    by_sub = ir.analyze_record(loaded, meta, industry="金融")
    assert [r["industry_code"] for r in by_sub["rows"]] == ["J"]

    # --metric 无阈值：按值降序、NULL 置后（J 的 ROIC 为 null）
    by_metric = ir.analyze_record(loaded, meta, metric="roic_nopat_median")
    assert [r["industry_code"] for r in by_metric["rows"]] == ["C", "K", "J"]
    assert by_metric["rows"][-1]["metrics"]["roic_nopat_median"]["value"] is None
    assert by_metric["filter"]["returned"] == 3
    human = ir.render_human(by_metric)
    assert "指标明细 — roic_nopat_median" in human
    assert "J | 金融业 | 1 | 1 | 1 | NULL | - | 0/1 | uncomputable | no_effective_roic_nopat" in human
    assert "C | 制造业 | 6 | 6 | 6 | 6.00% | 0.06 | 3/6 | ok | -" in human

    # --min-value：仅 ok 且 value >= 阈值；null/非ok 单独排除计数
    got = ir.analyze_record(loaded, meta, metric="roic_nopat_median", min_value=0.03)
    assert [r["industry_code"] for r in got["rows"]] == ["C"]
    assert got["filter"]["excluded_not_ok"] == 1
    assert got["filter"]["excluded_below"] == 1
    assert got["filter"]["matched_before_top"] == 1
    assert got["filter"]["returned"] == 1

    # --top：先排序/筛选再截断，并披露 matched_before_top / truncated_by_top
    got = ir.analyze_record(loaded, meta, metric="roic_nopat_median", min_value=0.0, top=1)
    assert [r["industry_code"] for r in got["rows"]] == ["C"]
    assert got["filter"]["matched_before_top"] == 2
    assert got["filter"]["truncated_by_top"] is True
    assert got["filter"]["excluded_not_ok"] == 1
    assert got["filter"]["excluded_below"] == 0
    assert "按 --top 截断" in ir.render_human(got)

    # 另一指标：capex_to_ocf 仅 K ok；C/J 为 null
    got = ir.analyze_record(loaded, meta, metric="capex_to_ocf", min_value=0.2)
    assert [r["industry_code"] for r in got["rows"]] == ["K"]
    assert got["filter"]["excluded_not_ok"] == 2
    assert got["filter"]["excluded_below"] == 0

    # pe_median：C=20 ok，J=10 低于 15，K=null
    got = ir.analyze_record(loaded, meta, metric="pe_median", min_value=15.0)
    assert [r["industry_code"] for r in got["rows"]] == ["C"]
    assert got["filter"]["excluded_not_ok"] == 1
    assert got["filter"]["excluded_below"] == 1

    # 行业 + 指标 + 阈值叠加：C 的 ROIC=0.06 < 0.10 -> 明确空结果错误，不返回行
    with pytest.raises(ir.ResearchInputError) as excinfo:
        ir.analyze_record(loaded, meta, industry="C", metric="roic_nopat_median", min_value=0.10)
    err = excinfo.value
    assert err.code == "no_matching_industries"
    assert err.details["candidates"] == 1
    assert err.details["excluded_below"] == 1
    assert err.details["excluded_not_ok"] == 0
    assert err.details["ok_value_min"] == pytest.approx(0.06)
    assert err.details["ok_value_max"] == pytest.approx(0.06)
    assert err.details["artifact_ok_industries"] == 2
    assert err.details["artifact_ok_value_min"] == pytest.approx(0.02)
    assert err.details["artifact_ok_value_max"] == pytest.approx(0.06)
    assert "没有行业满足 roic_nopat_median >= 0.1" in err.message

    # 其它输入错误
    with pytest.raises(ir.ResearchInputError) as e:
        ir.analyze_record(loaded, meta, industry="不存在的行业")
    assert e.value.code == "unknown_industry"
    assert {item["industry_code"] for item in e.value.details["available_industries"]} == {"C", "J", "K"}
    with pytest.raises(ir.ResearchInputError) as e:
        ir.analyze_record(loaded, meta, metric="no_such_metric")
    assert e.value.code == "unknown_metric"
    assert "roic_nopat_median" in e.value.details["available_metrics"]
    with pytest.raises(ir.ResearchInputError) as e:
        ir.analyze_record(loaded, meta, min_value=0.1)
    assert e.value.code == "min_value_requires_metric"
    with pytest.raises(ir.ResearchInputError) as e:
        ir.analyze_record(loaded, meta, top=0)
    assert e.value.code == "invalid_top"
    with pytest.raises(ir.ResearchInputError) as e:
        ir.analyze_record(loaded, meta, metric="roic_nopat_median", min_value=float("nan"))
    assert e.value.code == "invalid_min_value"
    with pytest.raises(ir.ResearchInputError) as e:
        ir.analyze_record(loaded, meta, industry="   ")
    assert e.value.code == "empty_industry"


# ---------------------------------------------------------------------------
# 合成 P：阻断态（0 行）与“未来有行也不越权认证”的 fail-safe
# ---------------------------------------------------------------------------


def test_synthetic_P_blocked_and_filter_does_not_fabricate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p_path = _write(tmp_path, _synthetic_p(), "p.json")
    loaded, meta = ir.load_artifact(p_path)
    report = ir.analyze_record(loaded, meta)
    assert report["ok"] is True
    trust = report["trust"]
    assert trust["blocked"] is True
    assert trust["tier"] == "T3_OPEN_DATA_GAP_P_BLOCKED"
    assert trust["mode_banner"] == (
        "P = 0行/FAIL / 行业标签未certified / PIT路径被阻断 — "
        "不可用作可信PIT面板、回测认证或alpha"
    )
    assert trust["explicit_claims"] == ir.EXPLICIT_CLAIMS
    assert trust["trusted_pit_industry_panel"] is False
    assert trust["usable_industry_roic_backtest"] is False
    assert trust["backtest_eligible"] is False
    assert trust["pit"] is False and trust["intended_pit"] is True
    assert trust["p_block"]["reason_codes"] == ["no_industry_panel_rows"]
    assert "10/10" in trust["p_block"]["explanation"]
    assert report["rows"] == []
    assert report["coverage"]["metrics"] == []
    assert report["ledger"]["present"] is False
    assert report["filter"]["empty_reason"] == "p_blocked_zero_certified_rows"

    # P + 行业筛选：不是“未知行业报错”，而是阻断态明确未命中/未伪造；退出 0
    rc = ir.main(["--artifact", str(p_path), "--mode", "P", "--industry", "C", "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    data = json.loads(captured.out)
    assert data["ok"] is True and data["trust"]["blocked"] is True
    assert data["rows"] == []
    assert data["filter"]["empty_reason"] == "p_blocked_zero_certified_rows"
    assert "P 阻断" in data["filter"]["note"]
    assert "未伪造" in data["filter"]["note"]
    assert data["trust"]["explicit_claims"] == ir.EXPLICIT_CLAIMS

    # P + 未知 metric：0 行下不报 unknown_metric，仍展示阻断态，不伪造
    rc = ir.main(["--artifact", str(p_path), "--mode", "P", "--metric", "nope", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["trust"]["blocked"] is True and data["rows"] == []

    # P 人类可读输出
    rc = ir.main(["--artifact", str(p_path), "--mode", "P"])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "P 阻断态 — 0行 / FAIL；行业标签未certified" in captured.out
    assert "NO TRUSTED PIT INDUSTRY PANEL" in captured.out
    assert "NO USABLE INDUSTRY-ROIC BACKTEST" in captured.out
    assert "未伪造任何行业行" in captured.out

    # mode 不一致：拒绝把 P artifact 当 L 呈现
    rc = ir.main(["--artifact", str(p_path), "--mode", "L", "--json"])
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    data = json.loads(captured.out)
    assert data["ok"] is False and data["error"]["code"] == "mode_mismatch"
    assert data["rows"] == []
    assert data["error"]["details"]["artifact_mode"] == "P"
    assert data["error"]["details"]["requested_mode"] == "L"
    assert data["trust_claim"] == ir.EXPLICIT_CLAIMS


def test_p_with_rows_is_not_overclaimed_as_certified(tmp_path: Path) -> None:
    """未来若 P artifact 有行且标 CERTIFIED，读取器也不越权认证/不声称可用回测。"""
    record = _synthetic_p(with_rows=True)
    path = _write(tmp_path, record)
    loaded, meta = ir.load_artifact(path)
    report = ir.analyze_record(loaded, meta)
    trust = report["trust"]
    assert trust["blocked"] is False
    assert trust["tier"] == "P_UNREVIEWED_NOT_CERTIFIED_BY_THIS_READER"
    assert "本入口不授予认证" in trust["mode_banner"]
    assert trust["trusted_pit_industry_panel"] is False
    assert trust["usable_industry_roic_backtest"] is False
    assert trust["backtest_eligible"] is False
    assert trust["usable_for_backtest_certification"] is False
    assert trust["usable_for_alpha"] is False
    assert trust["pit"] is True and trust["intended_pit"] is True
    assert trust["explicit_claims"] == ir.EXPLICIT_CLAIMS
    assert "P 阻断态" not in ir.render_human(report)
    assert "本入口不授予认证" in ir.render_human(report)
    assert len(report["rows"]) == 1
    assert report["coverage"]["totals"]["n_industries"] == 1


# ---------------------------------------------------------------------------
# 失败安全：坏 artifact / 信任合约冲突 / L 空面板 / 错误输出仍带信任声明
# ---------------------------------------------------------------------------


def test_bad_artifact_inputs_fail_safe(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # 不存在
    rc = ir.main(["--artifact", str(tmp_path / "missing.json"), "--json"])
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    data = json.loads(captured.out)
    assert data["ok"] is False and data["error"]["code"] == "artifact_not_found"
    assert data["rows"] == []
    assert data["trust_claim"] == ir.EXPLICIT_CLAIMS
    assert "NO TRUSTED PIT INDUSTRY PANEL" in data["trust_notice"]

    # 坏 JSON
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    rc = ir.main(["--artifact", str(bad_json), "--json"])
    assert rc == 2
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False and data["error"]["code"] == "artifact_invalid_json"
    assert data["rows"] == []

    # 非对象 / 缺 payload / 非法 mode / rows 非列表 / row 缺字段 / 指标值非法
    cases: list[tuple[Any, str]] = [
        ([1, 2, 3], "artifact_not_object"),
        ({"verdict": "PARTIAL"}, "artifact_missing_payload"),
        ({"payload": {"mode": "X", "rows": []}}, "artifact_invalid_mode"),
        ({"payload": {"mode": "L", "rows": "oops"}}, "artifact_invalid_rows"),
        ({"payload": {"mode": "L", "rows": [{"industry_code": "C"}]}}, "artifact_invalid_row"),
        (
            {
                "payload": {
                    "mode": "L",
                    "rows": [
                        {
                            "industry_code": "C",
                            "industry_name": "制造业",
                            "n_stocks": 1,
                            "n_financial_valid": 1,
                            "n_price_valid": 1,
                            "metrics": {"roic_nopat_median": {"value": "oops", "status": "ok"}},
                        }
                    ],
                }
            },
            "artifact_invalid_metric",
        ),
    ]
    for index, (payload_record, expected_code) in enumerate(cases):
        path = _write(tmp_path, payload_record, f"case_{index}.json")
        with pytest.raises(ir.ResearchInputError) as excinfo:
            ir.load_artifact(path)
        assert excinfo.value.code == expected_code
        rc = ir.main(["--artifact", str(path), "--json"])
        assert rc == 2
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is False and data["error"]["code"] == expected_code
        assert data["rows"] == []

    # L 信任合约冲突：L 却 backtest_eligible=true / verdict CERTIFIED / pit_only=true
    l_record = _synthetic_l()
    l_record["payload"]["backtest_eligible"] = True
    path = _write(tmp_path, l_record, "l_bad_eligible.json")
    with pytest.raises(ir.ResearchInputError) as excinfo:
        ir.load_artifact(path)
    assert excinfo.value.code == "trust_contract_violation"
    assert "payload.backtest_eligible=true" in excinfo.value.message
    rc = ir.main(["--artifact", str(path), "--json"])
    assert rc == 2
    data = json.loads(capsys.readouterr().out)
    assert data["error"]["code"] == "trust_contract_violation"
    assert data["rows"] == []
    assert data["trust_claim"] == ir.EXPLICIT_CLAIMS

    l_record = _synthetic_l()
    l_record["verdict"] = "CERTIFIED"
    path = _write(tmp_path, l_record, "l_bad_verdict.json")
    with pytest.raises(ir.ResearchInputError) as excinfo:
        ir.load_artifact(path)
    assert excinfo.value.code == "trust_contract_violation"
    assert "verdict=CERTIFIED" in excinfo.value.message

    l_record = _synthetic_l()
    l_record["audit"]["latest_restated_used"] = False
    path = _write(tmp_path, l_record, "l_bad_audit.json")
    with pytest.raises(ir.ResearchInputError) as excinfo:
        ir.load_artifact(path)
    assert excinfo.value.code == "trust_contract_violation"

    # P 信任合约冲突：P 却 latest_restated_used=true 或带非PIT ledger
    p_record = _synthetic_p()
    p_record["audit"]["latest_restated_used"] = True
    path = _write(tmp_path, p_record, "p_bad_latest.json")
    with pytest.raises(ir.ResearchInputError) as excinfo:
        ir.load_artifact(path)
    assert excinfo.value.code == "trust_contract_violation"
    assert "audit.latest_restated_used=true" in excinfo.value.message
    rc = ir.main(["--artifact", str(path), "--json"])
    assert rc == 2
    data = json.loads(capsys.readouterr().out)
    assert data["error"]["code"] == "trust_contract_violation"
    assert data["rows"] == []

    p_record = _synthetic_p()
    p_record["payload"]["non_pit_latest_only_derived_inputs"] = {
        "present": True,
        "ledger": {"n_rows": 1},
    }
    path = _write(tmp_path, p_record, "p_bad_ledger.json")
    with pytest.raises(ir.ResearchInputError) as excinfo:
        ir.load_artifact(path)
    assert excinfo.value.code == "trust_contract_violation"

    # L 空面板：明确 empty_panel 错误，不伪造行
    l_empty = _synthetic_l()
    l_empty["payload"]["rows"] = []
    l_empty["payload"]["n_universe_listed_asof"] = 10
    l_empty["payload"]["n_industry_unknown"] = 10
    path = _write(tmp_path, l_empty, "l_empty.json")
    with pytest.raises(ir.ResearchInputError) as excinfo:
        ir.analyze_record(*ir.load_artifact(path))
    assert excinfo.value.code == "empty_panel"
    rc = ir.main(["--artifact", str(path), "--json"])
    assert rc == 2
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False and data["error"]["code"] == "empty_panel"
    assert data["rows"] == []

    # 人类可读错误态：stderr 可读 + 信任声明，stdout 不输出伪造行
    rc = ir.main(["--artifact", str(tmp_path / "missing.json")])
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "错误[artifact_not_found]" in captured.err
    assert "NO TRUSTED PIT INDUSTRY PANEL" in captured.err
    assert "NO USABLE INDUSTRY-ROIC BACKTEST" in captured.err


# ---------------------------------------------------------------------------
# --run 路径（mock runner；真实 --run 另行手工验收）
# ---------------------------------------------------------------------------


def test_run_mode_uses_existing_runner_and_mode_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple[Path, Path]] = []

    def fake_runner(definition: Path, staging_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
        calls.append((Path(definition), Path(staging_dir)))
        record = _synthetic_l()
        def_name = Path(definition).name.lower()
        if def_name.startswith("p_") or "_p." in def_name:
            record = _synthetic_p()
        meta = {
            "kind": "run",
            "path": str(definition),
            "sha256": None,
            "definition_path": str(definition),
            "staging_dir": str(staging_dir),
            "run_id": record["run_id"],
            "engine_version": record["engine_version"],
            "generated_at": record["generated_at"],
            "verdict": record["verdict"],
            "reason_codes": record["reason_codes"],
            "config_hash": record["config_hash"],
            "snapshot_hash": record["snapshot_hash"],
            "result_hash": record["result_hash"],
            "definition_name": record["definition"]["name"],
            "audit": record["audit"],
            "read_only": True,
            "db_written": False,
        }
        return record, meta

    monkeypatch.setattr(ir, "run_panel_definition", fake_runner)

    # --run --mode L：选默认 L 定义与默认真实 staging
    rc = ir.main(["--run", "--mode", "L", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True and data["source"]["kind"] == "run"
    assert data["trust"]["mode_banner"] == (
        "L = 探索性 / latest-restated / 非PIT / 不可用于回测认证或alpha"
    )
    assert data["trust"]["explicit_claims"] == ir.EXPLICIT_CLAIMS
    assert len(data["rows"]) == 3
    assert calls[-1] == (ir.L_DEFINITION, ir.DEFAULT_STAGING)

    # --run --mode P：选默认 P 定义；阻断态正常退出 0
    rc = ir.main(["--run", "--mode", "P", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["source"]["kind"] == "run"
    assert data["trust"]["blocked"] is True and data["rows"] == []
    assert calls[-1] == (ir.P_DEFINITION, ir.DEFAULT_STAGING)

    # --run --definition（无 --mode）：从定义 panel.mode 推导 P；不得默认成 L
    p_def = tmp_path / "def_P.json"
    p_def.write_text(
        json.dumps({"mode": "industry_panel", "panel": {"mode": "P", "as_of": "2025-05-06"}}),
        encoding="utf-8",
    )
    rc = ir.main(["--run", "--definition", str(p_def), "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["source"]["kind"] == "run" and data["trust"]["blocked"] is True
    assert data["mode"] == "P"
    assert calls[-1][0] == p_def

    # 定义 P 但 --mode L：拒绝重新贴标签，且不调用 runner
    before = len(calls)
    rc = ir.main(["--run", "--definition", str(p_def), "--mode", "L", "--json"])
    assert rc == 2
    data = json.loads(capsys.readouterr().out)
    assert data["error"]["code"] == "mode_mismatch"
    assert data["error"]["details"] == {"definition_mode": "P", "requested_mode": "L"}
    assert len(calls) == before

    # 参数冲突 / 仅 --run 可用参数
    rc = ir.main(["--run", "--artifact", str(tmp_path / "x.json"), "--json"])
    assert rc == 2
    data = json.loads(capsys.readouterr().out)
    assert data["error"]["code"] == "conflicting_source_args"

    rc = ir.main(["--definition", str(p_def), "--json"])
    assert rc == 2
    data = json.loads(capsys.readouterr().out)
    assert data["error"]["code"] == "run_only_args"

    # runner 失败 -> 结构化 run_failed，不伪造行
    def failing_runner(definition: Path, staging_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
        raise ir.ResearchInputError("run_failed", "调用现有 industry_panel runner 失败: boom")

    monkeypatch.setattr(ir, "run_panel_definition", failing_runner)
    rc = ir.main(["--run", "--mode", "L", "--json"])
    assert rc == 2
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False and data["error"]["code"] == "run_failed"
    assert data["rows"] == []
    assert data["trust_claim"] == ir.EXPLICIT_CLAIMS
