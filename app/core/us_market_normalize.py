"""Pure normalization primitives for AlphaPilot's free US market opendata.

This module owns the *decisions* (unit and time semantics, split/spin/dividend
normalization, revision classification and SEC filing certification).  The
heavy lifting lives in ``scripts/build_us_market_library.py``.  Keeping the
decisions pure makes them testable without the multi-GB staging data.

Key findings encoded here (evidence: ``.planning/2026-12-17-global-market/
us-normalized/README.md`` and ``summary.json``):

* ``financials/us.available`` is the SEC EDGAR ``acceptanceDateTime`` (UTC,
  second precision), NOT a period end or a vendor capture time.  Verified
  against SEC submissions for Apple 2009/2026 and by 81,139
  share_classes<->financials rows matching to the second.
* ``kline/us`` prices are **as-traded raw** (not split adjusted).  AAPL closed
  499.23 on 2020-08-28 and 129.04 on 2020-08-31 (4:1 split).
* ``splits/us`` non-spin ``numerator/denominator`` is the share multiplier
  (4.0 = 4-for-1; 0.3333 = 1-for-3 reverse).  ``spin=True`` rows are a
  **price/total-return adjustment factor** (observed prev_close/ex_close
  median ratio is within 0.7% of ``numerator``); they are NOT share counts or
  bonus shares.  Fail-closed when the factor disagrees with observed prices.
* ``dividends/us.dividend`` is USD per share, ``date`` is the ex-date, and the
  values are as-declared (pre-split for dividends before a split).  Trailing
  365-day sums reproduce ``metrics_ttm.dividend_yield * close`` exactly.
* ``shares/us.shares`` and ``fundamentals/1d/us.shares_out`` are restated to
  the **latest split basis** (AAPL 2015 = 5.84B x 4 = 23.37B), while kline is
  raw.  Do not multiply raw close by split-adjusted shares to get historical
  market cap.
* ``profile/us.isActivelyTrading`` is a current snapshot: delisted common
  stocks are simply absent; only inactive ETFs are marked False.
"""
from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable, Mapping
from typing import Any

# Last daily bar in AlphaPilot kline/1d/us (2026-12-16); all tables are pulled
# on 2026-12-17 and some (dividends/earnings) carry scheduled future dates.
US_MARKET_CUTOFF = dt.date(2026, 12, 16)
US_SNAPSHOT_DATE = dt.date(2026, 12, 17)
US_MARKET_CUTOFF_TS = dt.datetime(2026, 12, 16, 0, 0, 0)

# Annual-report form families (amended / transition forms included).
ANNUAL_FORMS = frozenset(
    {"10-K", "10-K/A", "10-KT", "10-KT/A", "20-F", "20-F/A", "40-F", "40-F/A"}
)
INTERIM_FORMS = frozenset(
    {
        "10-Q",
        "10-Q/A",
        "10-QT",
        "10-QT/A",
        "6-K",
        "6-K/A",
        "8-K",
        "8-K/A",
    }
)
AMENDMENT_SUFFIX = "/A"

SHARES_BASIS = "split_adjusted_to_latest"
PRICE_BASIS = "as_traded_raw_unadjusted"
DIVIDEND_UNIT = "USD_per_share"

_RE_DELIST_SUFFIX = re.compile(r"^(?P<base>.+)-(?P<ym>\d{6})$")
_RE_PREF_SUFFIX = re.compile(r"-(?:P[A-Z]?|PFD[A-Z]?)$")
_RE_WARRANT_SUFFIX = re.compile(r"-(?:WT|WTS|WSA|W|WS)$")
_RE_RIGHT_SUFFIX = re.compile(r"-(?:RT|RTS|R)$")
_RE_UNIT_SUFFIX = re.compile(r"-(?:UN|UT|UU|U)$")
_RE_CLASS_SUFFIX = re.compile(r"-(?:A|B|C|D|V)$")


def strip_delist_suffix(symbol: str) -> tuple[str, str | None]:
    """Split AlphaPilot's delisted-ticker disambiguator, e.g. ATHX-202310.

    Returns (base_symbol, yyyymm_or_None).  The suffix is used for delisted
    tickers whose plain symbol would otherwise be reused / ambiguous.
    """
    m = _RE_DELIST_SUFFIX.match(symbol or "")
    if not m:
        return symbol, None
    return m.group("base"), m.group("ym")


