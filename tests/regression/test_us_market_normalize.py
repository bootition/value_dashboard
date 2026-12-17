"""US market normalization regression tests (task-24, 2026-12-17).

Two layers:
1. Pure function tests for ``app.core.us_market_normalize`` (no data needed):
   security typing, symbol#cik identity, split/spin/dividend semantics, version
   classification, SEC filing certification, half-open index membership.
2. Data-contract tests against the generated ``us-normalized/`` staging; they
   skip cleanly when the local-only staging is absent (fresh clone).

Key facts pinned here (evidence in us-normalized/README.md):
* financials/us.available == SEC acceptanceDateTime; 32 CIKs are ET wall-clock
  (UTC-4/-5) and are corrected using the SEC acceptance time recorded in the
  staging; every row is available-certified.
* kline is RAW (AAPL 499.23 -> 129.04 at the 2020-08-31 4:1 split).
* non-spin splits are share multipliers; spin=True numerator is a price/TR
  adjustment factor, NOT shares.
* dividends are as-declared cash per share on the ex-date; metrics/events TTM
  is on latest split basis.
* shares are restated to latest split basis while prices are raw.
* index membership is normalized to half-open [start, end).
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib

import pytest

from app.core.us_market_normalize import (
    US_MARKET_CUTOFF_TS,
    ciks_segment_dates,
    classify_security,
    index_member_half_open,
    is_common_stock_security,
    is_member_on,
    is_open_ciks_segment,
    match_sec_filing,
    name_security_type,
    normalize_dividend,
    normalize_split,
    primary_symbol,
    revision_kind,
    spin_factor_validation,
    split_adjusted_share_to_raw,
    strip_delist_suffix,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]
STAGING = ROOT / ".planning" / "2026-12-17-global-market" / "us-normalized"
SUMMARY_PATH = STAGING / "summary.json"


# ---------------------------------------------------------------------------
# pure functions
# ---------------------------------------------------------------------------
def test_strip_delist_suffix():
    assert strip_delist_suffix("ATHX-202310") == ("ATHX", "202310")
    assert strip_delist_suffix("AAPL") == ("AAPL", None)
    assert strip_delist_suffix("BRK-B") == ("BRK-B", None)
    assert strip_delist_suffix("SPWR-202408") == ("SPWR", "202408")


def test_name_security_type():
    assert name_security_type("Apple Inc. Common Stock") == "common"
    assert name_security_type("Arbor Realty Trust 6.375% Series D Cumulative Redeemable Preferred Stock") == "preferred"
    assert name_security_type("Ares Acquisition Corporation III Redeemable warrants") == "warrant"
    assert name_security_type("Ares Acquisition Corporation III Units, each consisting of one Class A ordinary share") == "unit"
    assert name_security_type("AllianceBernstein Holding L.P.  Units") == "common"  # listed LP units, not SPAC unit
    assert name_security_type("Apogee Acquisition Corp - Rights") == "right"
    assert name_security_type("Abacus Global Management, Inc. 9.875% Fixed Rate Senior Notes due 2028") == "note"
    assert name_security_type(None) == "unclassified"


def test_classify_security_evidence_order():
    # profile.isEtf wins over any name
    assert classify_security("SPY", "SPDR S&P 500 ETF Trust", True) == ("etf", "profile_isetf")
    # profile name non-common wins
    assert classify_security("BAC-PE", "Bank of America Corporation Depositary Sh repstg 1/1000th Perp Pfd Ser E", False) == ("preferred", "profile_name")
    # plain ticker with CIK -> common (heuristic); plain ticker without any evidence -> unclassified
    assert classify_security("AABA", None, None, has_ciks_identity=True) == ("common", "ciks_plain_symbol")
    assert classify_security("AABA", None, None, has_ciks_identity=False) == ("unclassified", "no_profile_no_cik")
    # ticker suffix evidence on delisted names
    assert classify_security("CANO-WT") == ("warrant", "symbol_suffix")
    assert classify_security("DMYY-UN") == ("unit", "symbol_suffix")
    assert classify_security("AEL-PA") == ("preferred", "symbol_suffix")
    assert classify_security("ATHX-202310", None, None, has_ciks_identity=True) == ("common", "ciks_plain_symbol")
    assert classify_security("BRK-B", None, None, has_ciks_identity=True)[0] == "common"


def test_is_common_stock_security_strict():
    assert is_common_stock_security("common") is True
    for t in ("etf", "preferred", "warrant", "right", "unit", "note", "unclassified"):
        assert is_common_stock_security(t) is False


def test_primary_symbol_prefers_common():
    types = {"ACGL": "common", "ACGLN": "preferred", "ACGLO": "preferred"}
    assert primary_symbol(["ACGLN", "ACGLO", "ACGL"], types) == "ACGL"
    assert primary_symbol(["GOOGL", "GOOG"], {"GOOG": "common", "GOOGL": "common"}) == "GOOG"
    assert primary_symbol([], {}) is None


def test_dividend_normalization_and_cleaning():
    d = normalize_dividend(
        ex_date=dt.date(2020, 8, 7), symbol="AAPL", dividend=0.82, special=False,
        announce_date=dt.date(2020, 7, 30), pay_date=dt.date(2020, 8, 13),
    )
    assert d["event_date"] == dt.date(2020, 8, 7)
    assert d["cash_per_share"] == 0.82  # as-declared, PRE 4:1 split
    assert d["action_type"] == "cash_dividend"
    assert d["is_special"] is False and d["is_future"] is False
    assert d["pay_after_ex"] is True and d["announce_available"] is True
    # 0001-01-01 announce sentinel is cleaned to None
    d2 = normalize_dividend(
        ex_date=dt.date(2025, 1, 2), symbol="X", dividend=0.1, special=True,
        announce_date=dt.date(1, 1, 1), pay_date=None,
    )
    assert d2["announce_date"] is None and d2["announce_available"] is False
    assert d2["is_special"] is True
    # future-dated scheduled dividends are flagged, not silently dropped
    d3 = normalize_dividend(
        ex_date=dt.date(2027, 1, 15), symbol="X", dividend=0.1, special=False,
        announce_date=None, pay_date=None,
    )
    assert d3["is_future"] is True


def test_split_normalization_standard_and_reverse():
    aapl = normalize_split(ex_date=dt.date(2020, 8, 31), symbol="AAPL", numerator=4.0, denominator=1.0, spin=False)
    assert aapl["action_type"] == "forward_split"
    assert aapl["share_multiplier"] == 4.0 and aapl["spin_price_factor"] is None
    aa = normalize_split(ex_date=dt.date(2016, 10, 6), symbol="AA", numerator=0.3333333333333333, denominator=1.0, spin=False)
    assert aa["action_type"] == "reverse_split" and aa["share_multiplier"] == pytest.approx(1 / 3)
    bad = normalize_split(ex_date=dt.date(2020, 1, 1), symbol="X", numerator=None, denominator=1.0, spin=False)
    assert bad["action_type"] == "split_invalid" and bad["share_multiplier"] is None


def test_spin_is_price_factor_not_shares():
    sp = normalize_split(ex_date=dt.date(2020, 12, 15), symbol="AIV", numerator=8.529761904761905, denominator=1.0, spin=True)
    assert sp["action_type"] == "spin_adjustment"
    assert sp["share_multiplier"] == 1.0  # NOT 8.53 shares
    assert sp["spin_price_factor"] == pytest.approx(8.529761904761905)
    assert sp["tr_adjustment_kind"] == "price_factor"
    # AIV 2020-12-15 raw: prev close 40.34, ex close 5.04 -> observed ratio ~8.0, within 25% of numerator
    st, obs = spin_factor_validation(sp["numerator"], 40.34, 5.04)
    assert st == "consistent" and obs == pytest.approx(8.003968)
    # a mismatch must fail closed (e.g. ENOV-like 0.554 vs 1.637)
    assert spin_factor_validation(1.637, 39.06, 70.45)[0] == "mismatch"
    assert spin_factor_validation(1.2, None, 10.0) == ("no_bars", None)


def test_revision_kind_uses_effective_form():
    assert revision_kind(None, 100.0, "10-K", True) == "initial"
    assert revision_kind(100.0, 100.0, "10-K", False) == "repeat_disclosure"
    assert revision_kind(100.0, 100.0, "10-K/A", False) == "amendment_same_value"
    assert revision_kind(100.0, 90.0, "10-K", False) == "restated_value"
    assert revision_kind(100.0, 90.0, "10-Q/A", False) == "amendment_changed"
    # numeric tolerance: same value with float noise is not a restatement
    assert revision_kind(1.0, 1.0 + 1e-12, "10-K", False) == "repeat_disclosure"


def _sec(**kw):
    base = {
        "cik": "0000320193", "form": "10-Q", "acceptance_at": dt.datetime(2026, 1, 30, 11, 1, 32),
        "filing_date": "2026-01-30", "report_date": "2025-12-27",
    }
    base.update(kw)
    return base


def test_match_sec_filing_certification_levels():
    avail = dt.datetime(2026, 1, 30, 11, 1, 32)
    ok = match_sec_filing(available_at=avail, cik="0000320193", form="10-Q", sec=_sec())
    assert ok["certified"] is True and ok["cert_status"] == "certified_exact_acceptance"
    # CIK mismatch: same accn + acceptance time but AlphaPilot points at a successor CIK
    bad_cik = match_sec_filing(available_at=avail, cik="0001716558", form="10-Q", sec=_sec(cik="0001562401"))
    assert bad_cik["certified"] is False
    assert bad_cik["sec_available_exact_match"] is True
    assert bad_cik["cert_status"] == "cik_mismatch_exact_acceptance"
    # AlphaPilot labels an amendment as original: acceptance exact, form differs
    bad_form = match_sec_filing(available_at=avail, cik="0000320193", form="10-Q", sec=_sec(form="10-Q/A"))
    assert bad_form["certified"] is False
    assert bad_form["cert_status"] == "form_mismatch_exact_acceptance"
    # ET wall-clock row: 4h earlier than SEC acceptance, same date
    et = match_sec_filing(available_at=dt.datetime(2026, 1, 30, 7, 1, 32), cik="0000320193", form="10-Q", sec=_sec())
    assert et["certified"] is False and et["cert_status"] == "date_only_match"
    # unknown accession
    none = match_sec_filing(available_at=avail, cik="0000320193", form="10-Q", sec=None)
    assert none["certified"] is False and none["cert_status"] == "accn_not_in_sec_index"


def test_index_membership_half_open_replacement_day():
    row = {"start": dt.date(2021, 8, 30), "end": dt.date(2026, 12, 4)}  # TECH removed effective 2026-12-04
    assert index_member_half_open(row["start"], row["end"]) == (row["start"], row["end"])
    assert is_member_on(row, dt.date(2026, 12, 3)) is True
    assert is_member_on(row, dt.date(2026, 12, 4)) is False  # removal-effective date excluded
    assert is_member_on({"start": dt.date(2026, 12, 4), "end": None}, dt.date(2026, 12, 4)) is True  # RKT in
    assert is_member_on({"start": dt.date(2021, 8, 30), "end": None}, dt.date(2030, 1, 1)) is True


def test_ciks_segment_and_open_cutoff():
    assert is_open_ciks_segment(dt.datetime(2026, 12, 16, 0, 0)) is True
    assert is_open_ciks_segment(dt.datetime(2026, 12, 15, 0, 0)) is False
    # AAMI changes CIK at 22:07:45 -> first segment owns 2019-08-08, next starts 2019-08-09
    assert ciks_segment_dates(dt.datetime(2016, 1, 4, 0, 0), dt.datetime(2019, 8, 8, 22, 7, 45)) == (dt.date(2016, 1, 4), dt.date(2019, 8, 8))
    assert ciks_segment_dates(dt.datetime(2019, 8, 8, 22, 7, 46), dt.datetime(2026, 12, 16, 0, 0)) == (dt.date(2019, 8, 9), None)
    # active row at cutoff is open-ended (filings after 2026-12-16 must still map)
    assert is_open_ciks_segment(US_MARKET_CUTOFF_TS) is True


def test_shares_latest_split_basis_conversion():
    # AAPL 2015-01-29 shares/us = 23,372,328,000 = 5,843,082,000 as-traded x 4 (2020 4:1 split)
    raw = split_adjusted_share_to_raw(23_372_328_000.0, 4.0)
    assert raw == pytest.approx(5_843_082_000.0)
    # TSLA 2015 = 125.9M as-traded x 5 (2020) x 3 (2022) = 1,889,205,000
    assert split_adjusted_share_to_raw(1_889_205_000.0, 15.0) == pytest.approx(125_947_000.0)
    assert split_adjusted_share_to_raw(None, 4.0) is None


# ---------------------------------------------------------------------------
# data-contract tests (skip when staging absent)
# ---------------------------------------------------------------------------
pytestmark_staging = pytest.mark.skipif(not SUMMARY_PATH.exists(), reason="us-normalized staging not built locally")


def _pq_con(name: str):
    """Open a parquet staging file as a DuckDB view named ``t``."""
    import duckdb

    con = duckdb.connect()
    p = (STAGING / name).as_posix()
    con.execute(f"CREATE VIEW t AS SELECT * FROM read_parquet('{p}')")
    return con


def _summary() -> dict:
    return json.loads(SUMMARY_PATH.read_text(encoding="utf-8"))


@pytestmark_staging
def test_staging_summary_counts_and_certification():
    s = _summary()
    fo = s["financial_observation"]
    assert fo["rows"] == 8_374_097
    assert fo["available_certified_rows"] == fo["rows"]  # every row is SEC-explained
    assert fo["pit_usable_rows"] == fo["rows"] - fo["cik_mismatch_rows"]
    assert fo["cik_mismatch_rows"] == 533
    assert fo["cik_mismatch_accns"] == 18
    assert fo["cik_mismatch_pairs_count"] == 1
    assert fo["tz_corrected_rows"] == 19_876 + 10_472
    assert fo["form_corrected_rows"] == 12_760
    assert fo["certified_rows"] == 8_330_456
    assert fo["tz_anomaly_ciks"] == 32
    assert len(fo["cik_mismatch_pairs"]) == 1
    assert fo["cik_mismatch_pairs"][0][0] == "0001716558" and fo["cik_mismatch_pairs"][0][1] == "0001562401"
    assert fo["acceptance_mismatch_rows"] == 0
    assert fo["groups_with_restatement"] > 0
    # additions: initial + repeat + restated + amendments all represented
    assert set(fo["by_revision_kind"]) == {"initial", "restated_value", "amendment_changed"}
    assert fo["by_revision_kind"]["restated_value"] == 671_446
    assert fo["by_revision_kind"]["amendment_changed"] == 35_153
    assert fo["groups_with_restatement"] == 618_607
    assert s["price_daily"]["rows"] == 25_622_401
    assert s["price_daily"]["symbols"] == 22_903
    assert s["price_daily"]["adjustflag"].startswith("raw")
    assert s["price_daily"]["duplicate_symbol_date"] == 0
    assert s["price_daily"]["nonpositive_ohlc"] == 0
    assert s["securities"]["rows"] == 23_142
    assert s["securities"]["is_common_stock"] == 10_513
    assert s["securities"]["etf"] == 7_383
    assert s["index_members"]["by_index"] == {"sp500": 739, "nasdaq100": 213, "dowjones": 40}
    assert s["index_members"]["members_half_open_on_dates"]["2026-12-16"] == {"sp500": 503, "nasdaq100": 101, "dowjones": 30}
    assert s["index_members"]["members_half_open_on_dates"]["2016-01-04"] == {"sp500": 505, "nasdaq100": 105, "dowjones": 30}
    assert s["splits"]["spin_rows"] == 130
    assert s["splits"]["spin_mismatch"] == 3
    assert s["splits"]["observed_consistent_non_spin"] == 3_738
    assert s["dividends"]["rows"] == 334_222
    assert s["dividends"]["special_true_rows"] == 1_619
    assert s["shares"]["shares_basis"].startswith("split_adjusted_to_latest")
    assert s["fundamentals_daily"]["midnight_date_only_rows"] == 977_257
    assert s["fundamentals_daily"]["sec_acceptance_exact_rows"] == 227_149
    assert s["metrics_ttm"]["is_point_in_time"] is False
    assert s["benchmark"]["available_index_series"] is None
    assert len(s["benchmark"]["proxies"]) == 3
    assert len(s["index_members"]["symbols_without_kline_price"]) == 16
    assert "SBNY" in s["index_members"]["symbols_without_kline_price"]


@pytestmark_staging
def test_staging_price_raw_split_and_dividends():
    con = _pq_con("price_daily.parquet")
    aapl = con.execute(
        "select date, close from t where symbol='AAPL' and date in (date '2020-08-28', date '2020-08-31') order by date"
    ).fetchall()
    con.close()
    assert [str(r[0]) for r in aapl] == ["2020-08-28", "2020-08-31"]
    assert aapl[0][1] == pytest.approx(499.23)  # raw pre-split
    assert aapl[1][1] == pytest.approx(129.04)  # raw post-split
    # as-traded dividend before 4:1 split is 0.82, after is 0.205 -> dividends are as-declared
    dcon = _pq_con("dividends.parquet")
    div = dcon.execute(
        "select event_date, cash_per_share from t where symbol='AAPL' and event_date in (date '2020-08-07', date '2020-11-06') order by event_date"
    ).fetchall()
    dcon.close()
    assert [float(r[1]) for r in div] == [pytest.approx(0.82), pytest.approx(0.205)]


@pytestmark_staging
def test_staging_financial_availability_examples():
    con = _pq_con("financial_observation.parquet")
    # Apple 2026 10-K: available = SEC acceptance 2026-11-03 13:05:15
    row = con.execute(
        "select accn, form_effective, available, available_at, certified, pit_usable, filing_date from t "
        "where cik='0000320193' and accn='0000320193-26-000026' limit 1"
    ).fetchone()
    assert row[1] == "10-K"
    assert str(row[3]) == "2026-11-03 13:05:15"
    assert row[4] is True and row[5] is True
    # 6-K accepted 2026-01-01T02:58:12Z although SEC filingDate is 2026-01-02
    row2 = con.execute(
        "select available_at, filing_date, available_tz_offset_hours, certified from t "
        "where accn='0001213900-25-127237' limit 1"
    ).fetchone()
    assert str(row2[0]) == "2026-01-01 02:58:12"
    assert str(row2[1]) == "2026-01-02"
    assert row2[2] == 0
    # ET wall-clock CIK 0001041061: raw available 14:14:29, UTC availability 18:14:29 (+4h)
    row3 = con.execute(
        "select available, available_at, available_tz_offset_hours, certified, pit_usable from t "
        "where accn='0001041061-09-000240' limit 1"
    ).fetchone()
    assert str(row3[0]) == "2009-10-13 14:14:29"
    assert str(row3[1]) == "2009-10-13 18:14:29"
    assert row3[2] == 4
    assert row3[3] is False and row3[4] is True  # metadata strict false, PIT usable after SEC correction
    # SEC form correction: AlphaPilot says 10-Q, SEC says 10-Q/A -> form_effective = 10-Q/A
    row4 = con.execute(
        "select form, form_effective, sec_form_matches, certified, pit_usable from t "
        "where accn='0001591763-14-000019' limit 1"
    ).fetchone()
    assert row4[0] == "10-Q" and row4[1] == "10-Q/A" and row4[2] is False and row4[3] is False and row4[4] is True
    con.close()


@pytestmark_staging
def test_staging_actions_and_index():
    con = _pq_con("corporate_actions.parquet")
    # AAPL 4:1 split: share_multiplier 4, TR price factor 4
    s = con.execute(
        "select action_type, share_multiplier, tr_price_factor, numerator, denominator from t "
        "where symbol='AAPL' and event_date=date '2020-08-31' and action_type like '%split%'"
    ).fetchone()
    assert s[0] == "forward_split" and s[1] == 4.0 and s[2] == 4.0
    # spin AIV: share_multiplier 1, spin factor ~8.53
    sp = con.execute(
        "select action_type, share_multiplier, spin_price_factor from t where symbol='AIV' and event_date=date '2020-12-15'"
    ).fetchone()
    assert sp[0] == "spin_adjustment" and sp[1] == 1.0 and abs(sp[2] - 8.5297619) < 1e-6
    con.close()
    icon = _pq_con("index_members.parquet")
    # half-open: TECH (end 2026-12-04) out on 12-04; RKT starts 12-04
    tech = icon.execute("select valid_to_exclusive from t where index='sp500' and symbol='TECH'").fetchone()
    rkt = icon.execute("select valid_from from t where index='sp500' and symbol='RKT'").fetchone()
    assert str(tech[0]) == "2026-12-04" and str(rkt[0]) == "2026-12-04"
    icon.close()


@pytestmark_staging
def test_duckdb_if_present_is_independent():
    db = STAGING / "us-market.duckdb"
    if not db.exists():
        pytest.skip("us-market.duckdb not built yet")
    import duckdb

    con = duckdb.connect(str(db), read_only=True)
    counts = {t: con.execute(f"select count(*) from {t}").fetchone()[0] for t in ["securities", "price_daily", "financial_observation", "corporate_actions", "index_members"]}
    meta = dict(con.execute("select key, value from _us_meta").fetchall())
    con.close()
    assert counts["price_daily"] == 25_622_401
    assert counts["financial_observation"] == 8_374_097
    assert meta["independent_from_a_share_db"] == "true"
