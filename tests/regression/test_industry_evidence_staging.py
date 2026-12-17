"""行业 capco 年报公告证据 PIT staging 回归（task-41，2026-12-18）。

覆盖：
1. CSMAR 1990–2014：只取 `original_period_end` + timing_certified + 公告日非空；比较层剔除；
   多字段取最早可见原件；冲突/并列留痕；evidence_ref 含 observation_key/source_file/row_no。
2. Alpha 2015+：只取 annual_report + usable + announcement_id 非空；express/forecast/quarterly
   剔除；优先 first_observed、再取最早 available_at/公告日/最小 announcement_id；冲突留痕。
3. 2014/2015 分界：2014-12-31 用 CSMAR、2015-12-31 用 Alpha；越界证据被过滤。
4. max 时点：available_at=max(statutory_deadline, actual_announcement_at)；证据不足 →
   certified=False、statutory_deadline_only、coverage_gap 分类；非年报不得借年报证据。
5. 旧列全保留、行数不减、certified 合同满足引擎 pit_verified 必要条件；summary 按年/分界/样本。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "build_industry_evidence_staging.py"
_SPEC = importlib.util.spec_from_file_location("build_industry_evidence_staging", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
_mod = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _mod
_SPEC.loader.exec_module(_mod)
ev = _mod


def _industry_row(
    code: str,
    report_date: str,
    *,
    statutory: str,
    level2: str = "J66",
    level2_name: str = "货币金融服务",
    level1: str = "J",
    level1_name: str = "金融业",
    disclosure_source: str = "periodic_report",
    legacy: str | None = None,
) -> dict:
    return {
        "stock_code": code,
        "report_date": report_date,
        "taxonomy": "capco_association",
        "taxonomy_version": "capco_association_v1",
        "level1_code": level1,
        "level1_name": level1_name,
        "level2_code": level2,
        "level2_name": level2_name,
        "legacy_indcd": legacy,
        "legacy_indcd_name": "货币金融服务" if legacy else None,
        "legacy_same_code": (legacy == level2) if legacy else None,
        "in_new_scope": report_date >= "2023-06-30",
        "disclosure_source": disclosure_source,
        "available_at": statutory,
        "availability_basis": "statutory_report_deadline",
        "source": "csmar_fi_t1",
    }


def _csmar_row(
    code: str,
    report_date: str,
    *,
    announcement_date: str,
    available_at: str,
    key: str,
    row_kind: str = "original_period_end",
    timing_certified: bool = True,
    source_file: str = "FS_Comins.dta",
    source_row_no: int = 1,
) -> dict:
    return {
        "stock_code": code,
        "report_date": report_date,
        "row_kind": row_kind,
        "timing_certified": timing_certified,
        "announcement_date": announcement_date,
        "available_at": available_at,
        "observation_key": key,
        "source_file": source_file,
        "source_row_no": source_row_no,
        "announcement_source": "far_finidx_annodt",
        "source": "csmar_c17_long_history",
        "timing_status": "ok",
    }


def _alpha_row(
    code: str,
    report_date: str,
    *,
    announcement_id: str,
    announcement_date: str,
    available_at: str,
    key: str,
    observation_kind: str = "annual_report",
    usable: bool = True,
    revision_kind: str = "first_observed",
    quarantine: bool = False,
    source_row_no: int = 1,
) -> dict:
    return {
        "stock_code": code,
        "report_date": report_date,
        "observation_kind": observation_kind,
        "usable_pit_candidate": usable,
        "announcement_id": announcement_id,
        "announcement_date": announcement_date,
        "available_at": available_at,
        "observation_key": key,
        "revision_kind": revision_kind,
        "first_disclosure_status": "original_confirmed",
        "source": "alphapilot",
        "source_file": "financials/cn/2020.parquet",
        "source_row_no": source_row_no,
        "quarantine": quarantine,
        "ambiguous_same_day": False,
    }


def _csmar_df(*rows: dict) -> pd.DataFrame:
    return pd.DataFrame(list(rows), columns=list(ev.CSMAR_EVIDENCE_COLUMNS))


def _alpha_df(*rows: dict) -> pd.DataFrame:
    return pd.DataFrame(list(rows), columns=list(ev.ALPHA_EVIDENCE_COLUMNS))


def _attach(industry_rows: list[dict], csmar_rows: list[dict], alpha_rows: list[dict]) -> pd.DataFrame:
    return ev.attach_industry_evidence(
        pd.DataFrame(industry_rows),
        ev.select_csmar_evidence(_csmar_df(*csmar_rows))[0],
        ev.select_alpha_evidence(_alpha_df(*alpha_rows))[0],
    )


# ─── 1. CSMAR 证据筛选 ─────────────────────────────────────────────


def test_csmar_evidence_prefers_earliest_original_and_skips_non_original() -> None:
    rows = [
        _csmar_row("000001", "2013-12-31", announcement_date="2014-04-01", available_at="2014-04-02",
                   key="cmp-early", row_kind="comparative_opening"),
        _csmar_row("000001", "2013-12-31", announcement_date="2014-04-20", available_at="2014-04-21",
                   key="uncert", timing_certified=False),
        _csmar_row("000001", "2013-12-31", announcement_date="2014-04-30", available_at="2014-05-06",
                   key="co_a", source_file="FS_Comins.dta", source_row_no=11),
        _csmar_row("000001", "2013-12-31", announcement_date="2014-04-30", available_at="2014-05-06",
                   key="co_b", source_file="FS_Combas.dta", source_row_no=22),
        _csmar_row("000001", "2015-12-31", announcement_date="2016-03-20", available_at="2016-03-21", key="y2015"),
    ]
    selected, stats = ev.select_csmar_evidence(_csmar_df(*rows))
    assert len(selected) == 1
    row = selected.iloc[0]
    assert str(row["report_date"])[:10] == "2013-12-31"
    assert str(row["ev_available_at"])[:10] == "2014-05-06"
    assert row["ev_kind"] == ev.EVIDENCE_KIND_CSMAR
    assert row["ev_domain"] == "csmar_1990_2014"
    # 同可见日/公告日时按 source_file/row_no 确定性取首（FS_Combas < FS_Comins）。
    assert row["ev_observation_key"] == "co_b"
    assert row["ev_source_file"] == "FS_Combas.dta" and row["ev_source_row_no"] == 22
    assert row["ev_candidates"] == 2
    assert not bool(row["ev_conflict"])
    assert stats["input_rows"] == 5
    assert stats["candidate_rows"] == 2
    assert stats["groups"] == 1
    assert stats["conflict_groups"] == 0
    assert stats["selected_rows"] == 1
    assert stats["unmatched_year_gt_2014_rows"] == 2  # uncertified + 2015 越界


def test_csmar_evidence_conflict_and_ref_format() -> None:
    rows = [
        _csmar_row("600519", "2013-12-31", announcement_date="2014-03-25", available_at="2014-03-26",
                   key="late", source_file="FS_Combas.dta", source_row_no=7),
        _csmar_row("600519", "2013-12-31", announcement_date="2014-03-20", available_at="2014-03-21",
                   key="early", source_file="FS_Comins.dta", source_row_no=3),
    ]
    selected, stats = ev.select_csmar_evidence(_csmar_df(*rows))
    row = selected.iloc[0]
    assert row["ev_observation_key"] == "early"
    assert str(row["ev_available_at"])[:10] == "2014-03-21"
    assert bool(row["ev_conflict"]) is True
    assert stats["conflict_groups"] == 1
    out = _attach([_industry_row("600519", "2013-12-31", statutory="2014-04-30")], list(rows), [])
    assert len(out) == 1
    ref = out.iloc[0]["announcement_evidence_ref"]
    assert ref == "csmar:early|file:FS_Comins.dta|row:3"


# ─── 2. Alpha 证据筛选 ─────────────────────────────────────────────


def test_alpha_prefers_first_observed_and_excludes_express_forecast_quarterly() -> None:
    rows = [
        _alpha_row("600519", "2020-12-31", announcement_id="E1", announcement_date="2021-02-01",
                   available_at="2021-02-02", key="e1", observation_kind="express_report"),
        _alpha_row("600519", "2020-12-31", announcement_id="F1", announcement_date="2021-01-10",
                   available_at="2021-01-11", key="f1", observation_kind="forecast"),
        _alpha_row("600519", "2020-12-31", announcement_id="Q1", announcement_date="2020-10-20",
                   available_at="2020-10-21", key="q1", observation_kind="quarterly_report"),
        _alpha_row("600519", "2020-12-31", announcement_id="X1", announcement_date="2021-03-01",
                   available_at="2021-03-02", key="x1", usable=False),
        _alpha_row("600519", "2020-12-31", announcement_id="X2", announcement_date="2021-03-01",
                   available_at="2021-03-02", key="x2", quarantine=True),
        # 合成反例：later_observed 更早可见，仍优先 first_observed
        _alpha_row("600519", "2020-12-31", announcement_id="L1", announcement_date="2021-03-01",
                   available_at="2021-03-02", key="l1", revision_kind="later_observed"),
        _alpha_row("600519", "2020-12-31", announcement_id="A2", announcement_date="2021-04-01",
                   available_at="2021-04-02", key="a2", revision_kind="first_observed"),
        _alpha_row("600519", "2020-12-31", announcement_id="A1", announcement_date="2021-04-01",
                   available_at="2021-04-02", key="a1", revision_kind="first_observed"),
        _alpha_row("600519", "2020-12-31", announcement_id="A3", announcement_date="2021-04-20",
                   available_at="2021-04-21", key="a3", revision_kind="first_observed"),
    ]
    selected, stats = ev.select_alpha_evidence(_alpha_df(*rows))
    assert len(selected) == 1
    row = selected.iloc[0]
    assert row["ev_announcement_id"] == "A1"  # 最早 available_at + 最小 announcement_id
    assert str(row["ev_available_at"])[:10] == "2021-04-02"
    assert row["ev_revision_kind"] == "first_observed"
    assert bool(row["ev_conflict"]) is True
    assert row["ev_earliest_ties"] == 2
    assert stats["excluded_other_kinds_rows"] == 3
    assert stats["candidate_rows"] == 4  # L1 + A1/A2/A3
    assert stats["groups_preferring_first_observed"] == 1
    assert stats["conflict_groups"] == 1
    assert stats["earliest_tie_groups"] == 1


def test_alpha_falls_back_to_later_observed_when_no_first_observed() -> None:
    rows = [
        _alpha_row("000333", "2021-12-31", announcement_id="B2", announcement_date="2022-03-20",
                   available_at="2022-03-21", key="b2", revision_kind="later_observed"),
        _alpha_row("000333", "2021-12-31", announcement_id="B1", announcement_date="2022-03-10",
                   available_at="2022-03-11", key="b1", revision_kind="later_observed"),
    ]
    selected, stats = ev.select_alpha_evidence(_alpha_df(*rows))
    row = selected.iloc[0]
    assert row["ev_announcement_id"] == "B1"
    assert row["ev_revision_kind"] == "later_observed"
    assert stats["groups_preferring_first_observed"] == 0
    assert stats["groups_fallback_later_observed"] == 1


# ─── 3. 分界 / max 时点 / 缺失 / 非年报 ─────────────────────────────


def test_boundary_2014_uses_csmar_and_2015_uses_alpha() -> None:
    industry = [
        _industry_row("000001", "2014-12-31", statutory="2015-04-30"),
        _industry_row("000001", "2015-12-31", statutory="2016-04-30"),
    ]
    csmar = [
        _csmar_row("000001", "2014-12-31", announcement_date="2015-03-20", available_at="2015-03-23", key="c2014"),
        _csmar_row("000001", "2015-12-31", announcement_date="2016-01-10", available_at="2016-01-11", key="c2015_bad"),
    ]
    alpha = [
        _alpha_row("000001", "2014-12-31", announcement_id="X2014", announcement_date="2015-01-10",
                   available_at="2015-01-12", key="a2014_bad"),
        _alpha_row("000001", "2015-12-31", announcement_id="121", announcement_date="2016-03-25",
                   available_at="2016-03-28", key="a2015"),
    ]
    out = _attach(industry, csmar, alpha).set_index("report_date")
    row2014 = out.loc[pd.Timestamp("2014-12-31")]
    row2015 = out.loc[pd.Timestamp("2015-12-31")]
    assert row2014["evidence_kind"] == ev.EVIDENCE_KIND_CSMAR
    assert row2014["evidence_domain"] == "csmar_1990_2014"
    assert row2014["announcement_evidence_ref"] == "csmar:c2014|file:FS_Comins.dta|row:1"
    assert row2015["evidence_kind"] == ev.EVIDENCE_KIND_ALPHA
    assert row2015["evidence_domain"] == "alpha_2015_2025"
    assert row2015["announcement_id"] == "121"
    assert row2015["announcement_evidence_ref"] == "alphapilot:121:a2015"


def test_max_statutory_and_announcement_and_missing_rows() -> None:
    industry = [
        _industry_row("000001", "2020-12-31", statutory="2021-04-30"),
        _industry_row("600519", "2021-12-31", statutory="2022-04-30"),
        _industry_row("000333", "2022-12-31", statutory="2023-04-30"),
        _industry_row("000333", "2022-03-31", statutory="2022-04-30"),
    ]
    alpha = [
        _alpha_row("000001", "2020-12-31", announcement_id="A1", announcement_date="2021-05-05",
                   available_at="2021-05-06", key="k1"),
        _alpha_row("600519", "2021-12-31", announcement_id="A2", announcement_date="2022-03-30",
                   available_at="2022-03-31", key="k2"),
    ]
    out = _attach(industry, [], alpha).set_index(["stock_code", "report_date"])
    late = out.loc[("000001", pd.Timestamp("2020-12-31"))]
    early = out.loc[("600519", pd.Timestamp("2021-12-31"))]
    missing = out.loc[("000333", pd.Timestamp("2022-12-31"))]
    nonannual = out.loc[("000333", pd.Timestamp("2022-03-31"))]

    # 迟披露：actual 晚于法定截止日 → available_at=actual
    assert str(late["statutory_deadline"])[:10] == "2021-04-30"
    assert str(late["actual_announcement_at"])[:10] == "2021-05-06"
    assert str(late["available_at"])[:10] == "2021-05-06"
    assert late["availability_basis"] == ev.BASIS_MAX
    assert bool(late["certified"]) is True
    assert late["evidence_status"] == ev.STATUS_MATCHED
    assert late["coverage_gap"] is None or pd.isna(late["coverage_gap"])
    # 早披露：取 max → 法定截止日
    assert str(early["actual_announcement_at"])[:10] == "2022-03-31"
    assert str(early["available_at"])[:10] == "2022-04-30"
    assert early["availability_basis"] == ev.BASIS_MAX
    assert bool(early["certified"]) is True
    # 证据缺口
    assert bool(missing["certified"]) is False
    assert missing["availability_basis"] == ev.BASIS_STATUTORY
    assert missing["evidence_status"] == ev.STATUS_MISSING
    assert pd.isna(missing["actual_announcement_at"])
    assert missing["announcement_evidence_ref"] is None or pd.isna(missing["announcement_evidence_ref"])
    assert str(missing["available_at"])[:10] == "2023-04-30"
    assert missing["coverage_gap"] == "alpha_usable_annual_report_evidence_missing"
    assert missing["certification_stage"] == "not_certified"
    # 非年报：不得借年报证据；gap 标 non_annual
    assert bool(nonannual["certified"]) is False
    assert nonannual["availability_basis"] == ev.BASIS_STATUTORY
    assert nonannual["evidence_status"] == ev.STATUS_MISSING
    assert pd.isna(nonannual["actual_announcement_at"])
    assert nonannual["coverage_gap"] == "non_annual_period_statutory_only"
    assert nonannual["evidence_kind"] == "none"


def test_missing_csmar_evidence_gap_label() -> None:
    industry = [_industry_row("600519", "2012-12-31", statutory="2013-04-30")]
    out = _attach(industry, [], [])
    row = out.iloc[0]
    assert bool(row["certified"]) is False
    assert row["coverage_gap"] == "csmar_original_annual_announcement_evidence_missing"
    assert row["evidence_domain"] == "csmar_1990_2014"
    assert row["availability_basis"] == ev.BASIS_STATUTORY


# ─── 4. 旧列兼容、行不丢、certified 合同、summary ───────────────────


def test_old_columns_preserved_and_certified_contract() -> None:
    industry = [
        _industry_row("000001", "2020-12-31", statutory="2021-04-30", legacy="J66"),
        _industry_row("600519", "2013-12-31", statutory="2014-04-30", level2="C15",
                      level2_name="酒、饮料和精制茶制造业", legacy="C15"),
        _industry_row("600519", "2015-12-31", statutory="2016-04-30", level2="C15", level2_name="酒、饮料和精制茶制造业"),
    ]
    csmar = [_csmar_row("600519", "2013-12-31", announcement_date="2014-03-25", available_at="2014-03-26", key="k13")]
    alpha = [
        _alpha_row("000001", "2020-12-31", announcement_id="A1", announcement_date="2021-02-02",
                   available_at="2021-02-03", key="a1"),
        _alpha_row("600519", "2015-12-31", announcement_id="A2", announcement_date="2016-03-25",
                   available_at="2016-03-28", key="a2"),
    ]
    out = _attach(industry, csmar, alpha)
    assert len(out) == len(industry)
    for col in ev.OLD_INDUSTRY_COLUMNS:
        assert col in out.columns, col
    for col in ("statutory_deadline", "actual_announcement_at", "announcement_evidence_ref",
                "availability_basis", "certified", "evidence_status", "evidence_kind",
                "evidence_confidence", "evidence_source", "coverage_gap", "certification_stage"):
        assert col in out.columns, col
    assert out["certified"].dtype == bool
    certified = out[out["certified"]]
    assert len(certified) == 3
    for _, row in certified.iterrows():
        assert row["availability_basis"] == ev.BASIS_MAX
        assert pd.notna(row["statutory_deadline"]) and pd.notna(row["actual_announcement_at"])
        assert str(row["announcement_evidence_ref"]).strip()
        assert row["available_at"] >= row["actual_announcement_at"]
        assert row["available_at"].date() >= row["statutory_deadline"].date()
        assert row["certification_stage"] == ev.CERTIFICATION_STAGE
        assert row["coverage_gap"] is None or pd.isna(row["coverage_gap"])
    assert (out.loc[~out["certified"], "availability_basis"] == ev.BASIS_STATUTORY).all()
    assert set(out["source"]) == {"csmar_fi_t1"}
    assert set(out["taxonomy"]) == {"capco_association"}
    assert out["report_date"].dtype == "datetime64[ns]"
    assert out["available_at"].dtype == "datetime64[ns]"


def _sample_industry_rows() -> tuple[list[dict], list[dict], list[dict]]:
    industry: list[dict] = []
    alpha: list[dict] = []
    for code in ("600519", "000001", "000333"):
        for year in range(2020, 2025):
            rd = f"{year}-12-31"
            industry.append(_industry_row(code, rd, statutory=f"{year + 1}-04-30"))
            alpha.append(_alpha_row(code, rd, announcement_id=f"{code}{year}", announcement_date=f"{year + 1}-03-20",
                                    available_at=f"{year + 1}-03-23", key=f"{code}-{year}"))
    industry.append(_industry_row("000001", "2014-12-31", statutory="2015-04-30"))
    industry.append(_industry_row("000001", "2015-12-31", statutory="2016-04-30"))
    industry.append(_industry_row("000001", "2024-03-31", statutory="2024-04-30"))
    csmar = [_csmar_row("000001", "2014-12-31", announcement_date="2015-03-20", available_at="2015-03-23", key="c14")]
    return industry, csmar, alpha


def test_summary_by_year_splits_samples_and_conflicts() -> None:
    industry, csmar, alpha = _sample_industry_rows()
    out = _attach(industry, csmar, alpha)
    _, csmar_stats = ev.select_csmar_evidence(_csmar_df(*csmar))
    _, alpha_stats = ev.select_alpha_evidence(_alpha_df(*alpha))
    summary = ev.summarize_evidence(out, selection_stats={"csmar": csmar_stats, "alpha": alpha_stats}, input_info={"test": True})
    by_year = {row["year"]: row for row in summary["by_year"]}
    assert sorted(by_year) == list(range(1990, 2026))
    assert by_year[2014]["annual_rows"] == 1 and by_year[2014]["evidence_rows"] == 1
    assert by_year[2015]["annual_rows"] == 1 and by_year[2015]["evidence_rows"] == 0
    assert by_year[2025]["annual_rows"] == 0 and by_year[2025]["all_rows"] == 0
    assert by_year[2024]["annual_rows"] == 3 and by_year[2024]["evidence_rows"] == 3
    assert by_year[2024]["non_annual_rows"] == 1

    totals = summary["totals"]
    # 3 股 × 2020–2024（15 行年报）+ 2014 年报 + 2015 年报 = 17 年报；2024Q1 为非年报 1 行。
    assert totals["annual_rows"] == 17
    assert totals["certified_rows"] == 16  # 15 + 2014；2015 缺证据
    assert totals["missing_annual_rows"] == 1
    assert totals["non_annual_rows"] == 1
    assert totals["statutory_only_rows"] == 2
    assert summary["splits"]["pre_2015_1990_2014"]["annual_rows"] == 1
    assert summary["splits"]["pre_2015_1990_2014"]["evidence_rows"] == 1
    assert summary["splits"]["post_2015_2015_2025"]["annual_rows"] == 16
    assert summary["splits"]["post_2015_2015_2025"]["evidence_rows"] == 15

    samples = summary["samples_600519_000001_000333_2020_2024"]
    assert len(samples) == 15
    assert {row["stock_code"] for row in samples} == {"600519", "000001", "000333"}
    first = next(row for row in samples if row["stock_code"] == "000001" and row["report_date"] == "2020-12-31")
    assert first["certified"] is True
    assert first["statutory_deadline"] == "2021-04-30"
    assert first["actual_announcement_at"] == "2021-03-23"
    assert first["available_at"] == "2021-04-30"
    assert first["availability_basis"] == ev.BASIS_MAX
    assert first["announcement_evidence_ref"] == "alphapilot:0000012020:000001-2020"
    assert summary["coverage_gap_counts"].get("alpha_usable_annual_report_evidence_missing") == 1
    assert summary["coverage_gap_counts"].get("non_annual_period_statutory_only") == 1
    assert summary["coverage_gap_counts"].get("none") == 16
    assert summary["certification"]["is_candidate_not_final"] is True
    assert summary["certification"]["independent_review_required"] is True


def test_engine_contract_like_validation_for_certified() -> None:
    industry, csmar, alpha = _sample_industry_rows()
    out = _attach(industry, csmar, alpha)
    # 模拟引擎 `IndustryObservation.pit_verified` 的必要条件（不导入 app，防跨模块依赖）
    whitelist = {"max_statutory_and_announcement", "actual_announcement_verified", "announcement_verified"}
    certified = out[out["certified"]]
    assert len(certified) > 0
    for _, row in certified.iterrows():
        assert row["availability_basis"] in whitelist
        assert pd.notna(row["statutory_deadline"])
        assert pd.notna(row["actual_announcement_at"])
        assert isinstance(row["announcement_evidence_ref"], str) and row["announcement_evidence_ref"]
        assert row["available_at"] >= row["actual_announcement_at"]
        assert row["available_at"].date() >= row["statutory_deadline"].date()
    # 越界域证据不会让行 certified：给 2015 年行 CSMAR 证据（select 过滤 → 无证据）
    bad_out = ev.attach_industry_evidence(
        pd.DataFrame([_industry_row("600519", "2015-12-31", statutory="2016-04-30")]),
        ev.select_csmar_evidence(_csmar_df(_csmar_row(
            "600519", "2015-12-31", announcement_date="2016-03-20", available_at="2016-03-21", key="bad")))[0],
        ev.select_alpha_evidence(pd.DataFrame(columns=list(ev.ALPHA_EVIDENCE_COLUMNS)))[0],
    )
    assert bool(bad_out.iloc[0]["certified"]) is False
    assert bad_out.iloc[0]["availability_basis"] == ev.BASIS_STATUTORY


def test_non_annual_never_borrows_annual_evidence() -> None:
    industry = [_industry_row("000001", "2020-03-31", statutory="2020-04-30")]
    alpha = [_alpha_row("000001", "2020-12-31", announcement_id="A", announcement_date="2021-02-02",
                        available_at="2021-02-03", key="k")]
    out = ev.attach_industry_evidence(
        pd.DataFrame(industry),
        ev.select_csmar_evidence(_csmar_df())[0],
        ev.select_alpha_evidence(_alpha_df(*alpha))[0],
    )
    row = out.iloc[0]
    assert bool(row["certified"]) is False
    assert row["coverage_gap"] == "non_annual_period_statutory_only"
    assert row["evidence_domain"] == ev.NO_DOMAIN
    assert str(row["available_at"])[:10] == "2020-04-30"