def name_security_type(company_name: str | None) -> str:
    """Classify a security from its AlphaPilot profile name (lowercased rules)."""
    if not company_name:
        return "unclassified"
    n = company_name.lower()
    if "warrant" in n:
        return "warrant"
    if re.search(r"\brights?\b|right to|rights to", n):
        return "right"
    if (
        "preferred" in n
        or "preference" in n
        or re.search(r"\bpfd\b", n)
        or ("depositary sh" in n and "pfd" in n)
        or "liquidation preference" in n
    ):
        return "preferred"
    # SPAC units ("Units, each consisting ...", "Acquisition Corp - Units");
    # operating-company / MLP units such as "AllianceBernstein Holding L.P.
    # Units" are listed equity and stay common-like.
    if re.search(r"\bunits?\b", n) and (
        "consist" in n or "- unit" in n or " units," in n or " units -" in n or "each" in n
    ):
        return "unit"
    if re.search(r"\bnotes?\b|debenture|senior note|subordinated note", n):
        return "note"
    return "common"


def classify_security(
    symbol: str,
    company_name: str | None = None,
    is_etf: bool | None = None,
    *,
    has_ciks_identity: bool | None = None,
) -> tuple[str, str]:
    """Return (security_type, type_confidence).

    Order of evidence:
      1. ``profile.isEtf == True`` -> etf (authoritative vendor flag);
      2. profile name keywords (preferred/warrant/right/unit/note);
      3. symbol suffix patterns, after stripping the ``-YYYYMM`` delisting
         suffix;
      4. plain symbol with a CIK mapping -> common (heuristic);
      5. otherwise unclassified (kline-only names without profile/CIK).
    """
    if is_etf is True:
        return "etf", "profile_isetf"
    if company_name:
        by_name = name_security_type(company_name)
        if by_name != "common":
            return by_name, "profile_name"
    base, _ym = strip_delist_suffix(symbol)
    if is_etf is False and company_name:
        # Profile says not an ETF, name says common-like; still guard obvious
        # preferred tickers whose name keyword was not matched.
        if _RE_PREF_SUFFIX.search(base):
            return "preferred", "symbol_suffix"
        return "common", "profile_name_common"
    if _RE_WARRANT_SUFFIX.search(base):
        return "warrant", "symbol_suffix"
    if _RE_RIGHT_SUFFIX.search(base):
        return "right", "symbol_suffix"
    if _RE_UNIT_SUFFIX.search(base):
        return "unit", "symbol_suffix"
    if _RE_PREF_SUFFIX.search(base):
        return "preferred", "symbol_suffix"
    if _RE_CLASS_SUFFIX.search(base):
        return "common", "symbol_suffix_class"
    if has_ciks_identity:
        return "common", "ciks_plain_symbol"
    return "unclassified", "no_profile_no_cik"


def is_common_stock_security(security_type: str) -> bool:
    """Strict common-stock pool membership used by ``securities.is_common_stock``.

    Unclassified kline-only names and all ETF/preferred/warrant/right/unit/note
    rows are excluded.  Plain delisted names that have a CIK identity are
    treated as common with ``type_confidence=ciks_plain_symbol``.
    """
    return security_type == "common"


def primary_symbol(symbols: Iterable[str], type_by_symbol: Mapping[str, str]) -> str | None:
    """Pick the primary listing symbol for a CIK at a point in time.

    Preference: strict common stock, then non-ETF, then alphabetical.  For
    dual-class companies (GOOG/GOOGL) both are common; alphabetical tie-break
    picks GOOG while ``symbols`` keeps both.
    """
    uniq = sorted({s for s in symbols if s})
    if not uniq:
        return None
    uniq.sort(key=lambda s: (0 if type_by_symbol.get(s) == "common" else 1, s))
    return uniq[0]


def normalize_dividend(
    *,
    ex_date: dt.date,
    symbol: str,
    dividend: float | None,
    special: bool | None,
    announce_date: dt.date | None,
    pay_date: dt.date | None,
    cutoff: dt.date = US_MARKET_CUTOFF,
) -> dict[str, Any]:
    """Normalize one AlphaPilot dividend row into a total-return cash event."""
    ann = announce_date
    if ann is not None and ann.year <= 1:  # 0001-01-01 sentinel
        ann = None
    pay = pay_date
    if pay is not None and pay.year <= 1:
        pay = None
    return {
        "event_date": ex_date,
        "symbol": symbol,
        "action_type": "cash_dividend",
        "cash_per_share": float(dividend) if dividend is not None else None,
        "is_special": bool(special) if special is not None else False,
        "special_raw": special,
        "announce_date": ann,
        "pay_date": pay,
        "is_future": bool(ex_date is not None and ex_date > cutoff),
        "unit": DIVIDEND_UNIT,
        "announce_available": bool(
            ann is not None and ann.year > 1 and ann <= ex_date
        ),
        "pay_after_ex": bool(pay is not None and pay.year > 1 and pay >= ex_date),
        "source": "alphapilot_dividends_us",
    }


