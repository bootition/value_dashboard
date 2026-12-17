"""AlphaPilot opendata 分红/拆股 overlay 回归（2026-12-17 task-22）。

覆盖：
1. 单位/语义：dividend=每股税前现金（000001 2015 0.174、600519 30.876）；splits numerator/denominator
   = 每股送转乘数（1.2=10送2 → B=0.2）；日期=除权日。
2. overlay：DB 主值不硬覆盖；同意→db+alpha；Alpha 独有→新增 alpha_only/provisional；DB 缺现金/送转
   → 补 Alpha 并标 *_added_on_db；现金/送转冲突→保留 DB 原值 + Alpha 原值列 + flags + diff；
   minor diff 只 flag；quarantine 占位不应用；DB-only 缺 Alpha 标 *_missing。
3. total_return 集成：alpha_split 默认计入；新增/冲突 provisional → partial；超小送转重算正确。
4. build_staging 端到端临时 parquet 写出与统计。

隔离：全部内存/临时目录；不接触正式库与现有 staging。
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from app.core.corporate_actions import (
    FLAG_ORDER,
    SHARE_CLASS_ALPHA_SPLIT,
    ledger_schema_columns,
    share_event_included,
)
from app.core.total_return import compute_total_return_series, event_return_factor
from scripts import build_alpha_action_overlay as ov


def _db_row(**kw):
    base = {col: None for col in ledger_schema_columns()}
    base.update({
        "stock_code": "000001", "event_date": "2015-04-13",
        "cash_per_share": 0.0, "bonus_per_share": 0.0, "transfer_per_share": 0.0,
        "rights_ratio": None, "rights_price": None,
        "dividend_source": None, "share_source": None, "rights_source": None,
        "rights_price_source": None,
        "share_event_class": "none", "status": "complete", "flags": "", "sources": "",
    })
    base.update(kw)
    base["event_date"] = pd.Timestamp(base["event_date"]).date()
    return base


def _db_frame(rows):
    frame = pd.DataFrame(rows, columns=ledger_schema_columns())
    frame["event_date"] = pd.to_datetime(frame["event_date"]).dt.date
    return frame


def _alpha(divs=(), splits=()):
    d = pd.DataFrame(list(divs), columns=["date", "symbol", "dividend", "announce_date", "pay_date", "announcement"])
    s = pd.DataFrame(list(splits), columns=["date", "symbol", "numerator", "denominator", "announcement"])
    return ov.build_alpha_event_table(d, s)


def _bars(rows):
    return [{"trade_date": d, "close": c, "volume": 100} for d, c in rows]


# ── 1. 语义/单位 ────────────────────────────────────────────────────
def test_normalize_alpha_symbol_and_units():
    assert ov.normalize_alpha_symbol("000001.SZ") == "000001"
    assert ov.normalize_alpha_symbol("600519.SS") == "600519"
    assert ov.normalize_alpha_symbol(float("nan")) is None
    alpha = _alpha(
        divs=[
            ("2015-04-13", "000001.SZ", 0.174, "2015-04-07", "2015-04-13", "1200788275"),
            ("2024-06-19", "600519.SS", 30.876, "2024-06-12", "2024-06-19", "1220324741"),
        ],
        splits=[("2015-04-13", "000001.SZ", 1.2, 1.0, "1200788275")],
    )
    assert len(alpha) == 2
    row = alpha[alpha["code"] == "000001"].iloc[0]
    assert row["alpha_D"] == pytest.approx(0.174)  # 每股，不是每 10 股 1.74
    assert row["alpha_share"] == pytest.approx(0.2)  # 1.2 倍 = 10 送 2 → B=.2
    assert str(row["date"]) == "2015-04-13"
    assert row["has_alpha_D"] and row["has_alpha_share"]
    moutai = alpha[alpha["code"] == "600519"].iloc[0]
    assert moutai["alpha_D"] == pytest.approx(30.876)
    assert moutai["alpha_share"] == 0.0
    # splits denominator=1/numerator>=1（实测）；这里再验反向拆股会被记为负 alpha_share。
    rev = _alpha(splits=[("2026-01-05", "000001.SZ", 1.0, 2.0, "x")])
    assert rev.iloc[0]["alpha_share"] == pytest.approx(-0.5)


# ── 2. overlay 基本场景 ─────────────────────────────────────────────
def test_overlay_agree_keeps_single_row_and_adds_alpha_provenance():
    db = _db_frame([
        _db_row(stock_code="000001", event_date="2015-04-13", cash_per_share=0.174,
                transfer_per_share=0.2, dividend_source="dividends", share_source="dividends",
                share_event_class="distribution", sources="cash=dividends;share=dividends"),
    ])
    alpha = _alpha(
        divs=[("2015-04-13", "000001.SZ", 0.174, "2015-04-07", "2015-04-13", "A1")],
        splits=[("2015-04-13", "000001.SZ", 1.2, 1.0, "A1")],
    )
    combined, diff, summary = ov.overlay_ledger(db, alpha)
    assert len(combined) == 1 and len(diff) == 0
    r = combined.iloc[0]
    assert r["event_source"] == "db+alpha"
    assert r["overlay_action"] == "agree_or_db_only"
    assert r["alpha_match"] == "cash_exact+share_exact"
    assert r["status"] == "complete" and r["flags"] == ""
    assert "alpha=cash_exact,share_exact" in r["sources"]
    assert r["cash_per_share"] == pytest.approx(0.174)
    assert r["alpha_D"] == pytest.approx(0.174) and r["alpha_share"] == pytest.approx(0.2)
    # total-return 可算且不 partial。
    bars = _bars([("2015-04-10", 19.80), ("2015-04-13", 16.54), ("2015-04-14", 16.6)])
    res = compute_total_return_series(bars, combined.to_dict("records"), stock_code="000001")
    assert res.frame.iloc[1]["factor"] == pytest.approx((1.2 * 16.54 + 0.174) / 19.80, abs=1e-9)
    assert res.partial is False and res.completion_status == "complete"


def test_overlay_alpha_only_cash_and_split_are_added_and_used_by_tr():
    db = _db_frame([_db_row(stock_code="000001", event_date="2015-04-13",
                            cash_per_share=0.174, transfer_per_share=0.2)])
    alpha = _alpha(
        divs=[
            ("2016-06-07", "000018.SZ", 0.0, "2016-05-28", "2016-06-07", "B1"),
            ("2017-07-14", "000018.SZ", 0.06, "2017-07-06", "2017-07-14", "B2"),
        ],
        splits=[("2016-06-07", "000018.SZ", 3.8, 1.0, "B1")],
    )
    combined, diff, _ = ov.overlay_ledger(db, alpha)
    new = combined[combined["stock_code"] == "000018"].sort_values("event_date")
    assert len(new) == 2
    s = new.iloc[0]
    assert s["event_date"].isoformat() == "2016-06-07"
    assert s["event_source"] == "alpha" and s["overlay_action"] == "add_alpha"
    assert s["bonus_per_share"] == pytest.approx(2.8) and s["transfer_per_share"] == 0.0
    assert s["share_event_class"] == SHARE_CLASS_ALPHA_SPLIT
    assert share_event_included(s, "verified_only") is True  # alpha_split 默认计入
    assert s["status"] == "provisional"
    assert set(s["flags"].split(";")) == {"alpha_only", "alpha_split_added"}
    assert s["alpha_numerator"] == pytest.approx(3.8) and s["alpha_denominator"] == pytest.approx(1.0)
    c = new.iloc[1]
    assert c["cash_per_share"] == pytest.approx(0.06) and c["dividend_source"] == "alpha"
    assert c["share_event_class"] == "none"
    assert set(c["flags"].split(";")) == {"alpha_only", "alpha_cash_added"}
    # diff: alpha_added 等
    types = {t for s in diff["diff_types"] for t in str(s).split(";") if t}
    assert types >= {"alpha_added", "alpha_added_split_only", "alpha_added_cash_only"}
    # TR：split-only 事件 F=(1+2.8)*P_ex/P_prev；cash-only F=(P_ex+.06)/P_prev；partial。
    bars = _bars([("2016-06-06", 10.0), ("2016-06-07", 2.6), ("2017-07-13", 12.0), ("2017-07-14", 11.9)])
    res = compute_total_return_series(bars, combined.to_dict("records"), stock_code="000018")
    row_s = res.frame[res.frame["trade_date"] == "2016-06-07"].iloc[0]
    row_c = res.frame[res.frame["trade_date"] == "2017-07-14"].iloc[0]
    assert row_s["factor"] == pytest.approx(3.8 * 2.6 / 10.0, abs=1e-9)
    assert row_c["factor"] == pytest.approx((11.9 + 0.06) / 12.0, abs=1e-9)
    assert res.partial is True and res.completion_status == "partial"
    assert len(res.provisional_events) == 2 and not res.excluded_events
    # 单事件直接核验：bonus=2.8 → 3.8 倍乘数；非默认排除。
    assert event_return_factor(s, 10.0, 2.6).factor == pytest.approx(3.8 * 2.6 / 10.0, abs=1e-9)


def test_overlay_conflicts_keep_db_primary_and_preserve_alpha_raw():
    # 现金冲突：000623 2025-07-09 DB 0.3 vs Alpha 0.2941013
    # 送转冲突：000750 2016-05-31 DB 送2转3→1.5 vs Alpha 1.3（=1+转3，漏送股）
    db = _db_frame([
        _db_row(stock_code="000623", event_date="2025-07-09", cash_per_share=0.3, dividend_source="dividends"),
        _db_row(stock_code="000750", event_date="2016-05-31", cash_per_share=0.1,
                bonus_per_share=0.2, transfer_per_share=0.3, dividend_source="dividends",
                share_source="dividends", share_event_class="distribution"),
    ])
    alpha = _alpha(
        divs=[
            ("2025-07-09", "000623.SZ", 0.2941013, "2025-07-02", "2025-07-09", "C1"),
            ("2016-05-31", "000750.SZ", 0.1, "2016-05-24", "2016-05-31", "C2"),
        ],
        splits=[("2016-05-31", "000750.SZ", 1.3, 1.0, "C2")],
    )
    combined, diff, _ = ov.overlay_ledger(db, alpha)
    cash = combined[combined["stock_code"] == "000623"].iloc[0]
    assert cash["cash_per_share"] == pytest.approx(0.3)  # DB 主值保留，不被 0.2941 覆盖
    assert cash["alpha_D"] == pytest.approx(0.2941013)  # Alpha 原值保留
    assert "alpha_cash_conflict" in cash["flags"].split(";")
    assert cash["status"] == "provisional"
    assert cash["overlay_action"] == "conflict_keep_db"
    assert cash["alpha_match"] == "cash_conflict"
    share = combined[combined["stock_code"] == "000750"].iloc[0]
    assert share["bonus_per_share"] == pytest.approx(0.2) and share["transfer_per_share"] == pytest.approx(0.3)
    assert share["alpha_share"] == pytest.approx(0.3)
    assert "alpha_split_conflict" in share["flags"].split(";")
    assert share["status"] == "provisional"
    assert share["alpha_match"] == "cash_exact+share_conflict"
    # diff 清单含两类冲突及值。
    assert int((diff["diff_types"].str.contains("alpha_cash_conflict")).sum()) == 1
    assert int((diff["diff_types"].str.contains("alpha_split_conflict")).sum()) == 1
    conflict_row = diff[diff["diff_types"].str.contains("alpha_split_conflict")].iloc[0]
    assert conflict_row["db_share"] == pytest.approx(0.5)
    assert conflict_row["alpha_numerator"] == pytest.approx(1.3)
    assert conflict_row["db_status"] == "complete"
    # TR 仍用 DB 主值：0.1 现金 + 0.5 送转；partial/provisional。
    tr = event_return_factor(share.to_dict(), 10.0, 7.0)
    assert tr.factor == pytest.approx((1.5 * 7.0 + 0.1) / 10.0, abs=1e-9)
    assert tr.provisional is True and tr.partial is True


def test_overlay_minor_diff_only_flags_not_partial():
    db = _db_frame([_db_row(stock_code="000623", event_date="2025-07-09", cash_per_share=0.3)])
    alpha = _alpha(divs=[("2025-07-09", "000623.SZ", 0.299, "2025-07-02", "2025-07-09", "M1")])
    combined, diff, _ = ov.overlay_ledger(db, alpha)
    r = combined.iloc[0]
    assert r["cash_per_share"] == pytest.approx(0.3)
    assert "alpha_cash_minor_diff" in r["flags"].split(";")
    assert "alpha_cash_conflict" not in r["flags"].split(";")
    assert r["status"] == "complete" and r["alpha_match"] == "cash_minor"
    assert "alpha_cash_minor_diff" in diff.iloc[0]["diff_types"]
    ev = event_return_factor(r.to_dict(), 10.0, 9.9)
    assert ev.factor == pytest.approx((9.9 + 0.3) / 10.0, abs=1e-9)
    assert ev.provisional is False and ev.partial is False


def test_overlay_adds_alpha_cash_on_db_share_event_and_split_on_db_cash_event():
    db = _db_frame([
        _db_row(stock_code="002873", event_date="2021-11-10", transfer_per_share=0.4,
                share_source="dividends", share_event_class="distribution", sources="share=dividends"),
        _db_row(stock_code="000001", event_date="2016-06-16", cash_per_share=0.153,
                dividend_source="dividends", sources="cash=dividends"),
    ])
    alpha = _alpha(
        divs=[
            ("2021-11-10", "002873.SZ", 0.12, "2021-11-03", "2021-11-10", "D1"),
            ("2016-06-16", "000001.SZ", 0.153, "2016-06-08", "2016-06-16", "D2"),
        ],
        splits=[("2016-06-16", "000001.SZ", 1.2, 1.0, "D2")],
    )
    combined, diff, _ = ov.overlay_ledger(db, alpha)
    add_cash = combined[combined["stock_code"] == "002873"].iloc[0]
    assert add_cash["cash_per_share"] == pytest.approx(0.12)
    assert add_cash["transfer_per_share"] == pytest.approx(0.4)
    assert add_cash["dividend_source"] == "alpha" and add_cash["share_source"] == "dividends"
    assert "alpha_cash_added_on_db" in add_cash["flags"].split(";")
    # 这里 alpha_share=0、db share=.4 → share 状态是 db_share_alpha_absent（不是冲突）
    assert add_cash["alpha_match"] == "alpha_cash_added_on_db+db_share_alpha_absent"
    assert add_cash["status"] == "provisional"
    assert event_return_factor(add_cash.to_dict(), 10.0, 7.0).factor == pytest.approx((1.4 * 7.0 + 0.12) / 10.0, abs=1e-9)
    add_split = combined[combined["stock_code"] == "000001"].iloc[0]
    assert add_split["cash_per_share"] == pytest.approx(0.153)
    assert add_split["bonus_per_share"] == pytest.approx(0.2) and add_split["transfer_per_share"] == 0.0
    assert add_split["share_event_class"] == SHARE_CLASS_ALPHA_SPLIT
    assert "alpha_split_added_on_db" in add_split["flags"].split(";")
    assert add_split["alpha_match"] == "cash_exact+alpha_split_added_on_db"
    assert add_split["status"] == "provisional"
    assert event_return_factor(add_split.to_dict(), 10.0, 8.5).factor == pytest.approx((1.2 * 8.5 + 0.153) / 10.0, abs=1e-9)
    types = set(";".join(diff["diff_types"]).split(";"))
    assert {"alpha_cash_added_on_db", "alpha_split_added_on_db"} <= types


def test_overlay_db_only_missing_flags_and_quarantine_not_applied():
    db = _db_frame([
        _db_row(stock_code="000001", event_date="2016-06-16", cash_per_share=0.153, dividend_source="dividends"),
        _db_row(stock_code="600030", event_date="2020-12-31", cash_per_share=0.5,
                share_event_class="quarantined_cash", status="quarantined",
                flags="placeholder_ex_date", sources="cash=quarantine"),
    ])
    alpha = _alpha(divs=[("2020-12-31", "600030.SS", 0.5, "2020-12-20", "2020-12-31", "Q1")])
    combined, diff, _ = ov.overlay_ledger(db, alpha)
    dbonly = combined[combined["stock_code"] == "000001"].iloc[0]
    assert "alpha_cash_missing" in dbonly["flags"].split(";")
    assert dbonly["alpha_match"] == "alpha_absent" and dbonly["status"] == "complete"
    assert event_return_factor(dbonly.to_dict(), 10.0, 9.8).partial is False
    q = combined[combined["stock_code"] == "600030"].iloc[0]
    assert q["status"] == "quarantined" and q["event_source"] == "db_quarantine"
    assert "alpha_overlap_quarantine_placeholder" in q["flags"].split(";")
    assert q["cash_per_share"] == pytest.approx(0.5) and q["alpha_D"] == pytest.approx(0.5)
    types = set(";".join(diff["diff_types"]).split(";"))
    assert {"db_cash_only_alpha_absent", "alpha_overlap_quarantine_placeholder"} <= types
    # 占位日（12/31）不被应用：series partial 且 unresolved_events 含 placeholder；事件因子 None。
    assert event_return_factor(q.to_dict(), 10.0, 9.5).factor is None
    bars = _bars([("2020-12-30", 10.0), ("2020-12-31", 9.8), ("2021-01-04", 9.9)])
    res = compute_total_return_series(bars, combined.to_dict("records"), stock_code="600030")
    assert res.partial is True and res.completion_status == "partial"
    assert res.frame.iloc[1]["factor"] == pytest.approx(9.8 / 10.0, abs=1e-12)


def test_overlay_db_rights_event_kept_alpha_absent():
    db = _db_frame([_db_row(stock_code="600030", event_date="2022-01-27", rights_ratio=0.15,
                            rights_price=14.43, rights_source="xdxr", rights_price_source="xdxr+funding")])
    alpha = _alpha(divs=[("2022-08-26", "600030.SS", 0.54, "2022-08-19", "2022-08-26", "R1")])
    combined, diff, _ = ov.overlay_ledger(db, alpha)
    r = combined[combined["stock_code"] == "600030"].iloc[0]
    assert r["rights_ratio"] == pytest.approx(0.15) and r["cash_per_share"] == 0.0
    assert r["alpha_match"] == "alpha_absent"
    assert event_return_factor(r.to_dict(), 25.7, 24.15).factor == pytest.approx(0.9964202, abs=1e-6)
    assert "db_rights_only_alpha_unsupported" in ";".join(diff["diff_types"])
    # Alpha 只覆盖现金/拆股，不提供配股：叠加后不产生 cash/share 冲突。
    # len 应为 2：DB 权利事件 + Alpha 独有 2022-08-26 现金事件。
    assert len(combined) == 2


def test_flag_order_includes_alpha_flags():
    for f in ["alpha_only", "alpha_cash_conflict", "alpha_split_conflict", "alpha_cash_missing"]:
        assert f in FLAG_ORDER


# ── 3. staging 端到端（临时文件，不碰正式库/staging）─────────────────
def test_build_staging_roundtrip(tmp_path: Path):
    ledger_path = tmp_path / "ledger.parquet"
    alpha_dir = tmp_path / "alpha"
    (alpha_dir / "dividends").mkdir(parents=True)
    (alpha_dir / "splits").mkdir(parents=True)
    terminal_path = tmp_path / "terminal_flags.parquet"
    _db_frame([
        _db_row(stock_code="000001", event_date="2015-04-13", cash_per_share=0.174,
                transfer_per_share=0.2, dividend_source="dividends", share_source="dividends",
                share_event_class="distribution", sources="cash=dividends;share=dividends"),
        _db_row(stock_code="000750", event_date="2016-05-31", cash_per_share=0.1,
                bonus_per_share=0.2, transfer_per_share=0.3, dividend_source="dividends",
                share_source="dividends", share_event_class="distribution"),
    ]).to_parquet(ledger_path, index=False)
    pd.DataFrame([
        ("2015-04-13", "000001.SZ", 0.174, "2015-04-07", "2015-04-13", "A1"),
        ("2016-05-31", "000750.SZ", 0.1, "2016-05-24", "2016-05-31", "A2"),
        ("2017-07-14", "000018.SZ", 0.06, "2017-07-06", "2017-07-14", "A3"),
        ("2017-07-14", "600005.SS", 0.05, "2017-06-30", "2017-07-14", "A4"),
    ], columns=["date", "symbol", "dividend", "announce_date", "pay_date", "announcement"]).to_parquet(alpha_dir / "dividends" / "cn.parquet", index=False)
    pd.DataFrame([
        ("2015-04-13", "000001.SZ", 1.2, 1.0, "A1"),
        ("2016-05-31", "000750.SZ", 1.3, 1.0, "A2"),
        ("2017-07-14", "000018.SZ", 2.8, 1.0, "A3"),
    ], columns=["date", "symbol", "numerator", "denominator", "announcement"]).to_parquet(alpha_dir / "splits" / "cn.parquet", index=False)
    pd.DataFrame([
        {"stock_code": "000018", "name": "x", "market_group": "a_share", "price_rows": 0, "terminal_flag": "delist_settlement_missing"},
        {"stock_code": "600005", "name": "y", "market_group": "a_share", "price_rows": 0, "terminal_flag": "delist_settlement_missing"},
    ]).to_parquet(terminal_path, index=False)

    out = tmp_path / "out"
    stats = ov.build_staging(ledger_path, alpha_dir, terminal_path, out, write=True)
    assert (out / "actions-alpha-overlay.parquet").exists()
    assert (out / "actions-alpha-diff.parquet").exists()
    assert (out / "overlay_stats.json").exists()
    assert (out / "combined_sample_000018.json").exists()
    combined = pd.read_parquet(out / "actions-alpha-overlay.parquet")
    diff = pd.read_parquet(out / "actions-alpha-diff.parquet")
    # DB 2 + Alpha 独有 000018 两事件（2017-07-14 现金+拆分合并 1 条） + 600005 1 条 = 4
    assert len(combined) == 4
    assert set(combined["event_source"]) == {"db+alpha", "alpha"}
    assert stats["ledger"]["rows"] == 4
    assert stats["alpha_new"]["total"] == 2
    assert stats["alpha_new"]["stocks"] == 2
    assert stats["matches"]["alpha_keys_new_vs_db_real"] == 2
    assert stats["matches"]["cash_both"] == 2
    assert stats["matches"]["cash_diff_bins"][">0.005"] == 0
    assert stats["matches"]["share_both"] == 2
    assert stats["matches"]["share_diff_bins"][">0.005"] == 1
    assert stats["diff"]["counts"]["alpha_split_conflict"] == 1
    assert stats["diff"]["counts"]["alpha_added"] == 2
    assert stats["delisted"]["terminal_a_with_alpha_any"] == 2
    assert stats["delisted"]["terminal_a_with_new_alpha_events"] == 2
    assert stats["delisted"]["terminal_a_new_event_total"] == 2
    assert stats["alpha_new"]["by_year"]["2017"] == 2
    assert len(diff) >= 3
