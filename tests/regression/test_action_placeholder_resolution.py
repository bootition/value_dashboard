"""placeholder 除权日修复 / alpha_only 现金升级回归（2026-12-18 task-47）。

纯函数反例（全部合成，不触正式库/不联网）：
- 唯一 1:1 + 金额一致 → 合并 alpha_only 目标、status complete、flags resolved_placeholder_from_alpha_dividend；
- 多候选 / 金额不符 / 无候选 / 候选已被真实事件占用 / 两个 placeholder 共享同一候选 → 全部留 quarantine，不猜；
- 跨年：12-31 占位匹配次年真实除权日；但不得匹配更早年份（date < placeholder）；
- 2015 前（2013/2014）默认留 quarantine；2014 可选开启 ±1 窗口；
- 目标 alpha_only 含未核实拆股 → 现金日期合并但保持 provisional（不误标 complete）；
- alpha_only 现金-only：真实 date + announce<=ex + gap<=30d → complete；公告晚于除权日/含拆股 → provisional；可关闭升级；
- 审计列 / 行数 / summary / 年度计数。

另含 1 个真实 staging 契约测试（若 resolved 产物存在；不存在则 skip）。
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pandas as pd
import pytest

from scripts.resolve_action_placeholder_dates import (
    DEFAULT_OUT,
    FLAG_PLACEHOLDER,
    FLAG_RESOLVED_ALPHA_ONLY,
    FLAG_RESOLVED_PLACEHOLDER,
    resolve_ledger,
)

D = dt.date


def _overlay_row(code, day, cash, *, status="complete", flags="", bonus=0.0, transfer=0.0, announcement=None,
                 event_source="db", sources="", alpha_d=None, alpha_share=0.0, alpha_ann=None, alpha_pay=None, alpha_ann_id=None,
                 share_class="none"):
    return {
        "stock_code": code, "event_date": day, "cash_per_share": cash, "bonus_per_share": bonus, "transfer_per_share": transfer,
        "rights_ratio": None, "rights_price": None, "announcement_date": announcement,
        "dividend_source": "alpha" if event_source == "alpha" else ("quarantine" if event_source == "db_quarantine" else "dividends"),
        "share_source": None, "rights_source": None, "rights_price_source": None, "xdxr_fenhong": None, "xdxr_songzhuangu": None,
        "xdxr_peigu": None, "xdxr_peigujia": None, "div_dividend_per_share": cash if event_source == "db_quarantine" else None,
        "div_stock_dividend": None, "div_transfer_share": None, "funding_issue_price": None, "funding_issue_shares": None,
        "funding_raise_funds": None, "funding_announce_date": None, "funding_list_date": None,
        "quarantine_reason": "source_coverage_gap" if status == "quarantined" else None,
        "share_event_class": share_class, "status": status, "flags": flags, "sources": sources,
        "event_source": event_source, "alpha_match": None, "overlay_action": None,
        "alpha_D": alpha_d, "alpha_share": alpha_share, "alpha_numerator": None, "alpha_denominator": None,
        "alpha_announce_date": alpha_ann, "alpha_pay_date": alpha_pay, "alpha_announcement": alpha_ann_id,
        "stock_code_extra": None,
    }


def _alpha_rows(rows):
    return pd.DataFrame(rows, columns=["date", "symbol", "dividend", "announce_date", "pay_date", "announcement"])


def _ph(code, day, cash):
    return _overlay_row(code, D.fromisoformat(day), cash, status="quarantined", flags=FLAG_PLACEHOLDER, event_source="db_quarantine", sources="cash=quarantine", share_class="quarantined_cash")


def _ao(code, day, cash, *, bonus=0.0, transfer=0.0, ann="2016-06-23", ann_id="1202388556", pay=None, alpha_d=None, flags=None, share_class=None):
    d = D.fromisoformat(day)
    if flags is None:
        flags = "alpha_only;" + ("alpha_cash_added" if bonus + transfer == 0 else "alpha_split_added") if cash > 0 else "alpha_only;alpha_split_added"
        if cash > 0 and bonus + transfer > 0:
            flags = "alpha_only;alpha_cash_added;alpha_split_added"
    if share_class is None:
        share_class = "none" if bonus + transfer == 0 else ("alpha_split" if bonus + transfer > 0 else "none")
    return _overlay_row(code, d, cash, status="provisional", flags=flags, bonus=bonus, transfer=transfer, announcement=D.fromisoformat(ann),
                        event_source="alpha", sources="cash=alpha;share=alpha", alpha_d=alpha_d if alpha_d is not None else cash,
                        alpha_share=bonus + transfer, alpha_ann=ann, alpha_pay=pay or ann, alpha_ann_id=ann_id, share_class=share_class)


def _alpha_row(code, day, div, ann="2016-06-23", ann_id="1202388556"):
    return {"date": day, "symbol": code + ".SS", "dividend": div, "announce_date": ann, "pay_date": day, "announcement": ann_id}


# ── 1. 唯一匹配 / 金额一致 / 合并 alpha_only ─────────────────────
def test_unique_exact_placeholder_merges_into_alpha_only_complete():
    ov = pd.DataFrame([
        _ph("600068", "2015-12-31", 0.175),
        _ao("600068", "2016-06-30", 0.175, ann="2016-06-23", ann_id="1202388556"),
    ])
    al = _alpha_rows([_alpha_row("600068", "2016-06-30", 0.175, "2016-06-23", "1202388556")])
    res = resolve_ledger(ov, al)
    df = res["resolved"]
    assert len(df) == 1  # 541 合并 → 两条变一条，不重复计数
    r = df.iloc[0]
    assert str(r["event_date"]) == "2016-06-30"
    assert str(r["status"]) == "complete"
    assert r["flags"] == FLAG_RESOLVED_PLACEHOLDER
    assert float(r["cash_per_share"]) == pytest.approx(0.175)
    assert float(r["alpha_D"]) == pytest.approx(0.175)
    assert str(r["announcement_date"]) == "2016-06-23"
    assert r["event_source"] == "alpha+db_quarantine" and r["dividend_source"] == "db_quarantine+alpha"
    assert "db_quarantine=cash_placeholder" in r["sources"] and "cash=alpha" in r["sources"]
    assert r["resolution_status"] == "resolved_placeholder_from_alpha_dividend"
    assert str(r["resolution_placeholder_original_date"]) == "2015-12-31"
    assert str(r["resolution_match_date"]) == "2016-06-30"
    assert r["resolution_rule"] == "unique_alpha_amount_match_merge"
    assert r["resolution_before_status"] == "provisional" and r["resolution_before_event_date"] == D(2016, 6, 30)
    pairs = res["pairs"]
    assert len(pairs) == 1 and pairs.iloc[0]["placeholder_event_date"] == D(2015, 12, 31)
    assert pairs.iloc[0]["resolution_after_status"] == "complete"
    s = res["summary"]
    assert s["placeholder_resolution"]["resolved_pairs"] == 1
    assert s["placeholder_resolution"]["resolved_complete_cash_only"] == 1
    assert s["after"]["status"]["complete"] == 1
    assert s["after"]["flags_new"][FLAG_RESOLVED_PLACEHOLDER] == 1
    assert s["after"]["placeholder_ex_date_remaining"] == 0


# ── 2. 多候选 / 金额不符 / 无候选 / 占用 / 共享 ────────────────────
def test_multi_candidate_stays_quarantined():
    ov = pd.DataFrame([_ph("600068", "2016-06-30", 0.10), _ao("600068", "2016-12-31", 0.10, ann="2016-12-24"), _ao("600068", "2017-05-20", 0.10, ann="2017-05-12")])
    al = _alpha_rows([_alpha_row("600068", "2016-12-31", 0.10, "2016-12-24"), _alpha_row("600068", "2017-05-20", 0.10, "2017-05-12")])
    res = resolve_ledger(ov, al)
    df = res["resolved"]
    ph = df[df["status"] == "quarantined"].iloc[0]
    assert str(ph["event_date"]) == "2016-06-30" and ph["flags"] == FLAG_PLACEHOLDER
    assert ph["resolution_status"] == "unresolved_multi_candidate"
    assert ph["resolution_candidate_count"] == 2 and ph["resolution_amount_match_count"] == 2
    assert len(res["pairs"]) == 0
    assert res["summary"]["placeholder_resolution"]["unresolved_reasons"]["unresolved_multi_candidate"] == 1
    # 严格默认：两个 alpha_only 目标均未被合并、也不升级，保持 provisional；无 resolved flag
    assert int(df["flags"].astype(str).str.contains(FLAG_RESOLVED_PLACEHOLDER).sum()) == 0
    assert int((df["status"] == "complete").sum()) == 0
    assert set(df.loc[df["status"] == "provisional", "flags"]) == {"alpha_only;alpha_cash_added"}


def test_amount_mismatch_stays_quarantined():
    ov = pd.DataFrame([_ph("600068", "2016-12-31", 0.20), _ao("600068", "2017-06-26", 0.206, ann="2017-06-19")])
    al = _alpha_rows([_alpha_row("600068", "2017-06-26", 0.206, "2017-06-19")])
    res = resolve_ledger(ov, al)
    df = res["resolved"]
    ph = df[df["status"] == "quarantined"].iloc[0]
    assert ph["resolution_status"] == "unresolved_amount_mismatch"
    assert ph["resolution_candidate_count"] == 1 and ph["resolution_amount_match_count"] == 0
    assert ph["resolution_best_amount_diff"] == pytest.approx(0.006)
    assert str(ph["event_date"]) == "2016-12-31"  # 不猜日期
    # 严格默认：alpha_only 目标未被 placeholder 合并、也不升级，保持 provisional
    tgt = df[df["stock_code"] == "600068"].iloc[-1]
    assert tgt["status"] == "provisional" and FLAG_RESOLVED_PLACEHOLDER not in str(tgt["flags"])
    assert tgt["flags"] == "alpha_only;alpha_cash_added"
    assert int((df["status"] == "complete").sum()) == 0
    assert int(df["flags"].astype(str).str.contains(FLAG_RESOLVED_PLACEHOLDER).sum()) == 0


def test_no_candidate_and_real_event_used():
    # 无候选：同代码同金额但只有更早年份 Alpha → 不允许反向跨年匹配
    ov = pd.DataFrame([_ph("600068", "2016-12-31", 0.175), _ao("600068", "2015-06-26", 0.175, ann="2015-06-19")])
    al = _alpha_rows([_alpha_row("600068", "2015-06-26", 0.175, "2015-06-19")])
    res = resolve_ledger(ov, al)
    ph = res["resolved"][res["resolved"]["status"] == "quarantined"].iloc[0]
    assert ph["resolution_status"] == "unresolved_no_alpha_candidate_in_year_window"
    assert ph["resolution_candidate_count"] == 0
    # 候选已被真实 DB 事件占用：不能把 placeholder 匹配到已解释的 Alpha 行
    ov2 = pd.DataFrame([
        _ph("600068", "2015-12-31", 0.175),
        _overlay_row("600068", D(2016, 6, 30), 0.175, status="complete", flags="", event_source="db+alpha", alpha_d=0.175, alpha_ann="2016-06-23"),
    ])
    al2 = _alpha_rows([_alpha_row("600068", "2016-06-30", 0.175, "2016-06-23")])
    res2 = resolve_ledger(ov2, al2)
    ph2 = res2["resolved"][res2["resolved"]["status"] == "quarantined"].iloc[0]
    assert ph2["resolution_status"] == "unresolved_candidate_already_used_by_real_event"
    assert len(res2["pairs"]) == 0


def test_shared_candidate_two_placeholders_ambiguous():
    ov = pd.DataFrame([
        _ph("600068", "2015-12-31", 0.10), _ph("600068", "2016-06-30", 0.10),
        _ao("600068", "2016-12-31", 0.10, ann="2016-12-24"),
    ])
    al = _alpha_rows([_alpha_row("600068", "2016-12-31", 0.10, "2016-12-24")])
    res = resolve_ledger(ov, al)
    df = res["resolved"]
    q = df[df["status"] == "quarantined"]
    assert len(res["pairs"]) == 0 and len(q) == 2
    assert set(q["resolution_status"]) == {"unresolved_shared_candidate_ambiguous"}
    # 严格默认：目标 alpha_only 未被合并、也不升级，保持 provisional
    assert int(df["flags"].astype(str).str.contains(FLAG_RESOLVED_PLACEHOLDER).sum()) == 0
    assert df[df["status"] == "provisional"].iloc[0]["flags"] == "alpha_only;alpha_cash_added"


# ── 3. 跨年 / 2015 前 ──────────────────────────────────────────────
def test_cross_year_and_pre2015_policy():
    ov = pd.DataFrame([
        _ph("600068", "2014-12-31", 0.15), _ph("600068", "2013-12-31", 0.15),
        _ao("600068", "2015-06-26", 0.15, ann="2015-06-19", ann_id="A2015"),
    ])
    al = _alpha_rows([_alpha_row("600068", "2015-06-26", 0.15, "2015-06-19", "A2015")])
    # 默认 min_placeholder_year=2015：2014/2013 都留 quarantine（尽管 2014 在 ±1 窗口可命中 2015）
    res = resolve_ledger(ov, al)
    q = res["resolved"][res["resolved"]["status"] == "quarantined"]
    assert len(q) == 2 and set(q["resolution_status"]) == {"unresolved_pre_2015_no_alpha_dividend"}
    assert len(res["pairs"]) == 0
    assert res["summary"]["placeholder_resolution"]["potential_2014_pairs_if_enabled"] == 1
    # 严格默认：alpha_only 2015-06-26 未被合并、也不升级，保持 provisional
    ao = res["resolved"][res["resolved"]["status"] == "provisional"].iloc[0]
    assert ao["flags"] == "alpha_only;alpha_cash_added" and int((res["resolved"]["status"] == "complete").sum()) == 0
    # 显式启用 2014：2014-12-31 → 2015-06-26 唯一精确匹配；2013 仍留 quarantine
    res2 = resolve_ledger(ov, al, min_placeholder_year=2014)
    assert len(res2["pairs"]) == 1 and str(res2["pairs"].iloc[0]["placeholder_event_date"]) == "2014-12-31"
    assert str(res2["pairs"].iloc[0]["match_date"]) == "2015-06-26"
    # 2014 placeholder 在 2015 有唯一 Alpha 匹配 → 两源互证 complete（不受 2015 事件闸门影响：真实除权日 2015）
    tgt = res2["resolved"][res2["resolved"]["stock_code"] == "600068"].iloc[-1]
    assert tgt["status"] == "complete" and tgt["flags"] == FLAG_RESOLVED_PLACEHOLDER
    assert str(res2["resolved"][res2["resolved"]["status"] == "quarantined"].iloc[0]["event_date"]) == "2013-12-31"
    assert res2["summary"]["placeholder_resolution"]["resolved_pairs"] == 1


# ── 4. 目标含 Alpha-only 拆股：不误标 complete ─────────────────────
def test_target_with_alpha_only_share_stays_provisional():
    ov = pd.DataFrame([
        _ph("600068", "2015-12-31", 0.175),
        _ao("600068", "2016-06-30", 0.175, bonus=0.0, transfer=0.4, ann="2016-06-23", ann_id="1202388556"),
    ])
    al = _alpha_rows([_alpha_row("600068", "2016-06-30", 0.175, "2016-06-23", "1202388556")])
    res = resolve_ledger(ov, al)
    df = res["resolved"]
    assert len(df) == 1
    r = df.iloc[0]
    assert str(r["status"]) == "provisional"  # 拆股未核实，不能 complete
    flags = set(str(r["flags"]).split(";"))
    assert {"alpha_only", "alpha_cash_added", "alpha_split_added", FLAG_RESOLVED_PLACEHOLDER} <= flags
    assert float(r["transfer_per_share"]) == pytest.approx(0.4)
    assert r["resolution_status"] == "placeholder_cash_resolved_share_unverified"
    assert r["resolution_after_status"] == "provisional"
    assert r["resolution_rule"] == "unique_alpha_amount_match_merge_share_unverified"
    s = res["summary"]
    assert s["placeholder_resolution"]["resolved_pairs"] == 1
    assert s["placeholder_resolution"]["resolved_complete_cash_only"] == 0
    assert s["placeholder_resolution"]["resolved_but_share_unverified_provisional"] == 1
    assert s["after"]["status"].get("complete", 0) == 0 and s["after"]["status"]["provisional"] == 1


# ── 5. alpha_only 单独升级 / 公告晚于除权日 / 含拆股 / 开关 ────────
def test_alpha_only_cash_upgrade_evidence_and_guards():
    ov = pd.DataFrame([
        _ao("000023", "2015-08-13", 0.04, ann="2015-08-06", ann_id="A1"),
        _ao("002772", "2017-02-20", 0.10, ann="2017-03-23", ann_id="A2"),  # announce > ex → 不升级
        _ao("000024", "2015-05-22", 0.32, bonus=0.0, transfer=0.1, ann="2015-05-15", ann_id="A3"),  # 含拆股 → 不升级
        _ao("300001", "2016-06-30", 0.20, bonus=0.2, transfer=0.0, ann="2016-06-23", ann_id="A4"),  # 含送股 → 不升级
        _ao("600705", "2014-12-26", 0.20, ann="2014-12-19", ann_id="A5"),  # 2014 → 2015 闸门拦截
    ])
    # 宽松研究模式（显式允许单源升级）：只有 2015 的 000023 升级；2014 600705 仍被 2015 闸门拦住
    res = resolve_ledger(ov, _alpha_rows([]), upgrade_alpha_only_cash=True)
    df = res["resolved"]
    complete = df[df["status"] == "complete"]
    assert len(complete) == 1 and complete.iloc[0]["stock_code"] == "000023"
    assert complete.iloc[0]["flags"] == FLAG_RESOLVED_ALPHA_ONLY
    assert complete.iloc[0]["resolution_rule"] == "alpha_dividend_real_date_and_announcement"
    assert complete.iloc[0]["resolution_status"] == "resolved_alpha_only_cash_from_alpha_dividend"
    prov = df[df["status"] == "provisional"]
    assert len(prov) == 4
    assert prov[prov["stock_code"] == "002772"].iloc[0]["resolution_status"] == "unresolved_alpha_only_cash_announcement_evidence_invalid"
    assert prov[prov["stock_code"] == "600705"].iloc[0]["resolution_status"] == "unresolved_alpha_only_cash_before_2015_gate"
    assert set(prov[prov["stock_code"].isin(["000024", "300001"])]["resolution_status"]) == {"unresolved_alpha_only_share_unverified"}
    ev = res["alpha_only_evaluation"]
    assert len(ev) == 5
    assert int((ev["resolution_status"] == "unresolved_alpha_only_cash_announcement_evidence_invalid").sum()) == 1
    s = res["summary"]["alpha_only_resolution"]
    assert s["standalone_cash_upgraded_complete"] == 1
    assert s["standalone_cash_unresolved_provisional"] == 2  # 002772 晚公告 + 600705 2015闸门（000023 已升级）
    assert s["standalone_cash_before_2015_gate"] == 1
    assert s["pre_2015_cash_only_alpha_only_rows"] == 1
    assert s["with_share_provisional"] == 2
    assert s["late_announcement_events"][0]["stock_code"] == "002772"
    # 严格默认（不传 upgrade）：全部不升级；000023/002772/600705 都留 provisional、无 resolved_alpha_only flag
    res2 = resolve_ledger(ov, _alpha_rows([]))
    assert res2["summary"]["parameters"]["policy"] == "strict_two_source_only"
    assert res2["summary"]["alpha_only_resolution"]["standalone_cash_upgraded_complete"] == 0
    assert int((res2["resolved"]["status"] == "complete").sum()) == 0
    assert res2["summary"]["alpha_only_resolution"]["standalone_cash_unresolved_provisional"] == 3
    assert res2["resolved"]["flags"].astype(str).str.contains(FLAG_RESOLVED_ALPHA_ONLY).sum() == 0


# ── 6. 真实 staging 契约（若产物存在）────────────────────────────
def test_resolved_staging_contract_if_present():
    path = Path(DEFAULT_OUT) / "actions_ledger_resolved_strict.parquet"
    if not path.exists():
        pytest.skip("strict resolved staging not built yet")
    df = pd.read_parquet(path)
    assert len(df) == 65178
    assert df["status"].value_counts().to_dict() == {"complete": 59663, "quarantined": 3544, "provisional": 1949, "unresolved": 22}
    ph = df[df["flags"].fillna("").str.contains(FLAG_PLACEHOLDER)]
    assert len(ph) == 3544 and int((ph["status"] == "quarantined").sum()) == 3544
    assert int(df["flags"].fillna("").str.contains(FLAG_RESOLVED_PLACEHOLDER).sum()) == 541
    # 严格：无 resolved_alpha_only 单源升级；resolved flag 不含 alpha_only 子串；alpha_only 仅原 token 428（naive substring 同为 428，无陷阱）
    assert int(df["flags"].fillna("").str.contains(FLAG_RESOLVED_ALPHA_ONLY).sum()) == 0
    flags = df["flags"].fillna("").astype(str)
    assert int(flags.apply(lambda s: any(t.startswith("resolved_") and "alpha_only" in t for t in s.split(";"))).sum()) == 0
    assert int(flags.str.contains("alpha_only").sum()) == 428
    assert sum(s.split(";").count("alpha_only") for s in flags) == 428
    # 600068：2014 placeholder 留 quarantine；2016-06-30/2017-06-26 仍合并 complete；2015-06-26 alpha_only 现金留 provisional（strict 不升级）
    s = df[df["stock_code"] == "600068"]
    by_date = {str(r["event_date"]): r for _, r in s.iterrows()}
    assert str(by_date["2016-06-30"]["status"]) == "complete" and by_date["2016-06-30"]["flags"] == FLAG_RESOLVED_PLACEHOLDER
    assert str(by_date["2017-06-26"]["status"]) == "complete" and by_date["2017-06-26"]["cash_per_share"] == pytest.approx(0.206)
    assert str(by_date["2015-06-26"]["status"]) == "provisional" and by_date["2015-06-26"]["flags"] == "alpha_only;alpha_cash_added"
    assert str(by_date["2014-12-31"]["status"]) == "quarantined" and by_date["2014-12-31"]["flags"] == FLAG_PLACEHOLDER
    assert "2015-12-31" not in by_date and "2016-12-31" not in by_date  # 已合并移除
    # 600705 2014-12-26：2015 闸门 → provisional；不升级
    r705 = df[(df["stock_code"] == "600705") & (df["event_date"].astype(str) == "2014-12-26")]
    assert len(r705) == 1
    assert str(r705.iloc[0]["status"]) == "provisional" and r705.iloc[0]["flags"] == "alpha_only;alpha_cash_added"
    assert r705.iloc[0]["resolution_status"] == "unresolved_alpha_only_cash_before_2015_gate"
    # 严格：alpha_only 现金-only 未合并 244 行全部 provisional（含 600705 2014 + 2 晚公告）
    aonly = df[df["flags"].fillna("").str.contains("alpha_only")]
    cash_only = aonly[(aonly["bonus_per_share"] + aonly["transfer_per_share"]) == 0]
    assert len(cash_only) == 244 and int((cash_only["status"] == "provisional").sum()) == 244
    assert int((cash_only["flags"] == "alpha_only;alpha_cash_added").sum()) == 244
