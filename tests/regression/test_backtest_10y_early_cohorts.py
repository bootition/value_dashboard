"""Earlier 10-year holding cohorts (2013-2016): new exploratory definition only.
Definition validity, relation to the unchanged published single-cohort 10y
definition, PIT/selection constraints, and default price-window coverage.
No full run / DB access in this test.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from app.core.backtest.contracts import TradingCalendar
from app.core.backtest.engine import definition_hash, normalize_definition
from app.core.backtest.event_study import generate_formation_dates
from app.core.backtest.rules import normalize_rule
from app.core.backtest.runner import default_price_window
from app.core.backtest.synthetic import business_days

RES = Path(__file__).resolve().parents[2] / "app" / "resources" / "backtest"
OLD_NAME = "exploratory_quality_compounder_stock_longhold_10y.json"
NEW_NAME = "exploratory_quality_compounder_stock_longhold_10y_early_cohorts.json"


def _load(name: str) -> dict:
    raw = json.loads((RES / name).read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def test_early_cohorts_definition_valid_and_related_to_old_10y():
    new = _load(NEW_NAME)
    old = _load(OLD_NAME)
    assert new["name"] == "exploratory_quality_compounder_stock_longhold_10y_early_cohorts"
    assert new["mode"] == "research_ab"
    # Rule / eligibility / thresholds / execution / benchmark / market are the
    # same as the published single-cohort 10y definition.
    for key in ("rule", "market", "benchmark_id", "good_outcome", "thresholds", "execution"):
        assert new[key] == old[key], key
    assert new["benchmark_id"] == "000300"
    assert new["good_outcome"] == {"kind": "beat_benchmark"}
    assert new["market"]["taxonomy"] == "csrc_2012"
    assert new["market"]["level"] == "L1"
    assert new["market"]["lookback_years"] == 5
    assert new["market"]["hurdle"] == 0.08
    assert new["market"]["hurdle_basis"] == "after_tax"
    assert new["rule"]["eligible"] == old["rule"]["eligible"]
    assert len(new["rule"]["conditions"]) == 4
    assert all(c["field"].startswith("stock.") for c in new["rule"]["conditions"])
    assert "transaction_costs" not in new["execution"]
    assert "allow_uncertified_industry_scope" not in new["research"]

    # Formation: 2013-2016 annual, 2500 trading-day hold; 4 May-first-trading-day cohorts.
    assert new["formation"] == {
        "frequency": "annual", "start": "2013-01-01", "end": "2016-12-31",
        "holding_days": 2500,
    }
    cal = TradingCalendar(tuple(business_days(dt.date(2013, 4, 20), dt.date(2016, 5, 20))))
    dates = generate_formation_dates(cal, new["formation"]["start"], new["formation"]["end"], "annual")
    assert [d.year for d in dates] == [2013, 2014, 2015, 2016]
    assert all(d.month == 5 for d in dates)
    assert new["formation"]["holding_days"] == old["formation"]["holding_days"] == 2500
    assert new["formation"]["frequency"] == old["formation"]["frequency"] == "annual"

    # The published single-cohort 10y definition is unchanged (same normalized
    # hash as the old production run's config_hash).
    assert old["name"] == "exploratory_quality_compounder_stock_longhold_10y"
    assert old["formation"]["start"] == "2016-01-01"
    assert old["formation"]["end"] == "2016-12-31"
    assert old["formation"]["holding_days"] == 2500
    assert definition_hash(old) == "5d5d4fbe9c2c032098a26bbd8e398c8093b3022a595e5cc6e0ced23c21797305"
    assert definition_hash(new) != definition_hash(old)

    norm = normalize_definition(new)
    assert definition_hash(new) == definition_hash(norm)
    assert norm["research"]["longhold_10y_early_cohorts"] is True
    assert norm["research"]["longhold_10y_exploratory"] is True
    assert norm["research"]["run_ablation"] is False
    assert norm["formation"]["start"] == "2013-01-01"
    assert norm["formation"]["end"] == "2016-12-31"
    assert norm["rule"]["conditions"] == normalize_rule(new["rule"])["conditions"]


def test_early_cohorts_price_window_covers_2013_formations_and_exits():
    new = _load(NEW_NAME)
    old = _load(OLD_NAME)
    load_from, load_to = default_price_window(new)
    old_from, old_to = default_price_window(old)
    assert (load_from, load_to) == ("2012-01-01", "2030-10-09")
    assert (old_from, old_to) == ("2015-01-01", "2030-10-09")
    # One full year before the first 2013 formation; covers the latest exit
    # (2016 cohort's 10-year exit lands in Aug/Sep 2026) and the data end.
    assert dt.date.fromisoformat(load_from) < dt.date(2013, 1, 1)
    assert dt.date.fromisoformat(load_to) >= dt.date(2026, 12, 17)
    assert load_from < old_from and load_to == old_to
    note = new["research"]["price_window_note"]
    assert "2012-01-01" in note and "2030-10-09" in note


def test_early_cohorts_are_retrospective_not_oos_and_pit_gates_unchanged():
    new = _load(NEW_NAME)
    assert new.get("walk_forward") is None
    assert new.get("rule_selected_on") is None
    assert new.get("rule_selection") is None
    assert new["research"]["frozen_rule_selected_on"] == "2021-12-31"
    assert new["research"]["early_cohorts_precede_rule_selection"] is True
    assert new["research"]["oos_claim"] is False and new["research"]["alpha_claim"] is False
    # All formations precede the frozen v1 rule's selected_on: retrospective /
    # in-sample under a rule frozen later, never OOS.
    for year in (2013, 2014, 2015, 2016):
        assert year < 2021
    frozen = json.loads(
        (Path(__file__).resolve().parents[2] / "app" / "core" / "backtest" / "frozen"
         / "exploratory_quality_compounder_stock_v1.json").read_text(encoding="utf-8")
    )
    assert frozen["selected_on"] == new["research"]["frozen_rule_selected_on"]
    # No PIT relaxation switch is introduced; the old stock-only PIT path is used.
    norm = normalize_definition(new)
    assert "allow_uncertified_industry_scope" not in norm["research"]
    assert norm["research"].get("allow_uncertified_industry_scope") is None
    assert norm["walk_forward"] is None
    assert norm["rule_selected_on"] is None
    assert norm["rule_selection"] is None
    note = new["research"]["design_note"]
    for token in (
        "2013-2016", "2017-2020", "2027-2030", "2021-12-31", "not out-of-sample",
        "No walk_forward", "no alpha", "PARTIAL", "gross returns only",
        "status_known", "2012-01-01", "4 cohorts",
    ):
        assert token in note, token