def normalize_split(
    *,
    ex_date: dt.date,
    symbol: str,
    numerator: float | None,
    denominator: float | None,
    spin: bool | None,
    cutoff: dt.date = US_MARKET_CUTOFF,
) -> dict[str, Any]:
    """Normalize one AlphaPilot split/spin row.

    Non-spin: ``share_multiplier = numerator / denominator``.  A holder of one
    pre-split share holds ``share_multiplier`` post-event shares; with raw
    prices the return factor across the event is
    ``close_ex * share_multiplier / prev_close``.

    Spin (``spin=True``): ``numerator`` is a price-return adjustment factor,
    i.e. ``F ~= prev_close / ex_close``.  The total-return factor across the
    ex-date is ``close_ex * F / prev_close`` (still one share; F captures the
    value of the distributed spinco shares).  ``share_multiplier`` is left
    neutral (1.0); consumers that cannot price a spin should fail closed.
    """
    valid = (
        numerator is not None
        and denominator is not None
        and float(numerator) > 0
        and float(denominator) > 0
    )
    ratio = float(numerator) / float(denominator) if valid else None
    is_spin = bool(spin)
    if not valid:
        action_type = "split_invalid"
    elif is_spin:
        action_type = "spin_adjustment"
    elif ratio is not None and ratio > 1:
        action_type = "forward_split"
    elif ratio is not None and ratio < 1:
        action_type = "reverse_split"
    else:
        action_type = "split_1for1"
    return {
        "event_date": ex_date,
        "symbol": symbol,
        "action_type": action_type,
        "numerator": float(numerator) if numerator is not None else None,
        "denominator": float(denominator) if denominator is not None else None,
        "share_multiplier": 1.0 if is_spin else ratio,
        "spin_price_factor": float(numerator) if is_spin and valid else None,
        "split_ratio": ratio,
        "is_spin": is_spin,
        "is_future": bool(ex_date is not None and ex_date > cutoff),
        "factor_valid": bool(valid),
        "tr_adjustment_kind": "price_factor" if is_spin else "share_multiplier",
        "source": "alphapilot_splits_us",
    }


def spin_factor_validation(
    numerator: float | None,
    prev_close: float | None,
    ex_close: float | None,
    *,
    tolerance: float = 0.25,
) -> tuple[str, float | None]:
    """Compare a spin factor with observed raw closes (prev_close / ex_close).

    Returns ``(status, observed_ratio)`` where status is one of
    ``consistent`` (within 25%), ``mismatch``, or ``no_bars``.  A mismatch
    means consumers should treat the spin factor as unverified / fail closed.
    """
    if numerator is None or prev_close is None or ex_close is None:
        return "no_bars", None
    if prev_close <= 0 or ex_close <= 0:
        return "no_bars", None
    observed = prev_close / ex_close
    if abs(observed / numerator - 1.0) <= tolerance:
        return "consistent", observed
    return "mismatch", observed


def revision_kind(prev_value: float | None, value: float | None, form: str | None, is_first: bool) -> str:
    """Classify an observation's role in the (cik,item,start,end,unit) series.

    ``initial``: first public occurrence of this tuple.
    ``repeat_disclosure``: later filing re-states the same value (comparative
    period or unchanged re-filing); not a restatement.
    ``restated_value``: value changed in a non-amendment filing.
    ``amendment_same_value`` / ``amendment_changed``: form ending in ``/A``.
    """
    if is_first:
        return "initial"
    amended = bool(form) and form.endswith(AMENDMENT_SUFFIX)
    changed = prev_value is not None and value is not None and not _values_equal(prev_value, value)
    if changed:
        return "amendment_changed" if amended else "restated_value"
    return "amendment_same_value" if amended else "repeat_disclosure"


def _values_equal(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is b
    return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))


