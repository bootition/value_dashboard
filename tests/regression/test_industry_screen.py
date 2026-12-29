"""D5 行业历史筛选 CLI 回归：schema/信任边界/年份/阈值/排名/行业历史/错误路径/真实 artifact 可选校验。

对应 2026-12-18 D5（task-5，ws-industry）：``scripts/industry_screen.py`` 只读 ``industry_history_v1``
多年度 artifact（研究用近似；非官方认证 PIT），支持 ``--year``/``--as-of``/``--metric --min/--max``/
``--industry``/``--top``/``--json``。测试不读写正式库；合成 fixture 覆盖全部路径；真实 artifact 存在时
做可选校验，不存在时 skip。
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import industry_screen as isc

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/industry_screen.py"
REAL_ARTIFACT = ROOT / ".planning/2026-12-18-backtest-delivery/industry/industry_history.json"
REAL_ASOF_ARTIFACT = ROOT / ".planning/2026-12-29-full-completion/industry/industry_history_asof.json"
# 旧 16 指标 fixture（历史 L artifact 模拟）；新 25 指标 fixture/真实 build 另见 test_industry_extra_metrics。
OLD_METRIC_NAMES = isc.LEGACY_METRIC_NAMES
UNITS = {m: isc.METRIC_CATALOG[m]["unit"] for m in OLD_METRIC_NAMES}
BANNER_KEYWORDS = ("研究用近似", "非官方认证", "不构成 alpha", "投资建议")

NAMES = {
    "C": "制造业",
    "I": "信息传输、软件和信息技术服务业",
    "K": "房地产业",
    "O": "居民服务、修理和其他服务业",
}


def _values(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {m: None for m in OLD_METRIC_NAMES}
    base.update(overrides)
    return base


def _n_total(metric: str, n: int) -> int:
    if metric in ("roic_nopat_median_5y", "roic_operating_median_5y"):
        return n * 5
    if metric == "profit_loss_year_count":
        return 5
    if metric == "profit_growth_volatility":
        return 4
    if metric == "leader_top3_stability":
        return 3
    return n


def _row(
    year: int, code: str, n: int, values: dict[str, Any], reasons: dict[str, str] | None = None
) -> dict[str, Any]:
    reasons = reasons or {}
    metrics: dict[str, Any] = {}
    for metric in OLD_METRIC_NAMES:
        nt = _n_total(metric, n)
        value = values[metric]
        if value is None:
            metrics[metric] = {
                "metric": metric, "value": None, "unit": UNITS[metric],
                "n_effective": 0, "n_total": nt,
                "null_reason": reasons.get(metric, "uncomputable"),
                "status": "uncomputable", "formula_version": "industry_panel_v1",
            }
        else:
            metrics[metric] = {
                "metric": metric, "value": float(value), "unit": UNITS[metric],
                "n_effective": nt, "n_total": nt, "null_reason": None,
                "status": "ok", "formula_version": "industry_panel_v1",
            }
    cov = {"annual_report": round((n - 1) / n, 4), "annual_period_eligible": round((n - 1) / n, 4),
           "price_and_shares": round((n - 1) / n, 4)}
    return {
        "industry_code": code,
        "industry_name": NAMES[code],
        "taxonomy": "csrc_2012" if year == 2023 else "capco_association",
        "taxonomy_version": "csrc_2012_v1" if year == 2023 else "capco_association_v1",
        "level": "L1", "mode": "L", "backtest_eligible": False,
        "n_stocks": n, "n_financial_valid": n - 1, "n_price_valid": n - 1,
        "coverage": cov,
        "metrics": metrics,
        "annual_metric_value_source_counts": {"original_annual": n, "later_comparative": 3, "revision": 1},
        "details": {"target_year": year, "lookback_years": 5, "hurdle": 0.10, "hurdle_basis": "after_tax",
                    "coverage": cov},
        "warnings": [], "formula_version": "industry_panel_v1",
    }


def _rows_2023() -> list[dict[str, Any]]:
    c = _row(2023, "C", 100, _values(
        roic_nopat_median=0.12, roic_nopat_median_5y=0.11, roic_operating_median_5y=0.10,
        roic_hurdle_share=0.55, profit_growth_volatility=0.20, profit_loss_year_count=0.0,
        cr3=0.10, cr5=0.15, hhi=50.0, leader_top3_stability=0.70,
        capex_to_ocf=0.70, fcf_to_net_profit=0.90,
        pe_median=20.0, pb_median=2.0, pe_percentile=60.0, pb_percentile=55.0,
    ))
    i = _row(2023, "I", 40, _values(
        roic_nopat_median=0.06, roic_operating_median_5y=0.07, roic_hurdle_share=0.25,
        profit_growth_volatility=0.90, profit_loss_year_count=1.0,
        cr3=0.30, cr5=0.45, hhi=250.0, leader_top3_stability=0.33,
        capex_to_ocf=0.45, fcf_to_net_profit=1.10,
        pe_median=40.0, pb_median=3.5, pe_percentile=85.0, pb_percentile=80.0,
    ), reasons={"roic_nopat_median_5y": "missing_periods:2019"})
    k = _row(2023, "K", 20, _values(
        profit_loss_year_count=2.0, cr3=0.55, cr5=0.70, hhi=1500.0,
        leader_top3_stability=0.0, pb_median=1.20, pb_percentile=40.0,
    ), reasons={
        "roic_nopat_median": "no_effective_roic_nopat",
        "roic_nopat_median_5y": "missing_periods:2019,2020",
        "roic_operating_median_5y": "missing_periods:2019,2020,2021",
        "roic_hurdle_share": "no_effective_roic",
        "profit_growth_volatility": "nonpositive_profit_base",
        "capex_to_ocf": "INVALID_DENOMINATOR", "fcf_to_net_profit": "INVALID_DENOMINATOR",
        "pe_median": "no_positive_earnings_or_price", "pe_percentile": "insufficient_valuation_history",
    })
    return [c, i, k]


def _rows_2024() -> list[dict[str, Any]]:
    c = _row(2024, "C", 105, _values(
        roic_nopat_median=0.15, roic_nopat_median_5y=0.13, roic_operating_median_5y=0.12,
        roic_hurdle_share=0.62, profit_growth_volatility=0.18, profit_loss_year_count=0.0,
        cr3=0.11, cr5=0.16, hhi=52.0, leader_top3_stability=0.70,
        capex_to_ocf=0.65, fcf_to_net_profit=0.95,
        pe_median=22.0, pb_median=2.10, pe_percentile=65.0, pb_percentile=60.0,
    ))
    i = _row(2024, "I", 42, _values(
        roic_nopat_median=0.08, roic_nopat_median_5y=0.075, roic_operating_median_5y=0.08,
        roic_hurdle_share=0.35, profit_growth_volatility=0.70, profit_loss_year_count=1.0,
        cr3=0.32, cr5=0.47, hhi=280.0, leader_top3_stability=0.33,
        capex_to_ocf=0.40, fcf_to_net_profit=1.20,
        pe_median=38.0, pb_median=3.20, pe_percentile=78.0, pb_percentile=70.0,
    ))
    k = _row(2024, "K", 21, _values(
        roic_nopat_median=0.03, roic_operating_median_5y=0.02, roic_hurdle_share=0.10,
        profit_loss_year_count=1.0, cr3=0.60, cr5=0.72, hhi=1600.0,
        leader_top3_stability=0.0, capex_to_ocf=0.30, fcf_to_net_profit=0.50,
        pe_median=12.0, pb_median=1.0, pe_percentile=30.0, pb_percentile=20.0,
    ), reasons={
        "roic_nopat_median_5y": "missing_periods:2020",
        "profit_growth_volatility": "nonpositive_profit_base",
    })
    o = _row(2024, "O", 3, _values(
        roic_nopat_median=0.05, roic_nopat_median_5y=0.04, roic_operating_median_5y=0.04,
        roic_hurdle_share=0.0, profit_growth_volatility=0.50, profit_loss_year_count=3.0,
        hhi=10000.0, pe_median=50.0, pb_median=4.0, pe_percentile=70.0, pb_percentile=90.0,
    ), reasons={
        "cr3": "fewer_than_3_revenue_observations",
        "cr5": "fewer_than_5_revenue_observations",
        "leader_top3_stability": "fewer_than_3_current_leader_revenue",
        "capex_to_ocf": "INVALID_DENOMINATOR", "fcf_to_net_profit": "INVALID_DENOMINATOR",
    })
    return [c, i, k, o]


def _label_profile(year: int, n: int, taxonomy: str) -> dict[str, Any]:
    if taxonomy == "csrc_2012":
        return {
            "taxonomy": "csrc_2012", "level": "L1", "selection": "L latest-restated fixture",
            "n_listed_asof": n, "n_with_label": n, "n_unknown": 0,
            "report_date_counts": {"2023-03-31": n},
            "available_at_min": "2023-04-30T00:00:00", "available_at_max": "2023-04-30T00:00:00",
            "availability_basis_counts": {"statutory_deadline_only": n},
            "certified_true_count": 0, "pit_verified_true_count": 0,
        }
    return {
        "taxonomy": "capco_association", "level": "L1", "selection": "L latest-restated fixture",
        "n_listed_asof": n, "n_with_label": n, "n_unknown": 0,
        "report_date_counts": {"2025-03-31": n},
        "available_at_min": "2025-04-30T00:00:00", "available_at_max": "2025-04-30T00:00:00",
        "availability_basis_counts": {"statutory_deadline_only": n},
        "certified_true_count": 0, "pit_verified_true_count": 0,
    }


def _year_obj(
    target: int, as_of: str, taxonomy: str, rows: list[dict[str, Any]], n_universe: int
) -> dict[str, Any]:
    return {
        "target_year": target, "as_of": as_of, "taxonomy": taxonomy,
        "taxonomy_versions": ["csrc_2012_v1" if taxonomy == "csrc_2012" else "capco_association_v1"],
        "mode": "L", "backtest_eligible": False,
        "verdict": "PARTIAL",
        "reason_codes": ["latest_restated_descriptive_only", "backtest_eligible=false"],
        "run_id": f"bt-test-{target}", "engine_version": "test_engine",
        "formula_version": "industry_panel_v1",
        "config_hash": f"cfg-{target}", "snapshot_hash": "snap-fixture",
        "result_hash": f"result-{target}",
        "n_universe_listed_asof": n_universe, "n_industry_unknown": 0,
        "n_industries": len(rows), "n_stocks_mapped": sum(r["n_stocks"] for r in rows),
        "industries": rows,
        "label_profile": _label_profile(target, n_universe, taxonomy),
        "panel_warnings": ["latest_restated_view", "backtest_eligible=false"],
        "panel_notes": {"units": "ratio decimals"},
        "non_pit_latest_only_derived_inputs": {
            "present": False, "fields_stock_year_counts": {}, "n_stocks": 0,
            "source": "fixture", "policy": "fixture",
        },
        "taxonomy_note": "L mode latest-restated labels; NOT as-of historical membership; NOT PIT",
        "run_artifact": f"runs/panel_L_{as_of}_{taxonomy}.json",
    }


def _artifact() -> dict[str, Any]:
    years = {
        "2023": _year_obj(2023, "2024-05-06", "csrc_2012", _rows_2023(), 160),
        "2024": _year_obj(2024, "2025-05-06", "capco_association", _rows_2024(), 171),
    }
    return {
        "schema_version": isc.SCHEMA_VERSION,
        "kind": "industry_history",
        "artifact_id": "industry_history_fixture_2023_2024",
        "generated_at": "2026-12-18T22:00:00+08:00",
        "trust": isc._default_trust(),
        "scope": {
            "target_years": [2023, 2024],
            "as_of_by_target_year": {"2023": "2024-05-06", "2024": "2025-05-06"},
            "taxonomy_by_target_year": {"2023": "csrc_2012", "2024": "capco_association"},
            "level": "L1", "lookback_years": 5, "hurdle": 0.10, "hurdle_basis": "after_tax",
            "mode": "L", "panel_formula_version": "industry_panel_v1", "metric_count": 16,
            "taxonomy_switch_note": "2023 csrc_2012; 2024 capco_association; L latest-restated",
        },
        "metrics_catalog": {m: copy.deepcopy(isc.METRIC_CATALOG[m]) for m in OLD_METRIC_NAMES},
        "years": years,
        # 旧 16 指标 L artifact 保留旧 not_covered（读取端原样展示）；新构建见 _not_covered_for_membership。
        "not_covered": [
            {"metric": "industry_stock_long_run_return_median_5y",
             "label": "行业内个股长期收益率中位数（5 年）",
             "reason": "未覆盖：fixture 旧 16 指标清单；不填 0。"},
            {"metric": "industry_stock_positive_return_share",
             "label": "行业内个股正收益比例（5/10 年）",
             "reason": "未覆盖：fixture 旧 16 指标清单；不填 0。"},
            {"metric": "dynamic_asof_industry_membership",
             "label": "逐期 as-of 动态行业成员（历史分类变迁）",
             "reason": "未覆盖：L 旧清单；L 为最新标签回填。"},
            {"metric": "whole_industry_market_share",
             "label": "全行业市场份额",
             "reason": "不可得：fixture 旧清单。"},
        ],
        "limitations": ["研究用近似 / 非官方认证 PIT；L latest-restated；禁止用于回测/alpha/投资建议。"],
        "provenance": {
            "source": "staging", "builder": "test_fixture",
            "built_at": "2026-12-18T22:00:00+08:00", "data_snapshot_hash": "snap-fixture",
            "engine_version": "test_engine", "formula_version": "industry_panel_v1",
            "guard": {"path": "app/core/backtest/fundamentals.py::annual_l_latest_allowed"},
            "taxonomy_basis": {"certified": False}, "warnings": [],
        },
    }


def _write(tmp_path: Path, artifact: Any, name: str = "industry_history.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = isc.main([*args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _json_out(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any], str]:
    code, out, err = _run(capsys, *args, "--json")
    return code, json.loads(out), err


# ── schema / 信任边界 ──────────────────────────────────────────────────────


def test_fixture_passes_schema_and_trust_validation() -> None:
    art = _artifact()
    assert isc.validate_artifact(art) is art
    assert art["trust"]["official_certified"] is False
    assert art["trust"]["backtest_eligible"] is False
    assert sum(len(y["industries"]) * 16 for y in art["years"].values()) == 112


def _mutate(art: dict[str, Any], case: str) -> None:
    if case == "missing_metric":
        del art["years"]["2024"]["industries"][0]["metrics"]["cr5"]
    elif case == "null_status_ok":
        art["years"]["2023"]["industries"][2]["metrics"]["roic_nopat_median"]["status"] = "ok"
    elif case == "value_status_uncomputable":
        art["years"]["2024"]["industries"][0]["metrics"]["roic_nopat_median"]["status"] = "uncomputable"
    elif case == "null_without_reason":
        art["years"]["2023"]["industries"][2]["metrics"]["pe_median"]["null_reason"] = None
    elif case == "value_with_reason":
        art["years"]["2024"]["industries"][0]["metrics"]["roic_nopat_median"]["null_reason"] = "stale"
    elif case == "unit_mismatch":
        art["years"]["2024"]["industries"][0]["metrics"]["hhi"]["unit"] = "ratio"
    elif case == "bad_ne":
        art["years"]["2024"]["industries"][0]["metrics"]["cr3"]["n_effective"] = -1
    elif case == "bad_nt":
        art["years"]["2024"]["industries"][0]["metrics"]["cr3"]["n_total"] = "9"
    elif case == "nonfinite_value":
        art["years"]["2024"]["industries"][0]["metrics"]["cr3"]["value"] = float("nan")
    elif case == "duplicate_code":
        art["years"]["2024"]["industries"][1]["industry_code"] = "C"
    elif case == "empty_industries":
        art["years"]["2023"]["industries"] = []
    elif case == "year_backtest_true":
        art["years"]["2024"]["backtest_eligible"] = True
    elif case == "year_mode_p":
        art["years"]["2024"]["mode"] = "P"
    elif case == "row_backtest_true":
        art["years"]["2024"]["industries"][0]["backtest_eligible"] = True
    elif case == "target_mismatch":
        art["years"]["2024"]["target_year"] = 2023
    elif case == "asof_target_mismatch":
        art["years"]["2024"]["as_of"] = "2024-05-06"
    elif case == "bad_asof":
        art["years"]["2024"]["as_of"] = "not-a-date"
    elif case == "bad_taxonomy":
        art["years"]["2024"]["taxonomy"] = "sw_2021"
    elif case == "missing_catalog_metric":
        del art["metrics_catalog"]["pb_percentile"]
    elif case == "bad_catalog_direction":
        art["metrics_catalog"]["cr5"]["direction"] = "up"
    elif case == "bad_catalog_unit":
        art["metrics_catalog"]["cr5"]["unit"] = "percent"
    else:  # pragma: no cover
        raise AssertionError(case)


@pytest.mark.parametrize("case", [
    "missing_metric", "null_status_ok", "value_status_uncomputable", "null_without_reason",
    "value_with_reason", "unit_mismatch", "bad_ne", "bad_nt", "nonfinite_value", "duplicate_code",
    "empty_industries", "year_backtest_true", "year_mode_p", "row_backtest_true",
    "target_mismatch", "asof_target_mismatch", "bad_asof", "bad_taxonomy",
    "missing_catalog_metric", "bad_catalog_direction", "bad_catalog_unit",
])
def test_schema_rejects_inconsistent_or_untrusted_cells(case: str) -> None:
    art = copy.deepcopy(_artifact())
    _mutate(art, case)
    with pytest.raises(isc.ArtifactError):
        isc.validate_artifact(art)


@pytest.mark.parametrize("flag", [
    "official_certified", "pit_claimed", "backtest_eligible", "alpha_claimed", "investment_advice",
])
def test_trust_boundary_rejects_claimed_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    art = copy.deepcopy(_artifact())
    art["trust"][flag] = True
    path = _write(tmp_path, art)
    code, out, err = _run(capsys, "--artifact", str(path), "--year", "2024", "--json")
    assert code == 2
    assert "ERROR" in err and isc.TRUST_BANNER in err
    payload = json.loads(out)
    assert payload["schema_version"] == "industry_screen_error_v1"
    assert payload["trust_banner"] == isc.TRUST_BANNER
    assert payload["exit_code"] == 2
    assert flag in payload["error"] and "拒绝" in payload["error"]


@pytest.mark.parametrize("case", ["level", "banner"])
def test_trust_boundary_rejects_non_research_level_or_banner(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    art = copy.deepcopy(_artifact())
    if case == "level":
        art["trust"]["level"] = "certified_pit"
    else:
        art["trust"]["banner"] = "官方认证 PIT 行业面板，可用于回测"
    path = _write(tmp_path, art)
    code, out, err = _run(capsys, "--artifact", str(path), "--json")
    assert code == 2
    assert "ERROR" in err and isc.TRUST_BANNER in err
    payload = json.loads(out)
    assert payload["exit_code"] == 2 and payload["trust_banner"] == isc.TRUST_BANNER


def test_old_single_panel_artifact_rejected_not_used(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = {
        "schema_version": "industry_research_v1",
        "as_of_date": "2025-05-06", "mode": "L", "rows": [],
    }
    path = _write(tmp_path, old, "real-industry-panel-L-capco-20250506-nonpitfix.json")
    code, out, err = _run(capsys, "--artifact", str(path), "--json")
    assert code == 2
    payload = json.loads(out)
    assert payload["exit_code"] == 2
    msg = payload["error"]
    assert "schema_version" in msg and "旧单年" in msg and "不得直接使用" in msg
    assert "nonpitfix" in msg
    assert isc.TRUST_BANNER in err


def test_missing_and_corrupt_artifact(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "nope.json"
    code, out, err = _run(capsys, "--artifact", str(missing))
    assert code == 2 and "ERROR" in err and isc.TRUST_BANNER in err
    assert "不存在" in err

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    code, out, err = _run(capsys, "--artifact", str(bad), "--json")
    assert code == 2
    payload = json.loads(out)
    assert payload["exit_code"] == 2 and "JSON 无效" in payload["error"]
    assert isc.TRUST_BANNER in err


# ── 年度表 / --year / --as-of ──────────────────────────────────────────────


def test_year_table_text_and_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write(tmp_path, _artifact())
    code, out, err = _run(capsys, "--artifact", str(path), "--year", "2023")
    assert code == 0, err
    assert isc.TRUST_BANNER in out
    for kw in BANNER_KEYWORDS:
        assert kw in out
    assert "目标年 2023" in out and "as_of=2024-05-06" in out and "csrc_2012" in out
    assert "制造业" in out and "房地产业" in out and "信息传输、软件和信息技术服务业" in out
    assert "ROIC中位" in out and "CapEx/OCF" in out and "PE分位" in out
    assert "0.1200" in out and "0.0600" in out
    # null 不填 0，且显示原因
    assert "空值原因" in out
    assert "no_effective_roic_nopat" in out and "missing_periods:2019,2020" in out
    assert "INVALID_DENOMINATOR" in out
    assert "旧 real-industry-panel-L" in out  # 污染旧 artifact 警示

    code, payload, err = _json_out(capsys, "--artifact", str(path), "--year", "2023")
    assert code == 0
    assert payload["mode"] == "year" and payload["year"] == 2023
    assert payload["trust_banner"] == isc.TRUST_BANNER
    assert payload["trust"]["official_certified"] is False
    assert payload["trust"]["backtest_eligible"] is False
    assert len(payload["industries"]) == 3
    by_code = {r["industry_code"]: r for r in payload["industries"]}
    assert by_code["C"]["metrics"]["roic_nopat_median"]["value"] == pytest.approx(0.12)
    k_roic = by_code["K"]["metrics"]["roic_nopat_median"]
    assert k_roic["value"] is None and k_roic["status"] == "uncomputable"
    assert k_roic["null_reason"] == "no_effective_roic_nopat" and k_roic["unit"] == "ratio"
    assert set(by_code["K"]["metrics"]) == set(OLD_METRIC_NAMES)
    assert payload["metric_summary"]["roic_nopat_median"]["ok"] == 2
    assert payload["metric_summary"]["roic_nopat_median"]["null"] == 1
    assert payload["coverage"]["n_stocks_sum"] == 160
    assert payload["label_profile"]["report_date_counts"] == {"2023-03-31": 160}
    assert payload["label_profile"]["certified_true_count"] == 0


def test_as_of_maps_to_target_year_and_matches_year_selector(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _artifact())
    code, by_year, _ = _json_out(capsys, "--artifact", str(path), "--year", "2024")
    assert code == 0
    code, by_asof, _ = _json_out(capsys, "--artifact", str(path), "--as-of", "2025-05-06")
    assert code == 0
    assert by_asof["year"] == 2024 and by_asof["as_of"] == "2025-05-06"
    assert [r["industry_code"] for r in by_asof["industries"]] == [
        r["industry_code"] for r in by_year["industries"]
    ]
    assert by_asof["taxonomy"] == "capco_association"
    assert len(by_asof["industries"]) == 4
    # 2024 fixture has 7 null cells (K×2 + O×5); verify null reasons preserved
    cells = [c for r in by_asof["industries"] for c in r["metrics"].values()]
    assert sum(1 for c in cells if c["value"] is None) == 7
    assert sum(1 for c in cells if c["status"] == "ok") == 57


def test_year_and_as_of_invalid_or_inconsistent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _artifact())
    for bad in ("2017", "2025", "abcd", "2024.0"):
        code, out, err = _run(capsys, "--artifact", str(path), "--year", bad)
        assert code == 2 and "ERROR" in err
        assert "--year" in err
        assert isc.TRUST_BANNER in err
    code, out, err = _run(capsys, "--artifact", str(path), "--as-of", "2024-05-05")
    assert code == 2 and "ERROR" in err and "可选 as-of" in err
    code, payload, err = _json_out(
        capsys, "--artifact", str(path), "--year", "2023", "--as-of", "2025-05-06"
    )
    assert code == 2
    assert payload["exit_code"] == 2 and "不一致" in payload["error"]


# ── 指标筛选 / 阈值 / 排序 / top ──────────────────────────────────────────


def test_metric_threshold_filters_only_non_null_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _artifact())
    # 2023 roic: C=0.12, I=0.06, K=null. --min 0.10 → 仅 C；K 的 null 被阈值排除而非当 0。
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median", "--min", "0.10", "--year", "2023"
    )
    assert code == 0
    assert payload["mode"] == "metric" and payload["metric"] == "roic_nopat_median"
    assert [r["code"] for r in payload["rows"]] == ["C"]
    assert payload["n_considered"] == 3 and payload["n_with_value"] == 2 and payload["n_null"] == 1
    assert payload["n_matched"] == 1 and payload["n_null_excluded_by_threshold"] == 1
    assert payload["rows"][0]["value"] == pytest.approx(0.12)
    assert "null" not in [r["value"] for r in payload["rows"]]

    # --min 0.0：null 仍不参与（K 不在结果里），不当作 0.0 命中
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median", "--min", "0.0", "--year", "2023"
    )
    assert code == 0
    assert [r["code"] for r in payload["rows"]] == ["C", "I"]
    assert payload["n_matched"] == 2 and payload["n_null_excluded_by_threshold"] == 1

    # --max 0.10 → 仅 I=0.06；C 超出、K null 不参与
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median", "--max", "0.10", "--year", "2023"
    )
    assert code == 0 and [r["code"] for r in payload["rows"]] == ["I"]

    # 区间 [0.07, 0.13] → C=0.12；I=0.06 低于下限；K null
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median",
        "--min", "0.07", "--max", "0.13", "--year", "2023",
    )
    assert code == 0 and [r["code"] for r in payload["rows"]] == ["C"]
    assert payload["n_matched"] == 1 and payload["n_null_excluded_by_threshold"] == 1


def test_metric_without_threshold_includes_null_last_with_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _artifact())
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median", "--year", "2023"
    )
    assert code == 0
    assert payload["order"] == "value_desc" and payload["nulls_included_in_rows"] is True
    assert [r["code"] for r in payload["rows"]] == ["C", "I", "K"]
    assert [r["value"] for r in payload["rows"]] == [pytest.approx(0.12), pytest.approx(0.06), None]
    last = payload["rows"][-1]
    assert last["status"] == "uncomputable" and last["null_reason"] == "no_effective_roic_nopat"
    assert payload["n_matched"] == 2 and payload["n_null"] == 1
    assert payload["n_null_excluded_by_threshold"] == 0

    code, out, err = _run(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median", "--year", "2023"
    )
    assert code == 0 and "null: no_effective_roic_nopat" in out


def test_metric_direction_default_sort_and_ascending(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _artifact())
    # lower_better：capex_to_ocf 2024：K=0.30, I=0.40, C=0.65, O=null → 默认升序（好在前）
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "capex_to_ocf", "--year", "2024"
    )
    assert code == 0
    assert payload["direction"] == "lower_better" and payload["order"] == "value_asc"
    assert [r["code"] for r in payload["rows"]] == ["K", "I", "C", "O"]
    assert payload["rows"][-1]["null_reason"] == "INVALID_DENOMINATOR"

    # --ascending 反向：高值优先；null 仍最后
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "capex_to_ocf", "--year", "2024", "--ascending"
    )
    assert code == 0 and payload["order"] == "value_desc"
    assert [r["code"] for r in payload["rows"]] == ["C", "I", "K", "O"]

    # higher_better：roic 2024 默认降序；--ascending 升序
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median", "--year", "2024"
    )
    assert code == 0 and payload["order"] == "value_desc"
    assert [r["code"] for r in payload["rows"]] == ["C", "I", "O", "K"]
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median", "--year", "2024", "--ascending"
    )
    assert code == 0 and payload["order"] == "value_asc"
    assert [r["code"] for r in payload["rows"]] == ["K", "O", "I", "C"]


def test_metric_filter_across_all_years(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write(tmp_path, _artifact())
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median", "--min", "0.10"
    )
    assert code == 0
    assert payload["year"] is None and payload["order"] == "value_desc"
    # 有值 6 行（2023: C/I；2024: C/I/K/O），null 1 行（2023 K）；命中 C 2024=0.15、C 2023=0.12
    assert payload["n_considered"] == 7 and payload["n_with_value"] == 6 and payload["n_null"] == 1
    assert payload["n_matched"] == 2 and payload["n_null_excluded_by_threshold"] == 1
    assert [(r["year"], r["code"], r["value"]) for r in payload["rows"]] == [
        (2024, "C", pytest.approx(0.15)), (2023, "C", pytest.approx(0.12)),
    ]

    # 空结果：合法 exit 0，明确提示未填 0
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median", "--min", "0.99"
    )
    assert code == 0
    assert payload["rows"] == [] and payload["n_matched"] == 0
    code, out, err = _run(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median", "--min", "0.99"
    )
    assert code == 0 and "无匹配结果" in out and "不填 0" in out and isc.TRUST_BANNER in out


def test_top_ranking_behavior(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write(tmp_path, _artifact())
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median", "--top", "2", "--year", "2024"
    )
    assert code == 0 and payload["mode"] == "top"
    assert payload["year"] == 2024 and payload["year_selection"] == "specified_year"
    assert [r["code"] for r in payload["rows"]] == ["C", "I"]
    assert [r["rank"] for r in payload["rows"]] == [1, 2]
    assert payload["n_returned"] == 2 and payload["n_considered"] == 4

    # 不给 --year：默认最新目标年（2024），并显式标注
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median", "--top", "3"
    )
    assert code == 0
    assert payload["year"] == 2024 and payload["year_selection"] == "latest_year_default"
    assert [r["code"] for r in payload["rows"]] == ["C", "I", "O"]

    # --ascending：低值优先（bottom）
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median",
        "--top", "2", "--year", "2024", "--ascending",
    )
    assert code == 0 and payload["order"] == "value_asc"
    assert [r["code"] for r in payload["rows"]] == ["K", "O"]

    # lower_better 指标默认升序取“好”的前 N；--ascending 反转为高值
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "capex_to_ocf", "--top", "2", "--year", "2024"
    )
    assert code == 0 and payload["order"] == "value_asc"
    assert [r["code"] for r in payload["rows"]] == ["K", "I"]
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "capex_to_ocf",
        "--top", "2", "--year", "2024", "--ascending",
    )
    assert code == 0 and [r["code"] for r in payload["rows"]] == ["C", "I"]

    # 阈值 + top：null 排除不被当作 0；top 大于候选数返回全部有值
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "roic_nopat_median",
        "--min", "0.06", "--top", "99", "--year", "2024",
    )
    assert code == 0 and [r["code"] for r in payload["rows"]] == ["C", "I"]
    assert payload["n_matched"] == 2 and payload["n_returned"] == 2

    # 空匹配：exit 0，rows=[]，不发散/不填 0
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--metric", "pe_median",
        "--min", "100", "--top", "3", "--year", "2023",
    )
    assert code == 0 and payload["rows"] == [] and payload["n_returned"] == 0
    code, out, err = _run(
        capsys, "--artifact", str(path), "--metric", "pe_median", "--min", "100", "--top", "3", "--year", "2023"
    )
    assert code == 0 and "无匹配结果" in out and isc.TRUST_BANNER in out


# ── 行业历史 ──────────────────────────────────────────────────────────────


def test_industry_history_by_name_code_and_substring(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _artifact())
    code, payload, _ = _json_out(capsys, "--artifact", str(path), "--industry", "制造业")
    assert code == 0 and payload["mode"] == "industry" and payload["metric"] is None
    assert payload["industry_code"] == "C" and payload["industry_names"] == ["制造业"]
    assert [h["year"] for h in payload["history"]] == [2023, 2024]
    assert [h["taxonomy"] for h in payload["history"]] == ["csrc_2012", "capco_association"]
    assert [h["metrics"]["roic_nopat_median"]["value"] for h in payload["history"]] == [
        pytest.approx(0.12), pytest.approx(0.15),
    ]
    assert payload["missing_years"] == []

    code, out, err = _run(capsys, "--artifact", str(path), "--industry", "制造业")
    assert code == 0 and isc.TRUST_BANNER in out
    assert "行业=C 制造业" in out
    for kw in ("2023", "2024", "csrc_2012", "capco_association", "ROIC中位", "CapEx/OCF",
               "taxonomy 切换", "不可严格同比"):
        assert kw in out
    assert "0.1200" in out and "0.1500" in out

    # 代码大小写不敏感
    code, payload, _ = _json_out(capsys, "--artifact", str(path), "--industry", "c")
    assert code == 0 and payload["industry_code"] == "C"
    # 唯一子串
    code, payload, _ = _json_out(capsys, "--artifact", str(path), "--industry", "信息传输")
    assert code == 0 and payload["industry_code"] == "I"
    # 单年 + 行业
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--industry", "C", "--year", "2024"
    )
    assert code == 0 and [h["year"] for h in payload["history"]] == [2024]
    # 某行业缺某年 → missing_years 显式披露，不造行
    code, payload, _ = _json_out(capsys, "--artifact", str(path), "--industry", "O")
    assert code == 0 and payload["industry_code"] == "O"
    assert [h["year"] for h in payload["history"]] == [2024]
    assert payload["missing_years"] == [2023]
    code, out, err = _run(capsys, "--artifact", str(path), "--industry", "O")
    assert code == 0 and "缺失年份" in out and "[2023]" in out


def test_industry_ambiguous_unknown_and_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _artifact())
    code, out, err = _run(capsys, "--artifact", str(path), "--industry", "业")
    assert code == 2 and "ERROR" in err
    assert "匹配多个行业" in err and "请用完整名称或行业代码" in err
    assert "C=" in err and "I=" in err and "K=" in err
    assert isc.TRUST_BANNER in err

    code, out, err = _run(capsys, "--artifact", str(path), "--industry", "钢铁")
    assert code == 2 and "未知行业" in err and "C=制造业" in err

    code, out, err = _run(capsys, "--artifact", str(path), "--industry", "  ")
    assert code == 2 and "--industry 不能为空" in err

    # 代码 Z 不存在 → 未知（不把未知代码当 0 行静默）
    code, out, err = _run(capsys, "--artifact", str(path), "--industry", "Z", "--json")
    assert code == 2
    payload = json.loads(out)
    assert payload["exit_code"] == 2 and "未知行业" in payload["error"]


def test_industry_metric_history_and_null_threshold(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _artifact())
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--industry", "C", "--metric", "roic_nopat_median"
    )
    assert code == 0 and payload["mode"] == "industry" and payload["metric"] == "roic_nopat_median"
    assert payload["order"] == "year_asc"
    assert [(r["year"], r["value"]) for r in payload["rows"]] == [
        (2023, pytest.approx(0.12)), (2024, pytest.approx(0.15)),
    ]
    assert payload["n_years"] == 2 and payload["n_with_value"] == 2 and payload["n_matched"] == 2

    # K 的 5y ROIC 两年均 null；不带阈值时保留 null 行+原因，带阈值时 null 被排除（不当 0）
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--industry", "K", "--metric", "roic_nopat_median_5y"
    )
    assert code == 0
    assert [r["value"] for r in payload["rows"]] == [None, None]
    assert [r["null_reason"] for r in payload["rows"]] == [
        "missing_periods:2019,2020", "missing_periods:2020",
    ]

    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--industry", "K", "--metric", "roic_nopat_median_5y",
        "--min", "0.0",
    )
    assert code == 0
    assert payload["rows"] == [] and payload["n_matched"] == 0
    assert payload["n_null_excluded_by_threshold"] == 2 and payload["n_with_value"] == 0
    code, out, err = _run(
        capsys, "--artifact", str(path), "--industry", "K", "--metric", "roic_nopat_median_5y",
        "--min", "0.0",
    )
    assert code == 0 and "无匹配结果" in out and "不填 0" in out and isc.TRUST_BANNER in out

    # 阈值只命中 2024（0.15）
    code, payload, _ = _json_out(
        capsys, "--artifact", str(path), "--industry", "C", "--metric", "roic_nopat_median",
        "--min", "0.13",
    )
    assert code == 0 and [(r["year"], r["value"]) for r in payload["rows"]] == [(2024, pytest.approx(0.15))]


# ── 参数错误 / 目录 / 信任横幅 ──────────────────────────────────────────────


@pytest.mark.parametrize("args,needle", [
    (["--min", "0.1"], "需要配合 --metric"),
    (["--max", "0.1"], "需要配合 --metric"),
    (["--metric", "no_such_metric"], "未知指标"),
    (["--metric", "roic_nopat_median", "--min", "0.5", "--max", "0.1"], "区间为空"),
    (["--ascending"], "仅用于 --metric"),
    (["--top", "3"], "需要同时指定 --metric"),
    (["--metric", "roic_nopat_median", "--top", "0"], "正整数"),
    (["--metric", "roic_nopat_median", "--top", "-2"], "正整数"),
    (["--metric", "roic_nopat_median", "--top", "3", "--industry", "C"], "不能与 --industry"),
    (["--list-metrics", "--year", "2024"], "不能与筛选参数混用"),
    (["--list-years", "--metric", "roic_nopat_median"], "不能与筛选参数混用"),
])
def test_invalid_query_arguments_exit_2_with_banner(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str], needle: str
) -> None:
    path = _write(tmp_path, _artifact())
    code, out, err = _run(capsys, "--artifact", str(path), *args)
    assert code == 2
    assert "ERROR" in err and needle in err
    assert isc.TRUST_BANNER in err
    # --json 错误也带信任横幅与 exit_code
    code, out, err = _run(capsys, "--artifact", str(path), *args, "--json")
    assert code == 2
    payload = json.loads(out)
    assert payload["schema_version"] == "industry_screen_error_v1"
    assert payload["trust_banner"] == isc.TRUST_BANNER
    assert payload["exit_code"] == 2


def test_build_argument_validation_happens_before_data_load(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for args, needle in (
        (["--build", "--year", "2024"], "不能与查询/筛选参数混用"),
        (["--build", "--min", "0.1"], "不能与查询/筛选参数混用"),
        (["--build", "--years", "2024-2018"], "区间倒置"),
        (["--build", "--years", "abc"], "无法解析"),
        (["--build", "--hurdle", "-1"], "--hurdle"),
        (["--build", "--lookback-years", "0"], "--lookback-years"),
        (["--build", "--years", "2026"], "超出支持范围"),
    ):
        code, out, err = _run(capsys, *args)
        assert code == 2, (args, err)
        assert "ERROR" in err and needle in err
        assert isc.TRUST_BANNER in err
    # 这些路径都在加载数据前失败，不应产生 artifact
    assert not (tmp_path / "x.json").exists()


def test_catalog_listings_and_overview_include_banner(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _artifact())
    code, out, err = _run(capsys, "--artifact", str(path), "--list-metrics")
    assert code == 0 and isc.TRUST_BANNER in out
    for metric in OLD_METRIC_NAMES:
        assert metric in out
    assert "ROIC 超过 hurdle 的成员占比" in out and "CR3（上市公司披露营收代理）" in out
    code, out, err = _run(capsys, "--artifact", str(path), "--list-years")
    assert code == 0 and "2023" in out and "2024" in out and "2024-05-06" in out
    assert isc.TRUST_BANNER in out

    code, payload, _ = _json_out(capsys, "--artifact", str(path))
    assert code == 0 and payload["mode"] == "overview"
    assert payload["trust_banner"] == isc.TRUST_BANNER
    assert payload["trust"]["level"] == "research_approximate"
    for key in isc.TRUST_FALSE_KEYS:
        assert payload["trust"][key] is False
    assert [y["target_year"] for y in payload["years"]] == [2023, 2024]
    assert set(payload["metrics_catalog"]) == set(OLD_METRIC_NAMES)
    assert payload["coverage"]["n_cells"] == 112
    assert payload["coverage"]["cells_ok"] == 95
    assert payload["coverage"]["cells_null"] == 17
    assert payload["coverage"]["by_metric"]["capex_to_ocf"]["ok"] == 5
    assert payload["coverage"]["by_metric"]["capex_to_ocf"]["null_reasons"] == {
        "INVALID_DENOMINATOR": 2,
    }
    assert payload["not_covered"] and payload["limitations"]

    code, out, err = _run(capsys, "--artifact", str(path))
    assert code == 0 and isc.TRUST_BANNER in out
    for kw in ("年度覆盖概览", "16 指标可用性", "未覆盖 / 只做近似", "局限与诚实边界",
               "taxonomy 切换与标签口径", "不构成 alpha"):
        assert kw in out
    assert "95/112" in out
    for metric in OLD_METRIC_NAMES:
        assert metric in out


def test_all_text_modes_carry_trust_banner(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _artifact())
    commands = [
        [], ["--year", "2024"], ["--as-of", "2025-05-06"],
        ["--metric", "roic_nopat_median", "--min", "0.10"],
        ["--metric", "roic_nopat_median", "--min", "0.10", "--year", "2024", "--top", "3"],
        ["--industry", "C"], ["--industry", "C", "--metric", "roic_nopat_median"],
        ["--list-metrics"], ["--list-years"],
    ]
    for args in commands:
        code, out, err = _run(capsys, "--artifact", str(path), *args)
        assert code == 0, (args, err)
        assert isc.TRUST_BANNER in out, args
        assert "非官方认证" in out and "不构成 alpha" in out, args
        assert "backtest_eligible=false" in out, args
        assert "旧 real-industry-panel-L" in out, args


# ── build 定义/计划（不发全量运行）─────────────────────────────────────────


def test_taxonomy_schedule_and_build_definition() -> None:
    from datetime import date

    for as_of, expected in (
        (date(2019, 5, 6), "csrc_2012"), (date(2020, 5, 6), "csrc_2012"),
        (date(2021, 5, 6), "csrc_2012"), (date(2022, 5, 6), "csrc_2012"),
        (date(2023, 5, 6), "csrc_2012"), (date(2024, 5, 6), "csrc_2012"),
        (date(2025, 5, 6), "capco_association"),
    ):
        assert isc._taxonomy_for_as_of(as_of) == expected, as_of
    assert isc._as_of_for_target_year(2018).isoformat() == "2019-05-06"
    assert isc._as_of_for_target_year(2024).isoformat() == "2025-05-06"
    assert isc._parse_years(None) == list(range(2018, 2025))
    assert isc._parse_years("2020,2019") == [2019, 2020]
    assert isc._parse_years("2018-2020") == [2018, 2019, 2020]
    with pytest.raises(isc.ScreenError):
        isc._parse_years("2024-2018")
    with pytest.raises(isc.ScreenError):
        isc._parse_years("2026")

    base = json.loads(isc.L_DEFINITION_TEMPLATE.read_text(encoding="utf-8"))
    definition = isc._build_definition(
        base, target_year=2024, as_of=date(2025, 5, 6), taxonomy="capco_association",
        level="L1", lookback_years=5, hurdle=0.10, hurdle_basis="after_tax",
    )
    assert definition["mode"] == "industry_panel"
    assert definition["panel"] == {
        "mode": "L", "as_of": "2025-05-06", "taxonomy": "capco_association", "level": "L1",
        "lookback_years": 5, "hurdle": 0.10, "hurdle_basis": "after_tax",
    }
    assert definition["market"]["taxonomy"] == "capco_association"
    assert definition["market"]["hurdle"] == 0.10
    assert definition["formation"]["start"] == "2024-01-01"
    assert definition["walk_forward"] is None and definition["rule_selection"] is None
    assert definition["research"]["panel_purpose"] and "NOT PIT" in definition["research"]["panel_purpose"]
    assert definition["research"]["panel_purpose"].count("NOT backtest eligible") == 1
    # 原 base 定义不被原地修改（不同年份/参数互不污染）
    assert base["panel"]["as_of"] == "2025-05-06" and base["panel"]["mode"] == "L"


def test_build_summary_renderer_uses_coverage_by_year_keys() -> None:
    """回归：build 结尾汇总曾用 v['ok_cells'] 而 coverage_by_year 为 ok → KeyError 退出码 1。"""
    summary = {
        "trust_banner": isc.TRUST_BANNER,
        "artifact": {"path": "x/industry_history.json"},
        "build_seconds": 12.0,
        "source": "backtest-db",
        "data_snapshot_hash": "snap",
        "target_years": [2023, 2024],
        "n_industries_by_year": {"2023": 3, "2024": 4},
        "cells_ok": 95,
        "cells_total": 112,
        "cells_ok_rate": 0.8482,
        "coverage_by_year": {
            "2023": {"n_industries": 3, "cells": 48, "ok": 38, "null": 10, "ok_rate": 0.7917},
            "2024": {"n_industries": 4, "cells": 64, "ok": 57, "null": 7, "ok_rate": 0.8906},
        },
        "csv": {"path": "x/industry_history.csv", "rows": 7},
        "runs_dir": "x/runs",
    }
    lines = isc._build_summary_lines(summary)
    text = "\n".join(lines)
    assert lines[0] == isc.TRUST_BANNER
    assert "2023=38/48" in text and "2024=57/64" in text
    assert "95/112" in text and "CSV: x/industry_history.csv (7 行)" in text
    assert "x/runs" in text


# ── 真实 artifact（存在时；可选校验）─────────────────────────────────────────


def test_real_artifact_schema_and_coverage_if_present() -> None:
    if not REAL_ARTIFACT.is_file():
        pytest.skip("真实 industry_history.json 不在当前工作树 .planning（fixture 已覆盖 schema/筛选）")
    art = isc.load_artifact(REAL_ARTIFACT)
    assert art["schema_version"] == "industry_history_v1"
    assert [int(k) for k in sorted(art["years"], key=int)] == list(range(2018, 2025))
    expected_taxonomy = {str(y): ("csrc_2012" if y <= 2023 else "capco_association") for y in range(2018, 2025)}
    for yk, yobj in art["years"].items():
        assert yobj["as_of"] == f"{int(yk) + 1}-05-06"
        assert yobj["taxonomy"] == expected_taxonomy[yk]
        assert yobj["mode"] == "L" and yobj["backtest_eligible"] is False
        assert len(yobj["industries"]) >= 10
        for row in yobj["industries"]:
            assert set(row["metrics"]) == set(art["metrics_catalog"])
        lp = yobj.get("label_profile") or {}
        assert lp.get("certified_true_count") == 0 and lp.get("pit_verified_true_count") == 0
    prov = art["provenance"]
    assert prov["source"] in ("staging", "backtest-db")
    assert prov["data_snapshot_hash"] and len(prov["data_snapshot_hash"]) == 64
    assert "annual_l_latest_allowed" in prov["engine"]["guard"]["path"]
    assert prov["engine"]["engine_version"] and prov["engine"]["panel_formula_version"]
    assert prov["engine"]["guard"]["path"].startswith("app/core/backtest/fundamentals.py")
    assert prov.get("timings") and prov.get("observed_resources") and prov.get("build_notes")
    assert prov["source_detail"].get("date_from") and prov["source_detail"].get("date_to")
    assert art["trust"]["official_certified"] is False and art["trust"]["pit_claimed"] is False
    # 每个 cell 的 null 必须有原因、有值必须 ok（已由 load_artifact 校验）；这里额外检查 null 数量不伪造 ok
    nulls = [
        (yk, row["industry_code"], m, cell["null_reason"])
        for yk, yobj in art["years"].items()
        for row in yobj["industries"] for m, cell in row["metrics"].items()
        if cell["value"] is None
    ]
    assert all(reason and reason != "0" for *_, reason in nulls)
    assert art["coverage"]["cells_ok"] + art["coverage"]["cells_null"] == art["coverage"]["n_cells"]


def test_real_artifact_cli_year_and_filter_if_present(
    capsys: pytest.CaptureFixture[str],
) -> None:
    if not REAL_ARTIFACT.is_file():
        pytest.skip("真实 industry_history.json 不在当前工作树 .planning")
    art_path = str(REAL_ARTIFACT)
    code, payload, err = _json_out(capsys, "--artifact", art_path, "--year", "2024")
    assert code == 0, err
    assert payload["mode"] == "year" and payload["year"] == 2024
    assert payload["trust_banner"] == isc.TRUST_BANNER
    assert payload["taxonomy"] == "capco_association"
    assert payload["as_of"] == "2025-05-06"
    assert payload["trust"]["backtest_eligible"] is False
    assert payload["label_profile"]["certified_true_count"] == 0
    assert payload["label_profile"]["pit_verified_true_count"] == 0
    rows = payload["industries"]
    assert len(rows) >= 10
    real_catalog = isc.load_artifact(REAL_ARTIFACT)["metrics_catalog"]
    assert all(set(r["metrics"]) == set(real_catalog) for r in rows)

    # 阈值筛选：只取有值且 >= 阈值；null 不参与、不当作 0
    code, payload, err = _json_out(
        capsys, "--artifact", art_path, "--metric", "roic_nopat_median",
        "--min", "0.10", "--year", "2024",
    )
    assert code == 0, err
    assert all(r["value"] is not None and r["value"] >= 0.10 for r in payload["rows"])
    assert all(r["n_effective"] >= 1 for r in payload["rows"])
    assert payload["n_matched"] == len(payload["rows"])
    assert payload["n_null_excluded_by_threshold"] == payload["n_null"]

    code, out, err = _run(capsys, "--artifact", art_path, "--industry", "制造业", "--metric", "roic_nopat_median")
    assert code == 0 and "行业=C 制造业" in out and "2023" in out and "2024" in out
    assert isc.TRUST_BANNER in out

    code, out, err = _run(capsys, "--artifact", art_path, "--year", "2024", "--top", "3", "--metric", "cr5")
    assert code == 0 and "排名" in out and isc.TRUST_BANNER in out

    code, overview, err = _json_out(capsys, "--artifact", art_path)
    assert code == 0, err
    ps = overview["provenance_summary"]
    assert ps["engine_version"] and ps["formula_version"]
    assert ps["source"] == isc.load_artifact(REAL_ARTIFACT)["provenance"]["source"]
    assert ps["guard"]["path"].endswith("annual_l_latest_allowed")
    assert overview["coverage"]["cells_ok"] == 1958 and overview["coverage"]["n_cells"] == 2128
    # 新 artifact 的 narrative 必须反映真实标签分布（不能声称 csrc 各年全部同一日期）
    lim_text = "\n".join(overview["limitations"])
    assert "2023 目标年另含 79 只 report_date=2022-12-31" in lim_text
    assert "ROIC 有效覆盖有限" in lim_text
    assert "行业未知/未映射" in lim_text


def test_cli_subprocess_help_and_argparse_error_carry_banner() -> None:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    help_run = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"], cwd=str(ROOT), capture_output=True,
        text=True, encoding="utf-8", errors="replace", env=env, timeout=120, check=False,
    )
    assert help_run.returncode == 0
    assert isc.TRUST_BANNER in help_run.stdout
    assert "--membership" in help_run.stdout
    assert "industry_history_asof.json" in help_run.stdout
    bad_run = subprocess.run(
        [sys.executable, str(SCRIPT), "--no-such-flag"], cwd=str(ROOT), capture_output=True,
        text=True, encoding="utf-8", errors="replace", env=env, timeout=120, check=False,
    )
    assert bad_run.returncode == 2
    assert isc.TRUST_BANNER in bad_run.stderr
    assert "unrecognized arguments" in bad_run.stderr


def test_real_cli_under_gbk_console_does_not_crash() -> None:
    """Windows 控制台默认 GBK：真实 artifact 的年度表含中文/符号，不能因编码崩（exit 0）。"""
    if not REAL_ARTIFACT.is_file():
        pytest.skip("真实 industry_history.json 不在当前工作树 .planning")
    env = {**os.environ}
    env.pop("PYTHONIOENCODING", None)
    env.pop("PYTHONUTF8", None)
    run = subprocess.run(
        [sys.executable, str(SCRIPT), "--artifact", str(REAL_ARTIFACT), "--year", "2024"],
        cwd=str(ROOT), capture_output=True, env=env, timeout=120, check=False,
    )
    assert run.returncode == 0, run.stderr.decode("utf-8", "replace")
    # 输出按 Windows 控制台编码（cp936/gbk）或 UTF-8（若环境启用）之一解码，至少 ASCII 标识与信任横幅关键词可读。
    decoded = None
    for enc in ("gbk", "utf-8"):
        try:
            candidate = run.stdout.decode(enc)
        except UnicodeDecodeError:
            continue
        if "研究用近似" in candidate and "2024" in candidate:
            decoded = candidate
            break
    assert decoded is not None, "stdout 解码后未找到信任横幅/年份（可能控制台编码异常）"
    assert "非官方认证" in decoded and "制造业" in decoded


# ── mode A（逐期 as-of 未认证近似）/ membership（D7）──────────────────────


def _asof_artifact() -> dict[str, Any]:
    """把 L fixture 转成结构等价的 A artifact（mode A / 逐期 as-of 声明）。"""
    art = copy.deepcopy(_artifact())
    art["artifact_id"] = "industry_history_fixture_2023_2024_A_asof_uncertified_approx"
    art["scope"].update({
        "mode": "A",
        "membership": "asof",
        "taxonomy_switch_note": "2023 csrc_2012; 2024 capco_association; A as-of dynamic membership",
    })
    for target, yobj in art["years"].items():
        yobj["mode"] = "A"
        yobj["verdict"] = "PARTIAL"
        yobj["reason_codes"] = ["asof_uncertified_approximation", "backtest_eligible=false"]
        yobj["panel_warnings"] = [
            "asof_uncertified_view", "backtest_eligible=false",
            "industry_labels_uncertified_asof_available_at_proxy",
        ]
        yobj["panel_notes"] = {
            "units": "ratio decimals",
            "membership_basis": (
                "A: per-stock latest industry label with available_at <= as_of 15:00 cutoff "
                "(CSMAR Indcd; certified=False, pit_verified=False); dynamic as-of membership, "
                "uncertified approximation, NOT PIT"
            ),
        }
        profile = _label_profile(int(target), int(yobj["n_universe_listed_asof"]), yobj["taxonomy"])
        profile["selection"] = (
            "A as-of uncertified: per-stock latest label with available_at <= as_of 15:00 cutoff "
            "(certified_only=False, allow_latest=False); dynamic as-of membership; "
            "uncertified approximation, NOT PIT certified"
        )
        yobj["label_profile"] = profile
        yobj["taxonomy_note"] = (
            "A mode as-of dynamic membership; NOT PIT certified; NOT backtest eligible"
        )
        yobj["non_pit_latest_only_derived_inputs"]["policy"] = (
            "A as-of uncertified descriptive only; review_status=not_mapped derived inputs; "
            "NOT PIT; NOT backtest eligible"
        )
        yobj["run_artifact"] = f"runs/panel_A_{yobj['as_of']}_{yobj['taxonomy']}_A.json"
        for row in yobj["industries"]:
            row["mode"] = "A"
            row["backtest_eligible"] = False
    art["not_covered"] = isc._not_covered_for_membership("asof")
    art["limitations"] = isc._limitations_for_membership("asof")
    prov = art["provenance"]
    prov["guard"] = {
        "path": (
            "app/core/backtest/fundamentals.py::annual_l_latest_allowed + "
            "annual_period_financial_at (l_descriptive original-first; allow_latest=True; "
            "cutoff = as_of 15:00 still enforced)"
        ),
        "policy": (
            "l_descriptive / original-first (allow_latest=True; cutoff = as_of 15:00 still enforced); "
            "plus separate not_mapped derived ledger (interest_bearing_debt/capex) merged for "
            "allow_latest only and cutoff-filtered (available_at <= cutoff); NON_PIT"
        ),
    }
    prov["engine"] = {
        "engine_version": prov.get("engine_version") or "test_engine",
        "panel_formula_version": prov.get("formula_version") or "industry_panel_v1",
        "panel_mode": "A (as-of uncertified approximation)",
        "guard": dict(prov["guard"]),
        "annual_metric_value_policy": (
            "l_descriptive original-first + cutoff + not_mapped derived ledger (cutoff-filtered)"
        ),
        "mode": (
            "A; backtest_eligible=false; pit_only=false; latest_restated_used=false; "
            "certified=false; pit_verified=false"
        ),
    }
    prov["membership"] = {"requested": "asof", "panel_mode": "A"}
    return art


def test_both_a_and_l_fixtures_pass_validation_and_new_not_covered_only_whole_share() -> None:
    l_art = _artifact()
    a_art = _asof_artifact()
    assert isc.validate_artifact(l_art) is l_art
    assert isc.validate_artifact(a_art) is a_art
    assert a_art["scope"]["mode"] == "A"
    assert all(y["mode"] == "A" for y in a_art["years"].values())
    assert all(r["mode"] == "A" for y in a_art["years"].values() for r in y["industries"])
    assert a_art["trust"]["backtest_eligible"] is False
    assert a_art["trust"]["pit_claimed"] is False
    # 新构建（A/L 25 指标）只保留 whole_industry_market_share；旧 16 指标 L artifact 自带旧清单原样保留。
    l_not = {item["metric"] for item in isc._not_covered_for_membership("latest")}
    a_not = {item["metric"] for item in isc._not_covered_for_membership("asof")}
    assert l_not == {"whole_industry_market_share"}
    assert a_not == {"whole_industry_market_share"}
    assert "dynamic_asof_industry_membership" in {
        item["metric"] for item in l_art["not_covered"]
    }
    assert "dynamic_asof_industry_membership" not in {
        item["metric"] for item in a_art["not_covered"]
    }
    assert {item["metric"] for item in a_art["not_covered"]} == {"whole_industry_market_share"}
    assert "规模以上工业企业" in isc.WHOLE_INDUSTRY_MARKET_SHARE_REASON
    assert any("规模以上工业企业" in text for text in a_art["limitations"])
    assert any("certified=False" in item and "pit_verified=False" in item for item in a_art["limitations"])
    assert any("CSMAR Indcd" in item and "滞后" in item for item in a_art["limitations"])
    assert any("不得进入回测" in item for item in a_art["limitations"])


def _mutate_asof(art: dict[str, Any], case: str) -> None:
    if case == "trust_backtest_true":
        art["trust"]["backtest_eligible"] = True
    elif case == "trust_pit_claimed_true":
        art["trust"]["pit_claimed"] = True
    elif case == "trust_banner_missing":
        del art["trust"]["banner"]
    elif case == "artifact_pit_certified_true":
        art["pit_certified"] = True
    elif case == "scope_mode_p":
        art["scope"]["mode"] = "P"
    elif case == "scope_backtest_true":
        art["scope"]["backtest_eligible"] = True
    elif case == "year_backtest_true":
        art["years"]["2024"]["backtest_eligible"] = True
    elif case == "year_pit_certified_true":
        art["years"]["2024"]["pit_certified"] = True
    elif case == "year_mode_l":
        art["years"]["2024"]["mode"] = "L"
    elif case == "row_backtest_true":
        art["years"]["2024"]["industries"][0]["backtest_eligible"] = True
    elif case == "row_pit_certified_true":
        art["years"]["2024"]["industries"][0]["pit_certified"] = True
    elif case == "row_mode_l":
        art["years"]["2024"]["industries"][0]["mode"] = "L"
    else:  # pragma: no cover
        raise AssertionError(case)


@pytest.mark.parametrize("case", [
    "trust_backtest_true", "trust_pit_claimed_true", "trust_banner_missing",
    "artifact_pit_certified_true", "scope_mode_p", "scope_backtest_true",
    "year_backtest_true", "year_pit_certified_true", "year_mode_l",
    "row_backtest_true", "row_pit_certified_true", "row_mode_l",
])
def test_asof_artifact_rejects_backtest_pit_banner_or_mode_claims(case: str) -> None:
    art = _asof_artifact()
    _mutate_asof(art, case)
    with pytest.raises(isc.ArtifactError):
        isc.validate_artifact(art)


def test_cli_rejects_asof_artifact_claiming_backtest_eligible(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    art = _asof_artifact()
    art["years"]["2024"]["backtest_eligible"] = True
    path = _write(tmp_path, art, "industry_history_asof.json")
    code, out, err = _run(capsys, "--artifact", str(path), "--year", "2024", "--json")
    assert code == 2
    assert isc.TRUST_BANNER in err
    payload = json.loads(out)
    assert payload["exit_code"] == 2 and payload["schema_version"] == "industry_screen_error_v1"
    assert "backtest_eligible" in payload["error"] and "不可回测" in payload["error"]


def test_build_definition_modes_asof_and_latest() -> None:
    base = json.loads(isc.L_DEFINITION_TEMPLATE.read_text(encoding="utf-8"))
    common = dict(
        target_year=2024, as_of=date(2025, 5, 6), taxonomy="capco_association",
        level="L1", lookback_years=5, hurdle=0.10, hurdle_basis="after_tax",
    )
    a = isc._build_definition(base, membership="asof", **common)
    l_def = isc._build_definition(base, membership="latest", **common)
    assert a["panel"]["mode"] == "A" and l_def["panel"]["mode"] == "L"
    assert a["panel"]["as_of"] == "2025-05-06" and a["market"]["taxonomy"] == "capco_association"
    assert a["name"].endswith("_A_asof_uncertified_approx")
    assert a["name"] == "industry_history_2024_capco_association_2025-05-06_A_asof_uncertified_approx"
    assert l_def["name"].endswith("_L_research_approx")
    a_purpose = a["research"]["panel_purpose"]
    for needle in (
        "A as-of uncertified approximation", "dynamic as-of industry membership",
        "available_at <= as_of cutoff", "certified=False", "l_descriptive original-first",
        "allow_latest=True", "cutoff=as_of 15:00", "not_mapped derived ledger",
        "cutoff-filtered", "NON_PIT",
        "NOT PIT certified", "NOT backtest eligible", "NOT alpha", "NOT investment advice",
    ):
        assert needle in a_purpose, needle
    assert "latest-restated" not in a_purpose and "t1_candidate_compat" not in a_purpose
    for needle in (
        "A as-of uncertified dynamic membership", "certified=False", "available_at proxy",
        "l_descriptive original-first", "cutoff", "not_mapped derived ledger", "cutoff-filtered",
        "NOT PIT certified", "NOT backtest eligible", "NOT alpha",
    ):
        assert needle in a["panel_note"], needle
    assert "latest-restated" not in a["panel_note"]
    assert "latest-restated" in l_def["research"]["panel_purpose"]
    assert "L latest-restated labels" in l_def["panel_note"]
    # base 不被原地修改
    assert base["panel"]["mode"] == "L" and base["panel"]["as_of"] == "2025-05-06"
    with pytest.raises(isc.ScreenError):
        isc._build_definition(base, membership="bogus", **common)


class _FakeSecurity:
    def __init__(self, code: str, listed: bool = True) -> None:
        self.stock_code = code
        self._listed = listed

    def is_listed_as_of(self, day: Any) -> bool:
        return self._listed


class _FakeIndustryData:
    """按 available_at<=cutoff / allow_latest 选择标签的最小 fake data（镜像 industry_as_of 契约）。"""

    def __init__(self, labels: dict[str, list[Any]]) -> None:
        self.labels = labels
        self.calls: list[dict[str, Any]] = []

    def securities(self) -> list[_FakeSecurity]:
        return [_FakeSecurity(code) for code in self.labels]

    def industry_as_of(
        self, stock_code: str, cutoff: Any, *, taxonomy: str, level: str = "L1",
        certified_only: bool = False, allow_latest: bool = False,
    ) -> Any:
        self.calls.append({
            "code": stock_code, "cutoff": cutoff, "taxonomy": taxonomy, "level": level,
            "certified_only": certified_only, "allow_latest": allow_latest,
        })
        obs = self.labels[stock_code]
        if allow_latest:
            candidates = list(obs)
        else:
            if cutoff is None:
                return None
            candidates = [o for o in obs if o.available_at <= cutoff]
        if not candidates:
            return None
        return max(candidates, key=lambda o: (o.report_date, o.available_at))


def _obs(report_date: date, available_at: datetime, label: str) -> Any:
    return SimpleNamespace(
        report_date=report_date, available_at=available_at, availability_basis="statutory_deadline_only",
        certified=False, pit_verified=False, label=label,
    )


def _label_fake_data() -> _FakeIndustryData:
    labels = {
        # S1：2021-12-31 标签可用（2022-04-30），2023-12-31 标签在未来（2024-04-30 才可见）
        "S1": [
            _obs(date(2020, 12, 31), datetime(2021, 4, 30, 8, 0), "C"),
            _obs(date(2021, 12, 31), datetime(2022, 4, 30, 8, 0), "K"),
            _obs(date(2023, 12, 31), datetime(2024, 4, 30, 8, 0), "I"),
        ],
        # S2：只有未来标签（2024-04-30 才能可见）→ as-of 2022-05-06 无可用标签
        "S2": [_obs(date(2023, 12, 31), datetime(2024, 4, 30, 8, 0), "I")],
        # S3：available_at 恰好等于 as-of 15:00 cutoff → 边界应包含（<=）
        "S3": [_obs(date(2021, 12, 31), datetime(2022, 5, 6, 15, 0), "C")],
    }
    return _FakeIndustryData(labels)


def test_label_profile_asof_selects_only_available_labels_and_excludes_future() -> None:
    data = _label_fake_data()
    profile = isc._label_profile(
        data, as_of=date(2022, 5, 6), taxonomy="csrc_2012", level="L1", membership="asof"
    )
    cutoff = datetime(2022, 5, 6, 15, 0)
    assert len(data.calls) == 3
    assert all(
        call["cutoff"] == cutoff and call["allow_latest"] is False
        and call["certified_only"] is False and call["taxonomy"] == "csrc_2012"
        for call in data.calls
    )
    assert profile["n_listed_asof"] == 3
    assert profile["n_with_label"] == 2 and profile["n_unknown"] == 1
    # S1 必须选 2021-12-31（可用），绝不能选 2023-12-31（available_at 2024-04-30 > cutoff）
    assert profile["report_date_counts"] == {"2021-12-31": 2}
    assert "2023-12-31" not in profile["report_date_counts"]
    assert profile["available_at_max"] == "2022-05-06T15:00:00"
    assert profile["certified_true_count"] == 0 and profile["pit_verified_true_count"] == 0
    assert "A as-of uncertified" in profile["selection"]
    assert "available_at <= as_of 15:00 cutoff" in profile["selection"]
    assert "allow_latest=False" in profile["selection"]
    assert "NOT PIT certified" in profile["selection"]
    assert "latest-restated" not in profile["selection"]


def test_label_profile_latest_keeps_old_latest_restated_behavior() -> None:
    data = _label_fake_data()
    profile = isc._label_profile(
        data, as_of=date(2022, 5, 6), taxonomy="csrc_2012", level="L1", membership="latest"
    )
    assert len(data.calls) == 3
    assert all(
        call["cutoff"] is None and call["allow_latest"] is True and call["certified_only"] is False
        for call in data.calls
    )
    assert profile["n_listed_asof"] == 3 and profile["n_with_label"] == 3 and profile["n_unknown"] == 0
    # L 无视 cutoff 取全库最新：S1/S2 均取 2023-12-31；这正是 A 要避免的未来回填
    assert profile["report_date_counts"] == {"2021-12-31": 1, "2023-12-31": 2}
    assert profile["available_at_max"] == "2024-04-30T08:00:00"
    assert profile["selection"].startswith("L latest-restated")
    assert "NOT as-of historical membership" in profile["selection"]


def test_membership_defaults_artifact_paths() -> None:
    assert isc.DEFAULT_ARTIFACT == isc.ASOF_ARTIFACT
    assert isc.DEFAULT_ARTIFACT.name == "industry_history_asof.json"
    assert "2026-12-29-full-completion" in str(isc.DEFAULT_ARTIFACT)
    assert isc.L_ARTIFACT.name == "industry_history.json"
    assert "2026-12-18-backtest-delivery" in str(isc.L_ARTIFACT)
    assert isc.DEFAULT_ARTIFACT != isc.L_ARTIFACT
    assert isc._default_artifact_for("asof") == isc.DEFAULT_ARTIFACT
    assert isc._default_artifact_for("latest") == isc.L_ARTIFACT
    assert isc._panel_mode_for_membership("asof") == "A"
    assert isc._panel_mode_for_membership("latest") == "L"
    assert isc.validate_artifact(_asof_artifact())["scope"]["mode"] == "A"


def test_asof_artifact_cli_carries_trust_banner_and_a_mode_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _asof_artifact(), "industry_history_asof.json")
    commands = [
        [], ["--year", "2024"], ["--as-of", "2025-05-06"],
        ["--metric", "roic_nopat_median", "--min", "0.10", "--year", "2024"],
        ["--metric", "roic_nopat_median", "--min", "0.10", "--year", "2024", "--top", "3"],
        ["--industry", "C"], ["--industry", "C", "--metric", "roic_nopat_median"],
        ["--list-metrics"], ["--list-years"],
    ]
    for args in commands:
        code, out, err = _run(capsys, "--artifact", str(path), *args)
        assert code == 0, (args, err)
        assert isc.TRUST_BANNER in out, args
        assert "非官方认证" in out and "不构成 alpha" in out, args
        assert "backtest_eligible=false" in out, args

    code, out, err = _run(capsys, "--artifact", str(path), "--year", "2024")
    assert code == 0 and "mode=A as-of 未认证近似" in out
    assert "行业标签(A as-of 未认证近似" in out
    assert "mode=L latest-restated" not in out
    assert "A mode as-of dynamic membership; NOT PIT certified" in out

    code, out, err = _run(capsys, "--artifact", str(path))
    assert code == 0
    assert "【taxonomy 切换与标签口径（A as-of 未认证近似" in out
    assert "逐期 as-of 动态选择" in out and "不是 latest-restated 回填" in out
    assert "【taxonomy 切换与标签口径（L latest-restated" not in out

    for args in (["--industry", "C"], ["--industry", "C", "--metric", "roic_nopat_median"]):
        code, out, err = _run(capsys, "--artifact", str(path), *args)
        assert code == 0, (args, err)
        assert "A 模式逐期 as-of 未认证近似" in out
        assert "非 PIT 认证，不可回测" in out

    code, overview, err = _json_out(capsys, "--artifact", str(path))
    assert code == 0 and overview["panel_mode"] == "A"
    assert [y["mode"] for y in overview["years"]] == ["A", "A"]
    assert overview["trust"]["backtest_eligible"] is False
    assert "dynamic_asof_industry_membership" not in {
        item["metric"] for item in overview["not_covered"]
    }
    assert any("A 模式 = as-of 未认证近似" in text for text in overview["limitations"])
    assert any("CSMAR Indcd" in text and "滞后" in text for text in overview["limitations"])
    assert any("不得进入回测" in text for text in overview["limitations"])

    code, payload, err = _json_out(capsys, "--artifact", str(path), "--year", "2024")
    assert code == 0 and payload["panel_mode"] == "A"
    assert payload["year_meta"]["mode"] == "A"
    assert payload["year_meta"]["verdict"] == "PARTIAL"
    assert payload["year_meta"]["reason_codes"] == [
        "asof_uncertified_approximation", "backtest_eligible=false",
    ]
    assert payload["label_profile"]["selection"].startswith("A as-of uncertified")
    assert payload["trust_banner"] == isc.TRUST_BANNER


def test_membership_cli_validation_and_build_guard_before_data_load(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_path = tmp_path / "should_not_exist.json"
    # 非法 --membership：argparse choices 直接拒绝（带信任横幅），在加载数据前失败
    for args in (
        ["--membership", "bogus"],
        ["--build", "--membership", "bogus", "--output", str(out_path)],
    ):
        with pytest.raises(SystemExit) as exc:
            isc.main(args)
        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert isc.TRUST_BANNER in captured.err and "invalid choice" in captured.err
    assert not out_path.exists()

    # --membership 只能用于 --build（asof 是默认值；显式 latest 走查询应报错）
    path = _write(tmp_path, _artifact())
    code, out, err = _run(capsys, "--artifact", str(path), "--membership", "latest")
    assert code == 2 and "--membership 仅用于 --build" in err
    assert isc.TRUST_BANNER in err

    # --build 与查询参数混用仍被拒绝（带 membership 也不放行）
    code, out, err = _run(capsys, "--build", "--membership", "asof", "--year", "2024")
    assert code == 2 and "不能与查询/筛选参数混用" in err

    # build_history 直接调用：membership 校验先于数据加载/写文件
    with pytest.raises(isc.ScreenError) as exc_info:
        isc.build_history(
            membership="bogus", db_path=tmp_path / "nope.duckdb", output=out_path,
            years=[2024], verbose=False,
        )
    assert "--membership" in str(exc_info.value)
    assert not out_path.exists()


# ── 真实 A artifact（存在时；可选校验）─────────────────────────────────────


def test_real_asof_artifact_schema_guard_and_default_cli_if_present(
    capsys: pytest.CaptureFixture[str],
) -> None:
    if not REAL_ASOF_ARTIFACT.is_file():
        pytest.skip("真实 industry_history_asof.json 尚未构建（Lead 全量 build 落盘后再校验）")
    art = isc.load_artifact(REAL_ASOF_ARTIFACT)
    assert art["schema_version"] == "industry_history_v1"
    assert art["scope"]["mode"] == "A"
    assert all(y["mode"] == "A" and y["backtest_eligible"] is False for y in art["years"].values())
    assert all(r["mode"] == "A" for y in art["years"].values() for r in y["industries"])
    assert "dynamic_asof_industry_membership" not in {
        item["metric"] for item in (art.get("not_covered") or [])
    }
    assert any("CSMAR Indcd" in text for text in art.get("limitations") or [])
    prov = art["provenance"]
    guard = prov["engine"]["guard"]
    assert "l_descriptive" in guard["policy"] and "cutoff" in guard["policy"]
    assert "not_mapped derived ledger" in guard["policy"] and "cutoff-filtered" in guard["policy"]
    assert "allow_latest=True" in guard["path"] and "cutoff = as_of 15:00 still enforced" in guard["path"]
    assert "annual_l_latest_allowed" in guard["path"]
    assert "not_mapped derived ledger" in prov["engine"]["annual_metric_value_policy"]
    assert "cutoff" in prov["engine"]["annual_metric_value_policy"]
    assert prov["engine"]["panel_mode"].startswith("A")
    assert "l_descriptive original-first" in prov["engine"]["panel_mode"]
    assert "not_mapped derived ledger cutoff-filtered" in prov["engine"]["panel_mode"]
    assert prov["taxonomy_basis"]["membership"] == "asof"
    assert prov["membership"]["panel_mode"] == "A"
    assert "latest_restated_used=false" in prov["engine"]["mode"]
    assert any("not_mapped 派生账本" in text or "not_mapped" in text for text in art["limitations"])
    # 默认入口（不给 --artifact）读取 A 默认路径
    code, payload, err = _json_out(capsys, "--year", "2024")
    assert code == 0, err
    assert payload["panel_mode"] == "A" and payload["year_meta"]["mode"] == "A"
    assert payload["trust_banner"] == isc.TRUST_BANNER
    assert payload["trust"]["backtest_eligible"] is False
