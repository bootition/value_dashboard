"""New exploratory backtest definitions (bt-cost / bt-10y / bt-ablation / bt-joint):
JSON validity, rule fields, cost-model normalization, and default price-window
coverage.  No full backtest run is performed here (Lead runs those serially).
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from app.core.backtest.engine import definition_hash, normalize_definition
from app.core.backtest.event_study import normalize_transaction_costs
from app.core.backtest.rules import INDUSTRY_CONDITION_FIELDS, normalize_rule
from app.core.backtest.runner import default_price_window

RES = Path(__file__).resolve().parents[2] / "app" / "resources" / "backtest"


def _load(name: str) -> dict:
    raw = json.loads((RES / name).read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def test_longhold_10y_definition_and_price_window():
    d = _load("exploratory_quality_compounder_stock_longhold_10y.json")
    base = _load("exploratory_quality_compounder_stock_longhold_5y.json")
    assert d["name"] == "exploratory_quality_compounder_stock_longhold_10y"
    assert d["mode"] == "research_ab"
    assert d["rule"] == base["rule"]
    assert d["thresholds"] == base["thresholds"]
    assert d["execution"] == base["execution"]
    assert d["market"] == base["market"]
    assert d["benchmark_id"] == base["benchmark_id"] == "000300"
    assert d["good_outcome"] == base["good_outcome"] == {"kind": "beat_benchmark"}
    assert d["formation"]["frequency"] == "annual"
    assert d["formation"]["start"] == "2016-01-01"
    assert d["formation"]["end"] == "2016-12-31"
    assert d["formation"]["holding_days"] == 2500
    assert d.get("walk_forward") is None
    assert d["research"]["run_ablation"] is False
    assert d["research"]["longhold_10y_exploratory"] is True
    note = d["research"]["design_note"]
    for token in ("2016", "2017", "2027", "No walk_forward", "OOS", "alpha", "PARTIAL", "data-limited"):
        assert token in note, token
    norm = normalize_definition(d)
    assert definition_hash(d) == definition_hash(norm)
    assert len(normalize_rule(d["rule"])["conditions"]) == 4

    load_from, load_to = default_price_window(d)
    assert load_from == "2015-01-01"
    end = dt.date.fromisoformat(load_to)
    # The 10-year base exit (~May/June 2026) lies inside the inferred load window.
    assert end >= dt.date(2026, 12, 17)
    short = {**d, "formation": {**d["formation"], "holding_days": 1250}}
    short_end = default_price_window(short)[1]
    assert dt.date.fromisoformat(short_end) < end  # holding_days is actually read


def test_longhold_5y_ablation_definition_valid():
    d = _load("exploratory_quality_compounder_stock_longhold_5y_ablation.json")
    base = _load("exploratory_quality_compounder_stock_longhold_5y.json")
    assert d["name"] == "exploratory_quality_compounder_stock_longhold_5y_ablation"
    assert d["research"]["run_ablation"] is True
    assert base["research"]["run_ablation"] is False
    for key in ("mode", "rule", "formation", "market", "benchmark_id", "good_outcome", "thresholds", "execution"):
        assert d[key] == base[key], key
    assert d.get("walk_forward") is None
    assert default_price_window(d) == default_price_window(base)
    assert definition_hash(d) != definition_hash(base)
    norm = normalize_definition(d)
    assert norm["research"]["run_ablation"] is True
    assert len(normalize_rule(d["rule"])["conditions"]) == 4
    assert d["research"]["ablation_of"] == "exploratory_quality_compounder_stock_longhold_5y"


def test_longhold_5y_costs_definition_valid_and_cost_model_normalized():
    d = _load("exploratory_quality_compounder_stock_longhold_5y_costs.json")
    base = _load("exploratory_quality_compounder_stock_longhold_5y.json")
    assert d["name"] == "exploratory_quality_compounder_stock_longhold_5y_costs"
    for key in ("mode", "rule", "formation", "market", "benchmark_id", "good_outcome", "thresholds"):
        assert d[key] == base[key], key
    base_exec = dict(base["execution"])
    d_exec = dict(d["execution"])
    tc = d_exec.pop("transaction_costs")
    assert d_exec == base_exec
    costs = normalize_transaction_costs(tc)
    assert costs["enabled"] is True
    assert costs["commission_rate"] == 0.00025
    assert costs["transfer_fee_rate"] == 0.00001
    assert costs["slippage_bps"] == 5.0
    assert costs["buy_rate"] == 0.00076
    assert costs["min_commission_modeled"] is False
    assert costs["good_outcome_basis"] == "net_return"
    assert costs["gross_fields_unchanged"] is True
    assert costs["stamp_duty_sell_schedule"] == [
        {"effective_from": "2016-01-01", "rate": 0.001},
        {"effective_from": "2023-08-28", "rate": 0.0005},
    ]
    assert normalize_transaction_costs(costs) == costs
    assert d["research"]["transaction_cost_model"] is True
    assert "transaction_costs" not in base["execution"]
    # Default definitions (and the engine default) stay OFF; no cost key is invented.
    assert "transaction_costs" not in normalize_definition(base)["execution"]
    assert normalize_definition(d)["execution"]["transaction_costs"] == tc
    note = d["research"]["design_note"]
    for token in ("minimum CNY 5", "NOT modelled", "000300", "NOT cost-adjusted", "conservative", "net_return"):
        assert token in note, token


def test_joint_screen_definition_valid_and_opt_in_scope():
    d = _load("exploratory_industry4d_quality_compounder_stock_joint_screen.json")
    base = _load("exploratory_quality_compounder_stock_longhold_5y.json")
    assert d["name"] == "exploratory_industry4d_quality_compounder_stock_joint_screen"
    assert d["mode"] == "research_ab"
    assert d["research"]["allow_uncertified_industry_scope"] is True
    assert d["research"]["run_ablation"] is False
    assert d["research"]["official_certified"] is False
    assert d["research"]["pit_claimed"] is False
    assert d["research"]["alpha_claimed"] is False
    rule = normalize_rule(d["rule"])
    assert rule["match"] == "all"
    assert len(rule["conditions"]) == 8
    industry = [c for c in rule["conditions"] if c["scope"] == "industry"]
    stock = [c for c in rule["conditions"] if c["scope"] == "stock"]
    assert len(industry) == 4 and len(stock) == 4
    assert {(c["metric"], c["op"], c["value"]) for c in industry} == {
        ("roic_nopat_median_5y", ">=", 0.15),
        ("profit_growth_volatility", "<=", 0.15),
        ("leader_top3_stability", ">=", 0.66),
        ("fcf_to_net_profit", ">=", 0.80),
    }
    for c in industry:
        assert c["metric"] in INDUSTRY_CONDITION_FIELDS
    assert {(c["metric"], c["op"], c["value"]) for c in stock} == {
        ("roe", ">=", 0.15),
        ("ocf_to_net_profit", ">=", 0.8),
        ("debt_ratio", "<=", 0.6),
        ("net_margin", ">=", 0.1),
    }
    assert d["rule"]["eligible"] == base["rule"]["eligible"]
    assert d["formation"] == {
        "frequency": "annual", "start": "2016-01-01", "end": "2023-12-31", "holding_days": 250,
    }
    assert d["market"] == {
        "taxonomy": "csrc_2012", "level": "L1", "lookback_years": 5,
        "hurdle": 0.10, "hurdle_basis": "after_tax",
    }
    assert d["benchmark_id"] == "000300"
    assert d["good_outcome"] == {"kind": "beat_benchmark"}
    assert d["execution"] == base["execution"]
    assert d.get("walk_forward") is None
    assert d.get("rule_selected_on") is None and d.get("rule_selection") is None
    note = d["research"]["design_note"]
    for token in ("2016-2023", "2017-2024", "PARTIAL", "UNCERTIFIED_INDUSTRY_MEMBERSHIP_RESEARCH_ONLY",
                  "asof_uncertified_research", "alpha"):
        assert token in note, token
    norm = normalize_definition(d)
    assert norm["research"]["allow_uncertified_industry_scope"] is True
    load_from, load_to = default_price_window(d)
    assert load_from == "2015-01-01"
    assert dt.date.fromisoformat(load_to) >= dt.date(2025, 6, 1)
