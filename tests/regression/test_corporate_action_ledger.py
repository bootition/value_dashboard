"""公司行动归一账本 + staging 构建回归（2026-12-17 回测数据就绪）。

覆盖：
1. dividends + xdxr + funding.rights 三源并集归一为每股 D/B/T/R/K、provenance、class、status；
2. 配股：xdxr 主值 / funding 价格/发行规模合并 / funding-only（缺比例 R → unresolved）；
3. 现金与送转：dividends 主值；xdxr-only 现金(+送转) 保留；xdxr-only 送转按年份分类为
   疑似股改对价 / 疑似重整或未分类，默认不计入、显式策略计入；
4. 冲突：6 行 10 倍/跨源现金冲突（主值取 dividends、xdxr 原值保留）与送转冲突；
5. quarantine 占位日：只入账本不应用；与真实事件重叠标 quarantine_overlap；
6. 缺失配股价/缺比例 flags；
7. `scripts/build_corporate_action_ledger.build` 在临时 DuckDB 上的端到端 staging 写出与读取。

隔离：全部临时 DuckDB/Parquet 在 ``--basetemp``（pytest tmp_path）内；不接触正式库。
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pandas as pd
import pytest

from app.core.corporate_actions import (
    SHARE_CLASS_DISTRIBUTION,
    SHARE_CLASS_NONE,
    SHARE_CLASS_QUARANTINED,
    SHARE_CLASS_RESTRUCTURING,
    SHARE_CLASS_SHARE_REFORM,
    SHARE_CLASS_XDXR_ONLY_DISTRIBUTION,
    SHARE_CLASS_XDXR_ONLY_SHARE,
    STATUS_COMPLETE,
    STATUS_PROVISIONAL,
    STATUS_QUARANTINED,
    STATUS_UNRESOLVED,
    build_action_ledger,
    event_is_applicable,
    has_flag,
    ledger_schema_columns,
    ledger_to_dataframe,
    share_event_included,
    summarize_ledger,
)
from app.core.total_return import event_return_factor, load_ledger_parquet
from scripts import build_corporate_action_ledger as build_mod


def _div(code, day, dps=None, stock=None, transfer=None, ann=None, rights=None, rights_price=None):
    return {
        "stock_code": code,
        "ex_date": day,
        "announcement_date": ann,
        "dividend_per_share": dps,
        "stock_dividend": stock,
        "transfer_share": transfer,
        "rights_issue": rights,
        "rights_issue_price": rights_price,
    }


def _xdxr(code, day, fh=None, sz=None, pg=None, pj=None, category=1):
    return {
        "stock_code": code,
        "event_date": day,
        "category": category,
        "fenhong": fh,
        "songzhuangu": sz,
        "peigu": pg,
        "peigujia": pj,
    }


def _fund(code, list_day, price, ann=None, shares=1_000_000.0, funds=14_000_000.0, event_type="rights"):
    return {
        "stock_code": code,
        "event_type": event_type,
        "announce_date": ann,
        "list_date": list_day,
        "issue_price": price,
        "issue_shares": shares,
        "raise_funds": funds,
    }


def _quar(code, day, dps, reason="source_coverage_gap"):
    return {
        "stock_code": code,
        "ex_date": day,
        "announcement_date": None,
        "dividend_per_share": dps,
        "stock_dividend": None,
        "transfer_share": None,
        "quarantine_reason": reason,
    }


def _by_key(rows):
    return {(r["stock_code"], str(r["event_date"])): r for r in rows}


# ── 1. 三源并集与配股 ───────────────────────────────────────────────
def test_three_source_union_rights_and_cash():
    divs = [
        _div("600030", "2022-08-26", dps=0.54, ann="2022-08-19"),
        _div("600030", "2026-06-10", dps=0.41, ann="2026-06-04"),
    ]
    x = [
        _xdxr("600030", "2022-08-26", fh=0.54),
        _xdxr("600030", "2022-01-27", pg=0.15, pj=14.43),
        _xdxr("600030", "2026-06-10", fh=0.41),
    ]
    f = [_fund("600030", "2022-01-27", 14.43, ann="2022-01-14")]
    rows = build_action_ledger(divs, x, f)
    assert len(rows) == 3
    by = _by_key(rows)
    cash = by[("600030", "2022-08-26")]
    assert cash["cash_per_share"] == pytest.approx(0.54)
    assert cash["dividend_source"] == "dividends"
    assert cash["status"] == STATUS_COMPLETE and cash["flags"] == []
    assert "cash=dividends" in cash["sources"]
    assert cash["share_event_class"] == SHARE_CLASS_NONE
    assert cash["share_event_class"] == SHARE_CLASS_NONE
    rights = by[("600030", "2022-01-27")]
    assert rights["cash_per_share"] == 0.0
    assert rights["bonus_per_share"] == 0.0 and rights["transfer_per_share"] == 0.0
    assert rights["rights_ratio"] == pytest.approx(0.15)  # 每股比例，不是每 10 股 1.5
    assert rights["rights_price"] == pytest.approx(14.43)
    assert rights["rights_source"] == "xdxr"
    assert rights["rights_price_source"] == "xdxr+funding"
    assert rights["funding_issue_price"] == pytest.approx(14.43)
    assert rights["funding_issue_shares"] == pytest.approx(1_000_000.0)
    assert str(rights["funding_list_date"]) == "2022-01-27"
    assert rights["status"] == STATUS_COMPLETE
    assert rights["flags"] == []  # xdxr+funding 对齐，无冲突
    assert "rights_ratio=xdxr" in rights["sources"]
    assert "rights_price=xdxr+funding" in rights["sources"]
    # 列顺序 / DataFrame / flags 串。
    frame = ledger_to_dataframe(rows)
    assert list(frame.columns) == ledger_schema_columns()
    assert set(frame["stock_code"]) == {"600030"}
    assert frame["event_date"].iloc[0] == pd.Timestamp("2022-01-27").date()


def test_rights_xdxr_only_missing_funding_and_missing_price():
    x = [
        _xdxr("600001", "2000-05-29", pg=0.27272, pj=5.5),  # 无 funding：仍可算，标 rights_missing_funding
        _xdxr("600604", "1993-01-01", pg=0.4, pj=0.0),  # 配股价 0 → rights_price_missing/unresolved
    ]
    rows = _by_key(build_action_ledger([], x, []))
    ok = rows[("600001", "2000-05-29")]
    assert ok["rights_ratio"] == pytest.approx(0.27272)
    assert ok["rights_price"] == pytest.approx(5.5)
    assert has_flag(ok, "rights_missing_funding")
    assert ok["status"] == STATUS_COMPLETE
    # 缺配股价：exercise 不可算；lapse 可算。
    res = event_return_factor(ok, 10.0, 8.0)
    assert res.factor == pytest.approx(((1 + 0.27272) * 8.0 - 0.27272 * 5.5) / 10.0, abs=1e-9)
    bad = rows[("600604", "1993-01-01")]
    assert bad["rights_price"] is None or bad["rights_price"] == 0.0
    assert has_flag(bad, "rights_price_missing")
    assert bad["status"] == STATUS_UNRESOLVED
    ex = event_return_factor(bad, 10.0, 8.0, subscription="exercise")
    assert ex.factor is None and ex.unresolved is True
    lapse = event_return_factor(bad, 10.0, 8.0, subscription="lapse")
    assert lapse.factor == pytest.approx(0.8, abs=1e-12) and not lapse.unresolved


def test_funding_only_rights_has_no_ratio_and_is_unresolved():
    f = [_fund("300176", "2026-08-21", 3.36, ann="2026-08-10")]
    rows = build_action_ledger([], [], f)
    assert len(rows) == 1
    ev = rows[0]
    assert ev["rights_ratio"] is None
    assert ev["rights_price"] == pytest.approx(3.36)
    assert ev["rights_source"] == "funding_only"
    assert ev["rights_price_source"] == "funding"
    assert has_flag(ev, "rights_ratio_missing")
    assert ev["status"] == STATUS_UNRESOLVED
    assert str(ev["funding_list_date"]) == "2026-08-21"
    assert event_return_factor(ev, 10.0, 8.0).factor is None
    assert event_return_factor(ev, 10.0, 8.0, subscription="lapse").factor is None


def test_funding_matches_by_nearest_date_within_30_days_and_price_conflict():
    # 早期 funding.list_date 与 xdxr 除权日可差 1–2 天（实测 000001 1994: 07-09 vs 07-11）。
    x = [_xdxr("000001", "1994-07-11", pg=0.1, pj=5.0)]
    f = [_fund("000001", "1994-07-09", 5.0, ann="1994-01-09")]
    rows = build_action_ledger([], x, f)
    ev = rows[0]
    assert str(ev["event_date"]) == "1994-07-11"
    assert "_has_funding" not in ev  # 内部辅助键已在 finalize 剥离
    assert str(ev["funding_list_date"]) == "1994-07-09"
    assert "rights_missing_funding" not in ev["flags"]
    assert ev["rights_price_source"] == "xdxr+funding"
    # 价差 > 0.02 → rights_price_conflict，主值取 xdxr。
    x2 = [_xdxr("600030", "2022-01-27", pg=0.15, pj=14.43)]
    f2 = [_fund("600030", "2022-01-27", 14.80, ann="2022-01-14")]
    ev2 = build_action_ledger([], x2, f2)[0]
    assert has_flag(ev2, "rights_price_conflict")
    assert ev2["rights_price"] == pytest.approx(14.43)  # xdxr 主值
    assert ev2["status"] == STATUS_PROVISIONAL
    res = event_return_factor(ev2, 25.70, 24.15)
    assert res.factor == pytest.approx(0.9964202, abs=1e-6)  # 用 xdxr 14.43
    assert "rights_price_conflict" in res.flags and res.provisional is True


# ── 2. 现金与送转：xdxr-only / 冲突 / 分类 ─────────────────────────
def test_xdxr_only_cash_and_bonus_are_kept():
    rows = build_action_ledger(
        [],
        [
            _xdxr("301321", "2021-05-25", fh=0.50168, sz=0.8),
            _xdxr("301192", "2020-04-16", fh=0.7, sz=0.0),
        ],
        [],
    )
    by = _by_key(rows)
    cash_bonus = by[("301321", "2021-05-25")]
    assert cash_bonus["cash_per_share"] == pytest.approx(0.50168)
    assert cash_bonus["bonus_per_share"] == pytest.approx(0.8)
    assert cash_bonus["dividend_source"] == "xdxr"
    assert cash_bonus["share_source"] == "xdxr"
    assert cash_bonus["share_event_class"] == SHARE_CLASS_XDXR_ONLY_DISTRIBUTION
    assert has_flag(cash_bonus, "xdxr_only_distribution")
    assert cash_bonus["status"] == STATUS_PROVISIONAL
    assert share_event_included(cash_bonus, "verified_only") is True
    # 配股之外，TR 默认计入 xdxr-only 现金+送转。
    res = event_return_factor(cash_bonus, 10.0, 6.0)
    assert res.factor == pytest.approx((1.8 * 6.0 + 0.50168) / 10.0, abs=1e-9)
    assert res.provisional is True
    cash_only = by[("301192", "2020-04-16")]
    assert cash_only["cash_per_share"] == pytest.approx(0.7)
    assert cash_only["bonus_per_share"] == 0.0
    assert cash_only["share_event_class"] == SHARE_CLASS_NONE
    assert has_flag(cash_only, "cash_only_from_xdxr")
    assert cash_only["status"] == STATUS_COMPLETE


def test_share_reform_and_restructuring_classification_excluded_by_default():
    rows = build_action_ledger(
        [],
        [
            _xdxr("000006", "2006-01-12", fh=0.0, sz=0.2),       # 2005–2013 → 疑似股改对价
            _xdxr("000981", "2022-02-25", fh=0.0, sz=1.2291),    # 2014+ → 疑似重整/未分类
            _xdxr("000001", "1991-05-02", fh=0.0, sz=0.4),       # 1991 纯送股 → 未分类（不在股改窗）
        ],
        [],
    )
    by = _by_key(rows)
    reform = by[("000006", "2006-01-12")]
    assert reform["share_event_class"] == SHARE_CLASS_SHARE_REFORM
    assert has_flag(reform, "share_event_unclassified") and has_flag(reform, "share_reform_suspected")
    assert reform["status"] == STATUS_PROVISIONAL
    assert reform["bonus_per_share"] == pytest.approx(0.2)
    assert share_event_included(reform, "verified_only") is False
    assert share_event_included(reform, "include_share_reform") is True
    restructure = by[("000981", "2022-02-25")]
    assert restructure["share_event_class"] == SHARE_CLASS_RESTRUCTURING
    assert has_flag(restructure, "restructuring_suspected")
    assert share_event_included(restructure, "include_share_reform") is False
    assert share_event_included(restructure, "include_all") is True
    old = by[("000001", "1991-05-02")]
    assert old["share_event_class"] == SHARE_CLASS_RESTRUCTURING
    assert old["cash_per_share"] == 0.0
    assert old["bonus_per_share"] == pytest.approx(0.4)
    # 默认 verified_only 排除；factor 为去掉送股的 (P_ex+D)/P_prev。
    d = event_return_factor(reform, 4.27, 4.80)
    assert d.factor == pytest.approx(4.80 / 4.27, abs=1e-12)
    assert d.excluded_share_units == pytest.approx(0.2)
    assert "share_event_excluded_by_policy" in d.flags
    inc = event_return_factor(reform, 4.27, 4.80, share_event_policy="include_share_reform")
    assert inc.factor == pytest.approx(1.2 * 4.80 / 4.27, abs=1e-9)
    assert inc.excluded_share_units == 0.0 and inc.provisional is True


def test_cash_source_conflict_tenfold_keeps_both_raw_and_prefers_dividends():
    # 600642 2000-07-20：dividends 0.25（CNINFO=10派2.5元，东财/Sina 一致）；xdxr 0.025（少 10 倍）。
    rows = build_action_ledger(
        [_div("600642", "2000-07-20", dps=0.25, ann="2000-07-17")],
        [_xdxr("600642", "2000-07-20", fh=0.025)],
    )
    ev = rows[0]
    assert ev["cash_per_share"] == pytest.approx(0.25)
    assert ev["xdxr_fenhong"] == pytest.approx(0.025)
    assert ev["div_dividend_per_share"] == pytest.approx(0.25)
    assert has_flag(ev, "cash_source_conflict")
    assert ev["status"] == STATUS_PROVISIONAL
    assert ev["dividend_source"] == "dividends"
    assert "cash=dividends" in ev["sources"]
    # 000726 跨源冲突：dividends .477 vs xdxr .037。
    rows2 = build_action_ledger(
        [_div("000726", "2001-05-24", dps=0.477, transfer=0.3, ann="2001-05-17")],
        [_xdxr("000726", "2001-05-24", fh=0.037, sz=0.3)],
    )
    ev2 = rows2[0]
    assert ev2["cash_per_share"] == pytest.approx(0.477)
    assert ev2["xdxr_fenhong"] == pytest.approx(0.037)
    assert has_flag(ev2, "cash_source_conflict")
    assert ev2["share_source"] == "dividends" and ev2["share_event_class"] == SHARE_CLASS_DISTRIBUTION
    assert ev2["flags"].count("share_source_conflict") == 0  # 送转一致（.3）


def test_share_source_conflict_and_xdxr_only_share():
    # 送转冲突：dividends B=.2 T=.3；xdxr song=.4（早期源差异）。
    rows = build_action_ledger(
        [_div("000615", "1994-04-29", dps=0.05, stock=0.2, transfer=0.3)],
        [_xdxr("000615", "1994-04-29", fh=0.05, sz=0.4)],
    )
    ev = rows[0]
    assert has_flag(ev, "share_source_conflict")
    assert ev["bonus_per_share"] == pytest.approx(0.2)
    assert ev["transfer_per_share"] == pytest.approx(0.3)
    assert ev["xdxr_songzhuangu"] == pytest.approx(0.4)
    assert ev["status"] == STATUS_PROVISIONAL
    assert ev["share_event_class"] == SHARE_CLASS_DISTRIBUTION
    default = event_return_factor(ev, 10.0, 7.0)
    assert default.factor == pytest.approx((1.5 * 7.0 + 0.05) / 10.0, abs=1e-12)
    xdxr = event_return_factor(ev, 10.0, 7.0, conflict_policy="prefer_xdxr")
    assert xdxr.factor == pytest.approx((1.4 * 7.0 + 0.05) / 10.0, abs=1e-12)
    # dividends 行有现金但无送转，xdxr 单独给 songzhuangu → 不可拆分，全记 bonus + 未分类。
    rows2 = build_action_ledger(
        [_div("000001", "1991-05-02", dps=0.3)],
        [_xdxr("000001", "1991-05-02", fh=0.3, sz=0.4)],
    )
    ev2 = rows2[0]
    assert has_flag(ev2, "share_only_from_xdxr") and has_flag(ev2, "share_event_unclassified")
    assert ev2["bonus_per_share"] == pytest.approx(0.4) and ev2["transfer_per_share"] == 0.0
    assert ev2["share_event_class"] == SHARE_CLASS_XDXR_ONLY_SHARE
    assert ev2["status"] == STATUS_PROVISIONAL
    assert share_event_included(ev2, "verified_only") is False
    assert share_event_included(ev2, "include_share_reform") is False  # 只有 include_all 计入该类别
    assert share_event_included(ev2, "include_all") is True


# ── 3. quarantine 占位日 ────────────────────────────────────────────
def test_quarantine_placeholder_only_and_overlap():
    rows = build_action_ledger(
        [_div("600030", "2020-03-31", dps=0.2)],  # 真实事件
        [],
        [],
        [
            _quar("600030", "2019-12-31", 0.5),
            _quar("600030", "2020-03-31", 0.2),  # 与真实事件同日（实测 2 行 overlap）
        ],
    )
    by = _by_key(rows)
    q = by[("600030", "2019-12-31")]
    assert q["status"] == STATUS_QUARANTINED
    assert q["share_event_class"] == SHARE_CLASS_QUARANTINED
    assert has_flag(q, "placeholder_ex_date")
    assert q["quarantine_reason"] == "source_coverage_gap"
    assert q["cash_per_share"] == pytest.approx(0.5)
    assert event_is_applicable(q) is False
    f = event_return_factor(q, 10.0, 9.5)
    assert f.factor is None and f.unresolved is True and f.partial is True
    real = by[("600030", "2020-03-31")]
    assert real["status"] == STATUS_COMPLETE
    assert has_flag(real, "quarantine_overlap")
    assert event_is_applicable(real) is True
    assert real["cash_per_share"] == pytest.approx(0.2)


# ── 4. 汇总 ────────────────────────────────────────────────────────
def test_summarize_ledger():
    rows = build_action_ledger(
        [_div("600030", "2022-08-26", dps=0.54)],
        [_xdxr("600030", "2022-01-27", pg=0.15, pj=14.43)],
        [_fund("600030", "2022-01-27", 14.43, ann="2022-01-14")],
        [_quar("600030", "2021-12-31", 0.5)],
    )
    s = summarize_ledger(rows)
    assert s["events"] == 3
    assert s["stocks"] == 1
    assert s["status"] == {"complete": 2, "quarantined": 1}
    assert s["rights_events"] == 1
    assert s["unresolved_stocks"] == []
    assert s["quarantined_only_stocks"] == ["600030"]
    assert s["flags"]["placeholder_ex_date"] == 1


# ── 5. staging 构建端到端（临时 DuckDB，不碰正式库）───────────────
_MINIMAL_SCHEMA = """
CREATE TABLE dividends (
    stock_code VARCHAR, ex_date DATE, announcement_date DATE,
    dividend_per_share DOUBLE, stock_dividend DOUBLE, transfer_share DOUBLE,
    rights_issue DOUBLE, rights_issue_price DOUBLE
);
CREATE TABLE dividends_quarantine (
    stock_code VARCHAR, ex_date DATE, announcement_date DATE,
    dividend_per_share DOUBLE, stock_dividend DOUBLE, transfer_share DOUBLE,
    rights_issue DOUBLE, rights_issue_price DOUBLE, quarantine_reason VARCHAR
);
CREATE TABLE xdxr (
    stock_code VARCHAR, event_date DATE, category INTEGER,
    fenhong DOUBLE, songzhuangu DOUBLE, peigu DOUBLE, peigujia DOUBLE
);
CREATE TABLE funding_events (
    stock_code VARCHAR, event_type VARCHAR, announce_date DATE, list_date DATE,
    issue_price DOUBLE, issue_shares DOUBLE, raise_funds DOUBLE
);
CREATE TABLE stock_meta (
    stock_code VARCHAR, name VARCHAR, listing_date DATE, is_listed BOOLEAN
);
CREATE TABLE price_daily_raw (
    stock_code VARCHAR, trade_date DATE, close DOUBLE, volume DOUBLE
);
CREATE TABLE price_daily_qfq (
    stock_code VARCHAR, trade_date DATE, close DOUBLE
);
"""


@pytest.fixture
def mini_db(tmp_path: Path):
    db_path = tmp_path / "mini.duckdb"
    con = duckdb.connect(str(db_path))
    con.execute(_MINIMAL_SCHEMA)
    con.execute("INSERT INTO dividends VALUES ('600030','2022-08-26','2022-08-19',0.54,NULL,NULL,NULL,NULL)")
    con.execute("INSERT INTO dividends VALUES ('600030','2026-06-10','2026-06-04',0.41,NULL,NULL,NULL,NULL)")
    con.execute("INSERT INTO xdxr VALUES ('600030','2022-08-26',1,0.54,0.0,0.0,0.0)")
    con.execute("INSERT INTO xdxr VALUES ('600030','2026-06-10',1,0.41,0.0,0.0,0.0)")
    con.execute("INSERT INTO xdxr VALUES ('600030','2022-01-27',1,0.0,0.0,0.15,14.43)")
    con.execute("INSERT INTO funding_events VALUES ('600030','rights','2022-01-14','2022-01-27',14.43,1552021645.0,22395672337.35)")
    con.execute("INSERT INTO price_daily_raw VALUES ('600030','2022-01-26',25.70,NULL)")
    con.execute("INSERT INTO price_daily_raw VALUES ('600030','2022-01-27',24.15,224922039.0)")
    con.execute("INSERT INTO price_daily_raw VALUES ('600030','2022-08-25',20.12,1000000.0)")
    con.execute("INSERT INTO price_daily_raw VALUES ('600030','2022-08-26',19.40,1000000.0)")
    con.execute("INSERT INTO price_daily_raw VALUES ('600030','2026-06-09',26.00,1000000.0)")
    con.execute("INSERT INTO price_daily_raw VALUES ('600030','2026-06-10',25.66,1000000.0)")
    con.execute("INSERT INTO stock_meta VALUES ('600030','中信证券','2003-01-06',TRUE)")
    con.execute("INSERT INTO stock_meta VALUES ('600001','邯郸钢铁','1998-01-22',FALSE)")
    con.execute("INSERT INTO price_daily_qfq VALUES ('600030','2022-01-26',21.5683652)")
    con.execute("INSERT INTO price_daily_qfq VALUES ('600030','2022-01-27',21.49714665)")
    yield con
    con.close()


def test_build_script_stages_parquet_readable_and_stats(mini_db, tmp_path: Path):
    out_dir = tmp_path / "actions-return-staging-test"
    stats = build_mod.build(mini_db, out_dir, write=True)
    assert (out_dir / "corporate_action_ledger.parquet").exists()
    assert (out_dir / "terminal_flags.parquet").exists()
    assert (out_dir / "build_stats.json").exists()
    assert (out_dir / "sample_ledger_600030.json").exists()
    assert stats["sources"]["dividends_rows"] == 2
    assert stats["sources"]["xdxr_cat1_rows"] == 3
    assert stats["sources"]["funding_rights_rows"] == 1
    assert stats["ledger"]["events"] == 3
    assert stats["ledger"]["status"] == {"complete": 3}
    assert stats["regression"]["all_pass"] is True
    passed_codes = {(c["code"], c["event_date"]) for c in stats["regression"]["checks"] if c["pass"]}
    assert ("600030", "2022-01-27") in passed_codes
    assert ("600030", "2022-08-26") in passed_codes
    assert stats["coverage"]["stocks_with_raw_price"] == 1
    assert stats["coverage"]["stocks_with_price_and_ledger_events"] == 1
    assert stats["coverage"]["stocks_with_unresolved_events"] == 0
    assert stats["terminal"]["rows"] == 1
    assert stats["terminal"]["with_local_price"] == 0
    tf = pd.read_parquet(out_dir / "terminal_flags.parquet")
    assert list(tf["stock_code"]) == ["600001"]
    assert tf.iloc[0]["settlement_status"] == "delist_settlement_missing"
    assert "delist_settlement_missing" in tf.iloc[0]["flags"]
    assert "no_local_raw_price" in tf.iloc[0]["flags"]

    ledger = load_ledger_parquet(str(out_dir / "corporate_action_ledger.parquet"))
    assert len(ledger) == 3
    assert set(ledger.columns) == set(ledger_schema_columns())
    rights = ledger[ledger["event_date"] == pd.Timestamp("2022-01-27").date()].iloc[0]
    assert rights["rights_ratio"] == pytest.approx(0.15)
    assert rights["rights_price"] == pytest.approx(14.43)
    assert rights["status"] == "complete"
    # 600030 全序列在样本库上可算（only 4 条原始价，无停牌行）。
    demo = stats["regression"]["series_demo"]["600030"]["verified_only"]
    assert demo["completion_status"] == "complete"
    assert demo["settled"] is False and demo["total_return"] is None
    assert demo["mark_return"] is not None


def test_build_script_cli_rejects_missing_db(tmp_path: Path, capsys):
    rc = build_mod.main(["--db", str(tmp_path / "nope.duckdb"), "--out-dir", str(tmp_path / "out")])
    assert rc == 2
    assert "DB not found" in capsys.readouterr().err


def test_build_does_not_write_when_write_false(mini_db, tmp_path: Path):
    out_dir = tmp_path / "no-write"
    stats = build_mod.build(mini_db, out_dir, write=False)
    assert stats["wrote"] is None
    assert not out_dir.exists()