def match_sec_filing(
    *,
    available_at: dt.datetime | None,
    cik: str,
    form: str | None,
    sec: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Certify one financial observation against the primary SEC filing record.

    ``sec`` must contain ``cik, form, acceptance_at, filing_date`` of the SEC
    submission with the same accession number.  Certification requires an
    exact accession hit plus exact second-level ``available == acceptance``,
    matching form and matching filer CIK.  A CIK mismatch is NOT "close
    enough": it is reported separately (AlphaPilot sometimes assigns a
    successor CIK to an accession filed by a predecessor).
    """
    if sec is None:
        return {
            "certified": False,
            "cert_status": "accn_not_in_sec_index",
            "sec_cik_matches": None,
            "sec_form_matches": None,
            "sec_available_exact_match": None,
            "sec_filing_cik": None,
            "sec_filing_form": None,
            "sec_filing_date": None,
            "sec_report_date": None,
            "sec_acceptance_at": None,
        }
    sec_acc = sec.get("acceptance_at")
    exact = bool(available_at is not None and sec_acc is not None and available_at == sec_acc)
    same_date = bool(
        available_at is not None
        and sec_acc is not None
        and available_at.date() == sec_acc.date()
    )
    cik_match = _cik_eq(cik, sec.get("cik"))
    form_match = (form or "").strip() == (sec.get("form") or "").strip()
    if exact and cik_match and form_match:
        status = "certified_exact_acceptance"
        certified = True
    elif exact and not cik_match:
        status = "cik_mismatch_exact_acceptance"
        certified = False
    elif exact and not form_match:
        status = "form_mismatch_exact_acceptance"
        certified = False
    elif same_date:
        status = "date_only_match"
        certified = False
    elif sec_acc is None:
        status = "sec_missing_acceptance"
        certified = False
    else:
        status = "acceptance_mismatch"
        certified = False
    return {
        "certified": certified,
        "cert_status": status,
        "sec_cik_matches": cik_match,
        "sec_form_matches": form_match,
        "sec_available_exact_match": exact,
        "sec_filing_cik": sec.get("cik"),
        "sec_filing_form": sec.get("form"),
        "sec_filing_date": sec.get("filing_date"),
        "sec_report_date": sec.get("report_date"),
        "sec_acceptance_at": sec_acc,
    }


def _cik_eq(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return str(a).strip().zfill(10) == str(b).strip().zfill(10)


def index_member_half_open(
    start: dt.date, end: dt.date | None
) -> tuple[dt.date, dt.date | None]:
    """Canonical index-membership window from AlphaPilot's raw interval.

    Raw ``start`` and ``end`` are both inclusive, which double-counts the
    outgoing and incoming constituent on a same-day replacement
    (e.g. sp500 2026-12-04: TECH end=2026-12-04, RKT start=2026-12-04 -> 504
    rows for a 503-member index).  We adopt **half-open [start, end)** where
    ``end`` is the removal-effective date; NULL end stays open.  This
    reproduces 505 at 2016-01-04, 504 on 2016-01-05 (FOSL removed) and 503 at
    the 2026-12-16 snapshot.
    """
    # Raw `end` is used directly as the exclusive removal-effective date:
    # outgoing names are out on the day they end.
    return start, end


def is_member_on(index_row: Mapping[str, Any], d: dt.date) -> bool:
    """Half-open membership predicate: start <= d < end (end None = open)."""
    start = index_row["start"]
    end = index_row["end"]
    return start <= d and (end is None or d < end)


def is_open_ciks_segment(to_ts: dt.datetime | None, cutoff_ts: dt.datetime = US_MARKET_CUTOFF_TS) -> bool:
    """A ciks row is open-ended when its ``to`` reaches/exceeds the cutoff.

    Active securities all have ``to = 2026-12-16 00:00:00`` even though filings
    through 2026-12-17 exist, so those rows must not impose an upper bound.
    """
    return to_ts is not None and to_ts >= cutoff_ts


def ciks_segment_dates(
    from_ts: dt.datetime, to_ts: dt.datetime | None, *, cutoff_ts: dt.datetime = US_MARKET_CUTOFF_TS
) -> tuple[dt.date, dt.date | None]:
    """Date-level membership window for a ciks symbol<->CIK segment.

    ``from`` at exactly midnight starts that day; a mid-day ``from`` starts on
    the next calendar day (e.g. AAMI changes CIK at 22:07, so the first segment
    owns 2019-08-08 and the second starts 2019-08-09).  A non-open ``to``
    includes its own calendar day.
    """
    start = from_ts.date() if from_ts.time() == dt.time(0, 0) else from_ts.date() + dt.timedelta(days=1)
    if to_ts is None or to_ts >= cutoff_ts:
        return start, None
    return start, to_ts.date()


def split_adjusted_share_to_raw(shares_adjusted: float | None, cumulative_split_factor_after: float) -> float | None:
    """Convert a split-restated share count back to as-traded shares.

    ``shares/us`` and ``fundamentals.shares_out`` are on today's split basis.
    For a date d, raw(as-traded) shares = adjusted_shares / product(split
    ratios with ex-date > d).  Historical market cap with RAW prices must use
    this raw share count (or use split-adjusted prices instead).
    """
    if shares_adjusted is None:
        return None
    if cumulative_split_factor_after <= 0:
        return None
    return float(shares_adjusted) / float(cumulative_split_factor_after)
