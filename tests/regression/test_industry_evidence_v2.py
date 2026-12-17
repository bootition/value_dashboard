"""行业证据 v2 回归（task-43，2026-12-18）：拆轴 / 证据解耦 / 撤销报告代理认证。

覆盖：
1. 拆轴：<2023-06-30 用旧 industry_history csmar_indcd（csrc_2012；level1=Indnme 名称、
   level2=Indcd 代码；L1 由代码派生）；>=2023-06-30 用 capco_association；旧代码（000008
   C37）不被 retroactive capco H61 覆盖；capco<cutoff 行被丢弃。
2. 证据解耦：Alpha 原始 annual_report 公告记录（含 quarantine/usable=False）仍取日期；
   只认 original_confirmed / first_observed_earlier_than_frd 且非 later_observed、非
   period_end_floor_applied；later_comparative/后见/unknown/ambiguous 排除并记 ledger；
   000333 型 quarantine 仍得 evidence。
3. 时点/认证：actual_announcement_at=公告日（非下一交易日）；evidence_available_at 另列；
   available_at=max(statutory, 公告日)；全部 certified=False；证据行 basis=
   report_proxy_annual_visible（不在 P 白名单）；缺证据/非年报 statutory_deadline_only。
4. 引用/scope/quality/flags、summary（按年/轴/证据/认证=0）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "build_industry_evidence_v2.py"
_SPEC = importlib.util.spec_from_file_location("build_industry_evidence_v2", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
_v2 = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _v2
_SPEC.loader.exec_module(_v2)


def _old(code: str, report_date: str, name: str, indcd: str) -> dict:
    return {"stock_code": code, "effective_date": report_date, "level1": name, "level2": indcd, "source": "csmar_indcd"}


def _capco(code: str, report_date: str, level1_code: str, level1_name: str, level2_code: str, level2_name: str, statutory: str, **kw) -> dict:
    row = {
        "stock_code": code, "report_date": report_date, "level1_code": level1_code, "level1_name": level1_name,
        "level2_code": level2_code, "level2_name": level2_name, "legacy_indcd": None, "legacy_indcd_name": None,
        "legacy_same_code": None, "in_new_scope": True, "disclosure_source": "periodic_report",
        "available_at": statutory, "source": "csmar_fi_t1",
    }
    row.update(kw)
    return row


def _alpha(code: str, report_date: str, **kw) -> dict:
    row = {
        "stock_code": code, "report_date": report_date, "observation_kind": "annual_report",
        "usable_pit_candidate": True, "quarantine": False, "announcement_id": "A1",
        "announcement_date": report_date[:4] + "-03-20", "available_at": report_date[:4] + "-03-23",
        "observation_key": f"ao_{code}_{report_date[:4]}", "revision_kind": "first_observed",
        "first_disclosure_status": "original_confirmed", "period_end_floor_applied": False,
        "announced_before_frd": False, "source": "alphapilot", "source_file": "f.parquet", "source_row_no": 1,
    }
    row.update(kw)
    return row


def _alpha_df(*rows: dict) -> pd.DataFrame:
    return pd.DataFrame(list(rows), columns=list(_v2.ALPHA_INPUT_COLUMNS))


def _old_df(*rows: dict) -> pd.DataFrame:
    return pd.DataFrame(list(rows), columns=["stock_code", "effective_date", "level1", "level2", "source"])


def _capco_df(*rows: dict) -> pd.DataFrame:
    return pd.DataFrame(list(rows))


def _csmar_df(*rows: dict) -> pd.DataFrame:
    return pd.DataFrame(list(rows), columns=list(_v2.CSMAR_INPUT_COLUMNS))


def _csmar_row(code: str, report_date: str, **kw) -> dict:
    row = {
        "stock_code": code, "report_date": report_date, "row_kind": "original_period_end",
        "timing_certified": True, "announcement_date": report_date[:4] + "-03-20",
        "available_at": report_date[:4] + "-03-23", "observation_key": f"co_{code}_{report_date[:4]}",
        "source_file": "FS_Comins.dta", "source_row_no": 3, "announcement_source": "far_finidx_annodt",
    }
    row.update(kw)
    return row


# ─── 1. 拆轴 ───────────────────────────────────────────────────────


def test_axis_split_uses_old_csrc_before_cutoff_and_capco_after() -> None:
    old = _old_df(
        # 000008：旧表 2015-03-31 仍是住宿 H61，2015-06-30 起铁路 C37（真实历史）
        _old("000008", "2015-03-31", "住宿业", "H61"),
        _old("000008", "2015-06-30", "铁路、船舶、航空航天和其他运输设备制造业", "C37"),
        _old("000008", "2022-12-31", "铁路、船舶、航空航天和其他运输设备制造业", "C37"),
        _old("000001", "1990-12-31", "货币金融服务", "J66"),
        _old("000001", "2023-03-31", "货币金融服务", "J66"),
    )
    capco = _capco_df(
        # capco 旧轴（retro Indcd1）的 000008 是 H61：不得进入 v2
        _capco("000008", "2022-12-31", "H", "住宿业", "H61", "住宿业", "2023-04-30"),
        _capco("000008", "2023-06-30", "H", "住宿业", "H61", "住宿业", "2023-08-31"),
        _capco("000008", "2023-12-31", "C", "制造业", "C37", "铁路、船舶、航空航天和其他运输设备制造业", "2024-04-30"),
        _capco("000001", "2023-06-30", "J", "金融业", "J66", "货币金融服务", "2023-08-31"),
        _capco("000001", "2024-12-31", "J", "金融业", "J66", "货币金融服务", "2025-04-30"),
    )
    out, stats = _v2.assemble_industry_axis(old, capco)
    assert stats["csrc_axis_rows"] == 5
    assert stats["capco_axis_rows"] == 4  # 000008 2023-06-30/12-31 + 000001 2023-06-30/2024-12-31
    assert stats["duplicate_keys"] == 0 and stats["overlap_csrc_capco_keys"] == 0
    assert stats["boundary_check"] == {"csrc_has_2023_06_30_or_later": 0, "capco_has_before_2023_06_30": 0}

    # 000008 2015–2022 全是旧 csrc_2012 C37；2015-03 是当时 H61；2022 不是 capco H61
    g8 = out[out["stock_code"] == "000008"].set_index("report_date")
    assert g8.loc[pd.Timestamp("2015-03-31"), "level2_code"] == "H61"
    assert g8.loc[pd.Timestamp("2015-06-30"), "level2_code"] == "C37"
    assert g8.loc[pd.Timestamp("2022-12-31"), "level2_code"] == "C37"
    assert g8.loc[pd.Timestamp("2022-12-31"), "taxonomy"] == "csrc_2012"
    assert g8.loc[pd.Timestamp("2022-12-31"), "level1_code"] == "C"
    assert g8.loc[pd.Timestamp("2023-12-31"), "level2_code"] == "C37"
    assert g8.loc[pd.Timestamp("2023-12-31"), "taxonomy"] == "capco_association"

    # 旧表字段口径映射：old.level1=行业名称 → level2_name；old.level2=代码 → level2_code；
    # L1 门类由代码首字母 + csrc_gate_name 派生
    row = out[(out["stock_code"] == "000001") & (out["report_date"] == pd.Timestamp("1990-12-31"))].iloc[0]
    assert row["taxonomy"] == "csrc_2012" and row["taxonomy_version"] == "csrc_2012_v1"
    assert row["level2_code"] == "J66" and row["level2_name"] == "货币金融服务"
    assert row["level1_code"] == "J" and row["level1_name"] == "金融业"
    assert row["label_origin"] == "csrc_indcd" and row["source"] == "csmar_indcd"
    assert pd.isna(row["disclosure_source"])
    assert str(row["statutory_deadline"])[:10] == "1991-04-30"
    assert str(row["report_date"])[:10] == "1990-12-31"


# ─── 2. 证据解耦（含 quarantine）────────────────────────────────────


def test_alpha_evidence_keeps_quarantined_rows_and_recovers_000333() -> None:
    # 000333 2020/2021：original_confirmed 但值 quarantine/不可用；旧 v1 把公告日证据也丢了
    rows = [
        _alpha("000333", "2020-12-31", announcement_id="1221000001", announcement_date="2021-04-30",
               available_at="2021-05-06", quarantine=True, usable_pit_candidate=False,
               first_disclosure_status="original_confirmed", observation_key="ao_333_2020_a"),
        _alpha("000333", "2020-12-31", announcement_id="1221000001", announcement_date="2021-04-30",
               available_at="2021-05-06", quarantine=True, usable_pit_candidate=False,
               first_disclosure_status="original_confirmed", observation_key="ao_333_2020_b"),
        # 2021：同公告日另有一个 ID → tie 取最小 ID；同样 quarantine
        _alpha("000333", "2021-12-31", announcement_id="1221000003", announcement_date="2022-04-30",
               available_at="2022-05-05", quarantine=True, usable_pit_candidate=False,
               first_disclosure_status="original_confirmed", observation_key="ao_333_2021_c"),
        _alpha("000333", "2021-12-31", announcement_id="1221000002", announcement_date="2022-04-30",
               available_at="2022-05-05", quarantine=True, usable_pit_candidate=False,
               first_disclosure_status="original_confirmed", observation_key="ao_333_2021_d"),
        # 2022：原始年报正常 usable，但另有 later_observed 重述，不应被选中
        _alpha("000333", "2022-12-31", announcement_id="1221000009", announcement_date="2023-04-29",
               available_at="2023-05-04", quarantine=True, usable_pit_candidate=False,
               first_disclosure_status="original_confirmed", observation_key="ao_333_2022_a"),
        _alpha("000333", "2022-12-31", announcement_id="1221000010", announcement_date="2024-04-20",
               available_at="2024-04-22", quarantine=False, usable_pit_candidate=True,
               revision_kind="later_observed", first_disclosure_status="not_applicable_later_version",
               observation_key="ao_333_2022_later"),
    ]
    ev, stats, ledger = _v2.select_alpha_raw_evidence(_alpha_df(*rows))
    got = ev.set_index("report_date")
    r2020 = got.loc[pd.Timestamp("2020-12-31")]
    r2021 = got.loc[pd.Timestamp("2021-12-31")]
    r2022 = got.loc[pd.Timestamp("2022-12-31")]
    # quarantine 不影响公告日证据；仍取到原始公告日
    assert r2020["ev_value_quarantined"] is True or bool(r2020["ev_value_quarantined"])
    assert r2020["ev_value_usable"] is False or bool(r2020["ev_value_usable"]) is False
    assert str(r2020["ev_announcement_date"])[:10] == "2021-04-30"
    assert str(r2020["ev_available_at"])[:10] == "2021-05-06"
    assert r2020["ev_first_disclosure_status"] == "original_confirmed"
    assert r2020["ev_scope"] if "ev_scope" in r2020.index else True
    # tie：同日两个 ID → 取最小 1221000002，ties=2
    assert r2021["ev_announcement_id"] == "1221000002"
    assert int(r2021["ev_earliest_ties"]) == 2
    # 后见重述被排除：选的是 2023-04-29 原始公告，不是 2024 的 later_observed
    assert r2022["ev_announcement_id"] == "1221000009"
    assert str(r2022["ev_announcement_date"])[:10] == "2023-04-29"
    assert stats["selected_rows"] == 3
    assert stats["admitted_value_quarantined_groups"] == 3
    assert stats["later_restatement_rows"] == 1
    # excluded ledger 记录后见记录
    led = ledger.set_index("report_date")
    assert int(led.loc[pd.Timestamp("2022-12-31"), "excluded_later_restatement_rows"]) == 1
    assert "not_applicable_later_version" in str(led.loc[pd.Timestamp("2022-12-31"), "excluded_reasons"])


def test_first_annual_only_excludes_later_comparative_later_floor_unknown_ambiguous() -> None:
    rows = [
        # 只有 later_comparative（下一期年报里的比较数）→ 不是首次年报证据
        _alpha("600053", "2022-12-31", announcement_id="LC1", announcement_date="2023-04-28",
               revision_kind="first_observed", first_disclosure_status="first_observed_later_comparative",
               usable_pit_candidate=False, quarantine=True, observation_key="lc_600053_2022"),
        # 只有后见重述 later_observed
        _alpha("600053", "2021-12-31", announcement_id="LR1", announcement_date="2022-08-10",
               revision_kind="later_observed", first_disclosure_status="not_applicable_later_version",
               usable_pit_candidate=False, quarantine=True, observation_key="lr_600053_2021"),
        # 只有 unknown_frd_missing
        _alpha("600053", "2020-12-31", announcement_id="UN1", announcement_date="2021-04-20",
               revision_kind="first_observed", first_disclosure_status="unknown_frd_missing",
               usable_pit_candidate=True, quarantine=False, observation_key="un_600053_2020"),
        # 只有 ambiguous_same_day
        _alpha("600053", "2019-12-31", announcement_id="AM1", announcement_date="2020-04-20",
               revision_kind="ambiguous_same_day", first_disclosure_status="ambiguous_same_day",
               usable_pit_candidate=False, quarantine=True, observation_key="am_600053_2019"),
        # 只有 floor（公告日 <= 报告期）的 earlier_than_frd → 日期异常，排除
        _alpha("600053", "2018-12-31", announcement_id="FL1", announcement_date="2018-12-20",
               available_at="2018-12-24", revision_kind="first_observed",
               first_disclosure_status="first_observed_earlier_than_frd",
               period_end_floor_applied=True, announced_before_frd=True, observation_key="fl_600053_2018"),
        # 有合法 original_confirmed 的一行
        _alpha("600053", "2018-12-31", announcement_id="OK1", announcement_date="2019-04-20",
               first_disclosure_status="original_confirmed", usable_pit_candidate=True,
               observation_key="ok_600053_2018"),
    ]
    ev, stats, ledger = _v2.select_alpha_raw_evidence(_alpha_df(*rows))
    assert [str(x)[:10] for x in ev["report_date"]] == ["2018-12-31"]
    row = ev.iloc[0]
    assert row["ev_announcement_id"] == "OK1"
    assert row["ev_first_disclosure_status"] == "original_confirmed"
    assert str(row["ev_announcement_date"])[:10] == "2019-04-20"
    assert stats["later_comparative_rows"] == 1
    assert stats["later_restatement_rows"] == 1
    assert stats["unknown_frd_rows"] == 1
    assert stats["ambiguous_same_day_rows"] == 1
    assert stats["floor_excluded_rows"] == 1

    # attach 后：这些 stock-year 均被视为缺证据（非首次年报），scope/quality 标 excluded
    industry = _v2.build_csrc_axis_frame(_old_df(
        _old("600053", "2022-12-31", "房地产业", "K70"),
        _old("600053", "2021-12-31", "房地产业", "K70"),
        _old("600053", "2020-12-31", "房地产业", "K70"),
        _old("600053", "2019-12-31", "房地产业", "K70"),
        _old("600053", "2018-12-31", "房地产业", "K70"),
    ))
    out = _v2.attach_evidence_v2(industry, _v2.select_csmar_evidence(_csmar_df())[0], ev, ledger)
    by_date = out.set_index("report_date")
    assert bool(by_date.loc[pd.Timestamp("2022-12-31"), "certified"]) is False
    assert by_date.loc[pd.Timestamp("2022-12-31"), "evidence_status"] == _v2.STATUS_MISSING
    assert by_date.loc[pd.Timestamp("2022-12-31"), "evidence_scope"] == "excluded_only_first_observed_later_comparative"
    assert by_date.loc[pd.Timestamp("2022-12-31"), "evidence_quality"] == "excluded_later_comparative_not_first_annual"
    assert by_date.loc[pd.Timestamp("2021-12-31"), "evidence_scope"] == "excluded_only_later_restatement"
    assert by_date.loc[pd.Timestamp("2020-12-31"), "evidence_scope"] == "excluded_only_unknown_frd_missing"
    assert by_date.loc[pd.Timestamp("2019-12-31"), "evidence_scope"] == "excluded_only_ambiguous_same_day"
    assert by_date.loc[pd.Timestamp("2018-12-31"), "evidence_scope"] == "original_annual_report"
    assert bool(by_date.loc[pd.Timestamp("2018-12-31"), "certified"]) is False


# ─── 3. 时点 / 认证语义 ─────────────────────────────────────────────


def test_actual_is_announcement_date_not_next_trading_day_and_all_uncertified() -> None:
    old = _old_df(
        _old("000333", "2022-12-31", "电气机械和器材制造业", "C38"),
        _old("000333", "2023-12-31", "电气机械和器材制造业", "C38"),
        _old("000333", "2024-03-31", "电气机械和器材制造业", "C38"),
    )
    alpha = _alpha_df(
        _alpha("000333", "2022-12-31", announcement_id="A22", announcement_date="2023-04-29",
               available_at="2023-05-04", first_disclosure_status="original_confirmed",
               observation_key="ao_22"),
        _alpha("000333", "2023-12-31", announcement_id="A23", announcement_date="2024-05-10",
               available_at="2024-05-13", first_disclosure_status="original_confirmed",
               observation_key="ao_23"),
    )
    out = _v2.attach_evidence_v2(_v2.build_csrc_axis_frame(old), _v2.select_csmar_evidence(_csmar_df())[0],
                                 _v2.select_alpha_raw_evidence(alpha)[0], _v2.select_alpha_raw_evidence(alpha)[2])
    by_date = out.set_index("report_date")
    # 2022：公告日 2023-04-29 早于 statutory 2023-04-30 → available_at=statutory；actual=公告日（非 05-04）
    r22 = by_date.loc[pd.Timestamp("2022-12-31")]
    assert str(r22["announcement_date"])[:10] == "2023-04-29"
    assert str(r22["actual_announcement_at"])[:10] == "2023-04-29"
    assert str(r22["evidence_available_at"])[:10] == "2023-05-04"
    assert str(r22["statutory_deadline"])[:10] == "2023-04-30"
    assert str(r22["available_at"])[:10] == "2023-04-30"
    assert r22["availability_basis"] == _v2.BASIS_REPORT_PROXY
    assert bool(r22["certified"]) is False
    # 2023：公告日 2024-05-10 晚于法定 2024-04-30 → available_at=公告日；actual=公告日
    r23 = by_date.loc[pd.Timestamp("2023-12-31")]
    assert str(r23["statutory_deadline"])[:10] == "2024-04-30"
    assert str(r23["actual_announcement_at"])[:10] == "2024-05-10"
    assert str(r23["available_at"])[:10] == "2024-05-10"
    assert str(r23["evidence_available_at"])[:10] == "2024-05-13"
    assert bool(r23["certified"]) is False
    # 非年报：无证据、statutory only、certified False
    rq = by_date.loc[pd.Timestamp("2024-03-31")]
    assert bool(rq["certified"]) is False
    assert rq["availability_basis"] == _v2.BASIS_STATUTORY
    assert rq["evidence_status"] == _v2.STATUS_MISSING
    assert pd.isna(rq["actual_announcement_at"])
    assert rq["coverage_gap"] == "non_annual_period_statutory_only"
    # 全部行 certified False / basis 不在引擎 P 白名单
    assert bool(out["certified"].any()) is False
    whitelist = {"max_statutory_and_announcement", "actual_announcement_verified", "announcement_verified"}
    assert set(out["availability_basis"].unique()) == {_v2.BASIS_REPORT_PROXY, _v2.BASIS_STATUTORY}
    assert not (set(out["availability_basis"].unique()) & whitelist)
    assert out.loc[out["evidence_status"] == _v2.STATUS_MATCHED, "certification_stage"].eq(_v2.STAGE_REPORT_PROXY).all()
    assert out.loc[out["evidence_status"] == _v2.STATUS_MISSING, "certification_stage"].eq(_v2.STAGE_NOT_CERTIFIED).all()


# ─── 4. 证据解耦（CSMAR/Alpha 分界、CSMAR 仍需 original）、ref ───────


def test_evidence_refs_and_qualities_and_csmar_2014_boundary() -> None:
    old = _old_df(
        _old("600519", "2014-12-31", "酒、饮料和精制茶制造业", "C15"),
        _old("600519", "2015-12-31", "酒、饮料和精制茶制造业", "C15"),
        _old("600053", "2015-12-31", "房地产业", "K70"),
    )
    csmar = _csmar_df(
        _csmar_row("600519", "2014-12-31", announcement_date="2015-03-25", available_at="2015-03-26", observation_key="co_519_2014"),
        _csmar_row("600519", "2015-12-31", announcement_date="2016-03-20", available_at="2016-03-21", observation_key="co_519_2015"),
    )
    alpha = _alpha_df(
        _alpha("600519", "2015-12-31", announcement_id="1201", announcement_date="2016-03-25",
               available_at="2016-03-28", first_disclosure_status="original_confirmed", observation_key="ao_519_2015"),
        _alpha("600053", "2015-12-31", announcement_id="1301", announcement_date="2016-04-20",
               available_at="2016-04-21", first_disclosure_status="first_observed_earlier_than_frd",
               announced_before_frd=True, asset_flags=False, observation_key="ao_053_2015"),
    )
    ev_c, _ = _v2.select_csmar_evidence(csmar)
    ev_a, _, _ = _v2.select_alpha_raw_evidence(alpha)
    out = _v2.attach_evidence_v2(_v2.build_csrc_axis_frame(old), ev_c, ev_a, None)
    by = out.set_index(["stock_code", "report_date"])
    r14 = by.loc[("600519", pd.Timestamp("2014-12-31"))]
    assert r14["evidence_kind"] == _v2.KIND_CSMAR
    assert r14["announcement_evidence_ref"] == "csmar:co_519_2014|file:FS_Comins.dta|row:3"
    assert str(r14["actual_announcement_at"])[:10] == "2015-03-25"
    assert str(r14["evidence_available_at"])[:10] == "2015-03-26"
    assert r14["evidence_quality"] == "csmar_far_original_period_end"
    r15 = by.loc[("600519", pd.Timestamp("2015-12-31"))]
    assert r15["evidence_kind"] == _v2.KIND_ALPHA and r15["announcement_id"] == "1201"
    assert r15["announcement_evidence_ref"] == "alphapilot:1201:ao_519_2015"
    assert r15["evidence_quality"] == "original_confirmed"
    # earlier_than_frd：允许但 quality 标注；flags 记录 announced_before_frd / earlier_than_frd
    r053 = by.loc[("600053", pd.Timestamp("2015-12-31"))]
    assert r053["evidence_status"] == _v2.STATUS_MATCHED
    assert r053["evidence_quality"] == "first_observed_earlier_than_frd"
    assert "earlier_than_frd" in r053["evidence_quality_flags"] and "announced_before_frd" in r053["evidence_quality_flags"]
    assert bool(r053["certified"]) is False


def test_quarantined_value_flags_and_ties_in_attached_rows() -> None:
    old = _old_df(_old("000333", "2021-12-31", "电气机械和器材制造业", "C38"))
    alpha = _alpha_df(
        _alpha("000333", "2021-12-31", announcement_id="A9", announcement_date="2022-04-30",
               available_at="2022-05-05", quarantine=True, usable_pit_candidate=False,
               first_disclosure_status="original_confirmed", observation_key="ao_9"),
        _alpha("000333", "2021-12-31", announcement_id="A2", announcement_date="2022-04-30",
               available_at="2022-05-05", quarantine=False, usable_pit_candidate=True,
               first_disclosure_status="original_confirmed", observation_key="ao_2"),
    )
    ev, stats, ledger = _v2.select_alpha_raw_evidence(alpha)
    out = _v2.attach_evidence_v2(_v2.build_csrc_axis_frame(old), _v2.select_csmar_evidence(_csmar_df())[0], ev, ledger)
    row = out.iloc[0]
    assert row["announcement_id"] == "A2"  # tie 取最小
    assert int(row["evidence_earliest_ties"]) == 2
    assert "same_day_tie_min_announcement_id" in row["evidence_quality_flags"]
    assert bool(row["certified"]) is False
    assert row["availability_basis"] == _v2.BASIS_REPORT_PROXY
    assert row["evidence_scope"] == "original_annual_report"
    assert bool(row["evidence_conflict"]) is True
    assert row["excluded_candidate_count"] == 0


def test_capco_new_axis_rows_have_correct_taxonomy_and_labels() -> None:
    old = _old_df(_old("000001", "2023-03-31", "货币金融服务", "J66"))
    capco = _capco_df(
        _capco("000001", "2023-06-30", "J", "金融业", "J66", "货币金融服务", "2023-08-31"),
        _capco("000001", "2024-12-31", "J", "金融业", "J66", "货币金融服务", "2025-04-30"),
    )
    out, _ = _v2.assemble_industry_axis(old, capco)
    new = out[out["report_date"] >= pd.Timestamp("2023-06-30")]
    assert set(new["taxonomy"]) == {"capco_association"}
    assert set(new["taxonomy_version"]) == {"capco_association_v1"}
    assert set(new["label_origin"]) == {"capco_indcd1"}
    assert set(new["in_new_scope"]) == {True}
    row = new[new["report_date"] == pd.Timestamp("2024-12-31")].iloc[0]
    assert str(row["statutory_deadline"])[:10] == "2025-04-30"
    assert row["source"] == "csmar_fi_t1"
