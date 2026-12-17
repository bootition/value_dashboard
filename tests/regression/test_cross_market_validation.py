"""A→US 跨市场验证：US staging 适配器、冻结规则/门槛、Fisher/Bootstrap、判定逻辑。

用合成 US frames 覆盖（不依赖 .planning 真实数据，真实运行见
scripts/run_cross_market_validation.py）：
- US 无涨跌停/无 ST；require_limit_data 必须 False，否则 fail-closed。
- raw+split+dividend 的总回报正确（2:1 拆股 + 现金分红）。
- 退市但无结算对价 → UNPROVABLE，不强平/不末行兑现。
- SPY_TR 基准由 raw close/open + 分红自建（除息日买入者不享当日分红）。
- 规则 hash 冻结：改阈值/换规则立即 PolicyViolation；A/US 规则一致、市场参数不同。
- Fisher 精确单侧 p、bootstrap CI、汇总与跨市场判定（数据认证 vs 假设信号两层）。
"""
from __future__ import annotations

import datetime as dt
import math

import pandas as pd
import pytest

from app.core.backtest import (
    PolicyViolation,
    RawPriceRequiredError,
    benchmark_window,
    interval_total_return,
)
from app.core.backtest.cross_market import (
    FROZEN_RULE,
    RULE_HASH,
    assert_frozen_rule,
    assert_same_frozen_rule,
    bootstrap_diff_ci,
    build_a_definition,
    build_us_definition,
    cross_market_verdict,
    extract_entries,
    fisher_exact_one_sided,
    freeze_payload,
    load_or_write_freeze,
    recompute_with_benchmark,
    summarize_entries,
    two_proportion_z_one_sided,
    verify_frozen_payload,
)
from app.core.backtest.event_study import buy_block_reason, sell_block_reason
from app.core.backtest.rules import rule_hash
from app.core.backtest.synthetic import business_days
from app.core.backtest.us_staging import (
    UsStagingData,
    _build_us_benchmark_frames,
    is_us_common_equity_name,
    verify_kline_adjustment,
)

DAYS = business_days(dt.date(2016, 1, 4), dt.date(2016, 1, 15))


def _price_rows(code: str, closes: list[float], opens: list[float] | None = None, *, start_idx: int = 0):
    rows = []
    for i, close in enumerate(closes):
        d = DAYS[start_idx + i]
        o = opens[i] if opens is not None else close
        rows.append({
            "stock_code": code, "date": d, "open": o, "high": max(o, close), "low": min(o, close),
            "close": close, "pre_close": closes[i - 1] if i > 0 else closes[0],
            "volume": 1000.0, "amount": close * 1000.0, "tradestatus": 1, "is_st": False,
            "adjustflag": "raw",
        })
    return rows


def _us_frames():
    n = len(DAYS)
    # AAA：day3 2:1 拆股（前收 100 → 开 50 收 52）；day4 现金分红 1.0（前收 52 → 开 51 收 51.5）
    aaa_close = [100.0, 100.0, 52.0, 51.5, 51.5, 51.5, 51.5, 51.5, 51.5, 51.5][:n]
    aaa_open = [100.0, 100.0, 50.0, 51.0, 51.5, 51.5, 51.5, 51.5, 51.5, 51.5][:n]
    bbb_close = [20.0] * n
    bbb_open = [20.0] * n
    del_close = [10.0, 10.0, 10.5]
    del_open = [10.0, 10.0, 10.5]
    price_rows = (
        _price_rows("AAA#c1", aaa_close, aaa_open)
        + _price_rows("BBB#c2", bbb_close, bbb_open)
        + _price_rows("DEL#c4", del_close, del_open)
    )
    prices = pd.DataFrame(price_rows)
    securities = pd.DataFrame([
        {"stock_code": "AAA#c1", "name": "AAA Corp. Common Stock", "exchange": "US", "board": "us",
         "listing_date": dt.date(2015, 1, 2), "delisting_date": None, "source": "test:us"},
        {"stock_code": "BBB#c2", "name": "BBB Inc. Common Stock", "exchange": "US", "board": "us",
         "listing_date": dt.date(2015, 1, 2), "delisting_date": None, "source": "test:us"},
        {"stock_code": "DEL#c4", "name": "DEL Co. Common Stock", "exchange": "US", "board": "us",
         "listing_date": dt.date(2015, 1, 2), "delisting_date": dt.date(2016, 1, 7), "source": "test:us"},
    ])
    actions = pd.DataFrame([
        {"stock_code": "AAA#c1", "event_date": DAYS[2], "cash_per_share": 0.0, "bonus_per_share": 1.0,
         "transfer_per_share": 0.0, "rights_ratio": None, "rights_price": None,
         "share_event_class": "alpha_split", "status": "complete", "flags": "",
         "announcement_date": DAYS[1]},
        {"stock_code": "AAA#c1", "event_date": DAYS[3], "cash_per_share": 1.0, "bonus_per_share": 0.0,
         "transfer_per_share": 0.0, "rights_ratio": None, "rights_price": None,
         "share_event_class": "none", "status": "complete", "flags": "",
         "announcement_date": DAYS[2]},
    ])
    terminals = pd.DataFrame([
        {"stock_code": "DEL#c4", "settlement_status": "delist_settlement_missing"},
    ])
    return prices, securities, actions, terminals


def _spy_frames():
    n = len(DAYS)
    kline = pd.DataFrame({
        "datetime": [dt.datetime.combine(d, dt.time(0, 0)) for d in DAYS],
        "coin": "SPY",
        "open": [100.0, 100.0, 99.0, 100.5] + [100.5] * max(0, n - 4),
        "close": [100.0, 100.0, 100.5, 100.5] + [100.5] * max(0, n - 4),
        "volume": 1_000_000.0,
    })
    dividends = pd.DataFrame([
        {"date": DAYS[2], "symbol": "SPY", "dividend": 1.0, "special": False, "announce_date": DAYS[1]},
    ])
    warnings: list[str] = []
    bench = _build_us_benchmark_frames(kline, dividends, DAYS[0], DAYS[-1], warnings)
    return bench, warnings


def _make_data():
    prices, securities, actions, terminals = _us_frames()
    bench, warnings = _spy_frames()
    assert warnings == [], warnings
    data = UsStagingData.from_frames(
        prices_df=prices, securities_df=securities, actions_df=actions,
        terminals_df=terminals, benchmark_df=bench, warnings=warnings,
    )
    return data


# ── 适配器：市场规则 ───────────────────────────────────────────────────
def test_us_adapter_no_price_limits_no_st_and_require_limit_false():
    data = _make_data()
    bar = data.price_bar("AAA#c1", DAYS[0])
    assert bar is not None
    assert bar.up_limit is None and bar.down_limit is None
    assert bar.is_st is False
    sec = data.security("AAA#c1")
    assert sec is not None and sec.status_intervals == ()
    assert sec.is_st_as_of(DAYS[0]) is False
    # 引擎默认 require_limit_data=True 对 US（无限价数据）必须 fail-closed 阻塞
    assert buy_block_reason(bar, require_limit_data=True) == "limit_data_missing"
    assert sell_block_reason(bar, require_limit_data=True) == "limit_data_missing"
    assert buy_block_reason(bar, require_limit_data=False) is None
    assert sell_block_reason(bar, require_limit_data=False) is None
    us_defn = build_us_definition()
    assert us_defn["execution"]["require_limit_data"] is False
    assert us_defn["portfolio"]["lot_size"] == 1
    a_defn = build_a_definition()
    assert a_defn["execution"]["require_limit_data"] is True
    assert a_defn["portfolio"]["lot_size"] == 100
    man = data.staging_manifest()
    assert man["kind"] == "us_staging"
    assert "us_no_price_limits__require_limit_data_false_required" in man["warnings"]


def test_us_adapter_rejects_qfq_price_rows():
    prices, securities, actions, terminals = _us_frames()
    prices.loc[0, "adjustflag"] = "qfq"
    with pytest.raises(RawPriceRequiredError):
        UsStagingData.from_frames(
            prices_df=prices, securities_df=securities, actions_df=actions, terminals_df=terminals,
        )


# ── 总回报：拆股/分红/退市 ─────────────────────────────────────────────
def test_us_split_and_cash_total_return():
    data = _make_data()
    # day2 open 100 → day3 收盘 52（2:1 拆股）：1 股变 2 股，总值 104 → +4%
    tr = interval_total_return(data, "AAA#c1", DAYS[1], DAYS[2])
    assert tr["status"] == "PROVABLE", tr
    assert tr["gross_return"] == pytest.approx(0.04, abs=1e-12)
    # day2 open 100 → day4 收盘 51.5 + 现金 1.0 → 1.04 * (51.5+1.0)/52 = 1.05
    tr2 = interval_total_return(data, "AAA#c1", DAYS[1], DAYS[3])
    assert tr2["status"] == "PROVABLE", tr2
    assert tr2["gross_return"] == pytest.approx(0.05, abs=1e-12)
    assert tr2["events_in_window"] == 2  # 拆股 + 现金分红
    # 若误把拆股当未发生：day3 52/100 -1 = -48%，结果会明显错误
    assert tr2["gross_return"] > 0.0


def test_us_delisted_without_settlement_is_unprovable_not_force_sold():
    data = _make_data()
    sec = data.security("DEL#c4")
    assert sec is not None and sec.delisting_date == dt.date(2016, 1, 7)
    assert sec.is_listed_as_of(dt.date(2016, 1, 6)) is True
    assert sec.is_listed_as_of(dt.date(2016, 1, 7)) is False
    tr = interval_total_return(data, "DEL#c4", DAYS[0], DAYS[4])
    assert tr["status"] == "UNPROVABLE"
    assert tr["reason"] == "delist_settlement_missing"
    assert tr["delisted_during_hold"] is True
    assert tr["gross_return"] is None
    assert tr["settled"] is False


# ── 基准：SPY 价格 vs SPY_TR ──────────────────────────────────────────
def test_spy_price_and_total_return_benchmark_window():
    data = _make_data()
    # day2 open 100 → day3 close 100.5；day3 除息 1.0
    price_bm = benchmark_window(data, "SPY", DAYS[1], DAYS[2])
    assert price_bm["status"] == "OK"
    assert price_bm["return"] == pytest.approx(0.005, abs=1e-12)
    assert price_bm["is_total_return"] is False
    assert price_bm["basis"] == "price_index"
    tr_bm = benchmark_window(data, "SPY_TR", DAYS[1], DAYS[2])
    assert tr_bm["status"] == "OK"
    # 买在 day2 开盘 100；day3 除息日开盘买入者不享当日分红；收益 = 100.5/100 + 1.0/100 = 1.5%
    assert tr_bm["return"] == pytest.approx(0.015, abs=1e-12)
    assert tr_bm["is_total_return"] is True
    assert tr_bm["basis"] == "total_return_index"
    # day3（除息日）开盘买入 → day3 收盘：不享当日 1.0 分红，收益仅 100.5/99 - 1
    tr_entry_ex = benchmark_window(data, "SPY_TR", DAYS[2], DAYS[2])
    assert tr_entry_ex["return"] == pytest.approx(100.5 / 99.0 - 1.0, abs=1e-12)


# ── 规则冻结 ──────────────────────────────────────────────────────────
def test_frozen_rule_hash_and_market_rule_invariance():
    a_defn = build_a_definition()
    us_defn = build_us_definition()
    assert rule_hash(FROZEN_RULE) == RULE_HASH
    assert rule_hash(a_defn["rule"]) == RULE_HASH
    assert rule_hash(us_defn["rule"]) == RULE_HASH
    assert assert_same_frozen_rule(a_defn, us_defn) is True
    # 市场参数不同、规则相同
    assert a_defn["benchmark_id"] == "000300" and us_defn["benchmark_id"] == "SPY"
    assert a_defn["walk_forward"] is not None and us_defn["walk_forward"] is None
    assert a_defn["portfolio"]["lot_size"] == 100 and us_defn["portfolio"]["lot_size"] == 1
    assert a_defn["execution"]["rights_policy"] == us_defn["execution"]["rights_policy"] == "decline"
    assert a_defn["thresholds"] == us_defn["thresholds"]
    # 改阈值立即被拒绝
    tampered = {**FROZEN_RULE, "conditions": [dict(c) for c in FROZEN_RULE["conditions"]]}
    tampered["conditions"][0]["value"] = 0.14
    with pytest.raises(PolicyViolation):
        assert_frozen_rule(tampered)
    with pytest.raises(PolicyViolation):
        build_us_definition(rule=tampered)


def test_freeze_file_is_deterministic_and_tamper_detected(tmp_path):
    p = tmp_path / "rule-freeze.json"
    f1 = freeze_payload()
    assert verify_frozen_payload(f1) is True
    assert f1["freeze_hash"] == freeze_payload()["freeze_hash"]
    assert load_or_write_freeze(p)["rule_hash"] == RULE_HASH
    # 重读相同
    assert load_or_write_freeze(p)["freeze_hash"] == f1["freeze_hash"]
    import json

    stored = json.loads(p.read_text(encoding="utf-8"))
    stored["rule"]["conditions"][0]["value"] = 0.01  # 事后放宽 ROE 阈值
    p.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")
    assert verify_frozen_payload(stored) is False
    with pytest.raises(PolicyViolation):
        load_or_write_freeze(p)


# ── 统计工具 ──────────────────────────────────────────────────────────
def test_fisher_exact_one_sided_known_values():
    # A=10/10, B=0/10 → p = 1/C(20,10)
    assert fisher_exact_one_sided(10, 0, 0, 10) == pytest.approx(1.0 / math.comb(20, 10), rel=1e-9)
    # A 更好时 p<0.5；相同 → p≈0.5+；A 更差 → p 接近 1
    assert fisher_exact_one_sided(30, 70, 10, 90) < 0.01
    assert fisher_exact_one_sided(0, 10, 10, 0) > 0.999
    p_equal = fisher_exact_one_sided(10, 10, 10, 10)
    assert 0.49 < p_equal < 0.7
    assert 0.0 <= two_proportion_z_one_sided(30, 100, 10, 100) <= 1.0
    assert two_proportion_z_one_sided(30, 100, 10, 100) < 0.01


def test_bootstrap_ci_deterministic_and_direction():
    a = [0.2, 0.3, 0.25, 0.4, 0.35] * 10
    b = [0.0, 0.05, -0.02, 0.04, 0.01] * 10
    c1 = bootstrap_diff_ci(a, b, stat="median", n_boot=400, seed=7)
    c2 = bootstrap_diff_ci(a, b, stat="median", n_boot=400, seed=7)
    assert c1 == c2
    assert c1["diff"] > 0 and c1["ci_low"] > 0 and c1["ci_includes_zero"] is False
    edge = bootstrap_diff_ci([], b)
    assert edge["diff"] is None and edge["n_boot"] == 0


def _entry(group, ret, good, formation, *, status="PROVABLE"):
    return {
        "stock_code": f"{group}{formation}", "group": group, "return_status": status,
        "gross_return": ret, "good_outcome": good, "formation_date": formation,
        "sample_role": "not_split", "entry_date": None, "exit_date": None,
        "delisted_during_hold": False, "settled": None, "return_reason": None,
    }


def _synthetic_payload(*, verdict="CERTIFIED", a_good=80, a_n=100, b_good=60, b_n=200,
                       a_ret=0.2, b_ret=0.02, n_cohorts=3):
    cohorts = []
    for i in range(n_cohorts):
        cf = f"2017-05-{i + 1:02d}"
        entries = []
        for j in range(a_n):
            entries.append(_entry("A", a_ret, j < a_good, cf))
        for j in range(b_n):
            entries.append(_entry("B", b_ret, j < b_good, cf))
        cohorts.append({
            "formation_date": cf, "sample_role": "not_split", "verdict": verdict,
            "reason_codes": [], "counts": {"A": a_n, "B": b_n, "U": 0, "E": 0},
            "u_ratio": 0.0, "unprovable_ratio_ab": 0.0, "sample_ok": True, "entries": entries,
        })
    return {
        "overall_verdict": verdict, "reason_codes": [], "warnings": [], "held_out": False,
        "walk_forward": None, "formation_dates": [c["formation_date"] for c in cohorts],
        "rule": FROZEN_RULE, "cohorts": cohorts,
    }


def _synthetic_a_payload():
    cohorts = []
    for i, role in enumerate(("in_sample", "in_sample", "oos", "oos")):
        cf = f"2016-05-{i + 1:02d}"
        entries = [_entry("A", 0.2, j < 80, cf) for j in range(100)]
        entries += [_entry("B", 0.02, j < 60, cf) for j in range(200)]
        cohorts.append({
            "formation_date": cf, "sample_role": role, "verdict": "CERTIFIED",
            "reason_codes": [], "counts": {"A": 100, "B": 200, "U": 0, "E": 0},
            "u_ratio": 0.0, "unprovable_ratio_ab": 0.0, "sample_ok": True, "entries": entries,
        })
    return {
        "overall_verdict": "CERTIFIED", "reason_codes": [], "warnings": [], "held_out": True,
        "walk_forward": {"train_start": "2016-05-01", "train_end": "2018-12-31",
                         "test_start": "2019-01-01", "test_end": "2022-12-31"},
        "formation_dates": [c["formation_date"] for c in cohorts], "rule": FROZEN_RULE,
        "cohorts": cohorts,
    }


def test_summarize_entries_and_extract():
    us = _synthetic_payload()
    entries = extract_entries(us)
    assert len(entries) == 3 * 300
    assert {e["formation_date"] for e in entries} == {"2017-05-01", "2017-05-02", "2017-05-03"}
    s = summarize_entries(entries)
    p = s["pooled"]
    assert p["density_A"] == pytest.approx(0.8)
    assert p["density_B"] == pytest.approx(0.3)
    assert p["ab_density_ratio"] == pytest.approx(0.8 / 0.3)
    assert p["lift_A_vs_base"] == pytest.approx(0.8 / ((240 + 180) / 900))
    assert p["fisher_exact_one_sided_p"] < 0.001
    assert p["windows_density_A_better"] == 3 and p["windows_density_comparable"] == 3
    assert p["median_return_A"] == pytest.approx(0.2) and p["median_return_B"] == pytest.approx(0.02)
    assert p["sample_ok"] is True
    assert p["A"]["return_valid_n"] == 300 and p["B"]["return_valid_n"] == 600
    assert "caveats" in s


def test_cross_market_verdict_two_layer_and_gate_failures():
    a = _synthetic_a_payload()
    us = _synthetic_payload(verdict="CERTIFIED")
    v = cross_market_verdict(a, us, n_boot=300)
    assert v["verdict"] == "CROSS_MARKET_VALIDATED"
    assert v["gates"]["us"]["G_data_certified"] is True
    assert v["gates"]["a_in_sample"]["signal_pass"] is True
    assert v["gates"]["a_oos"]["signal_pass"] is True
    # 数据认证非 CERTIFIED（例如 U 占比超阈值）→ 信号过也仅 POSITIVE_SIGNAL_DATA_PARTIAL
    us_partial = _synthetic_payload(verdict="PARTIAL")
    v2 = cross_market_verdict(a, us_partial, n_boot=300)
    assert v2["verdict"] == "POSITIVE_SIGNAL_DATA_PARTIAL"
    assert v2["us_data_certification"]["engine_overall_verdict"] == "PARTIAL"
    # A 好 B 差、中位数反向 → NOT_VALIDATED
    us_bad = _synthetic_payload(verdict="CERTIFIED", a_good=30, b_good=90, a_ret=0.0, b_ret=0.2)
    v3 = cross_market_verdict(a, us_bad, n_boot=300)
    assert v3["verdict"] == "NOT_VALIDATED"
    assert v3["signal_pass"] is False
    # 样本不足 → INSUFFICIENT_SAMPLE
    us_small = _synthetic_payload(verdict="INSUFFICIENT_SAMPLE", a_n=10, b_n=40, n_cohorts=1)
    v4 = cross_market_verdict(a, us_small, n_boot=200)
    assert v4["verdict"] == "INSUFFICIENT_SAMPLE"


def test_recompute_with_benchmark_uses_spy_tr():
    data = _make_data()
    payload = {
        "walk_forward": None, "overall_verdict": "CERTIFIED", "reason_codes": [],
        "rule": FROZEN_RULE, "cohorts": [{
            "formation_date": DAYS[1].isoformat(), "sample_role": "not_split", "verdict": "CERTIFIED",
            "entries": [
                {"stock_code": "AAA#c1", "group": "A", "return_status": "PROVABLE",
                 "gross_return": 0.010, "good_outcome": False, "entry_date": DAYS[1].isoformat(),
                 "exit_date": DAYS[2].isoformat(), "return_reason": None},
                {"stock_code": "BBB#c2", "group": "B", "return_status": "PROVABLE",
                 "gross_return": 0.004, "good_outcome": False, "entry_date": DAYS[1].isoformat(),
                 "exit_date": DAYS[2].isoformat(), "return_reason": None},
            ],
        }],
    }
    tr = recompute_with_benchmark(payload, data, benchmark_id="SPY_TR", n_boot=20)
    # 同一批收益（0.010 > 0.004，两者都低于价格基准 0.5%？0.010>0.005 → A beat SPY price；
    # 但都 < SPY_TR 1.5% → 对 TR 基准都未跑赢）
    assert tr["pooled"]["A"]["good_true_n"] == 0
    assert tr["pooled"]["B"]["good_true_n"] == 0
    assert tr["benchmark_id"] == "SPY_TR"
    assert tr["cohorts"][0]["median_return_A"] == pytest.approx(0.010)


# ── 解析辅助：名称分类/拆股核验 ───────────────────────────────────────
def test_us_common_equity_name_filter():
    assert is_us_common_equity_name("Apple Inc. Common Stock") is True
    assert is_us_common_equity_name("Advance Auto Parts Inc.") is True
    assert is_us_common_equity_name("Ascentage Pharma Group International - American Depository Shares") is True
    assert is_us_common_equity_name("Armada Acquisition Corp. III - Units") is False
    assert is_us_common_equity_name("Armada Acquisition Corp. III - Warrant") is False
    assert is_us_common_equity_name("Arbor Realty Trust 6.375% Series D Cumulative Redeemable Preferred Stock") is False
    assert is_us_common_equity_name("Abacus Global Management, Inc. 9.875% Fixed Rate Senior Notes due 2028") is False
    assert is_us_common_equity_name("abrdn Income Credit Strategies Fund 5.250% Series A Perpetual Preferred Stock") is False


def test_verify_kline_adjustment_raw_vs_adjusted():
    rows = [
        {"coin": "AAPL", "datetime": dt.datetime(2020, 8, 28), "close": 499.23},
        {"coin": "AAPL", "datetime": dt.datetime(2020, 8, 31), "close": 129.04},
    ]
    ev = verify_kline_adjustment(pd.DataFrame(rows))
    assert ev["verified"] is True and ev["verdict"] == "raw"
    rows2 = [
        {"coin": "AAPL", "datetime": dt.datetime(2020, 8, 28), "close": 124.8},
        {"coin": "AAPL", "datetime": dt.datetime(2020, 8, 31), "close": 129.04},
    ]
    ev2 = verify_kline_adjustment(pd.DataFrame(rows2))
    assert ev2["verified"] is True and ev2["verdict"] == "split_adjusted"
    empty = verify_kline_adjustment(pd.DataFrame(rows[:1]))
    assert empty["verified"] is False


# ── 财务 PIT ──────────────────────────────────────────────────────────
def test_us_financial_pit_cutoff_and_certification():
    prices, securities, actions, terminals = _us_frames()
    financial = pd.DataFrame([
        {"stock_code": "AAA#c1", "statement": "income_statement", "report_date": dt.date(2015, 12, 31),
         "field_name": "net_margin", "value": 0.2, "available_at": dt.datetime(2016, 2, 15, 16, 0, 0),
         "version_key": "v1", "announcement_id": "accn-1", "revision_kind": "original",
         "certified": True, "unit": "USD", "version_order": 1, "period_end": dt.date(2015, 12, 31)},
        {"stock_code": "AAA#c1", "statement": "income_statement", "report_date": dt.date(2015, 12, 31),
         "field_name": "net_margin", "value": 0.25, "available_at": dt.datetime(2016, 6, 1, 12, 0, 0),
         "version_key": "v2", "announcement_id": "accn-2", "revision_kind": "restatement",
         "certified": True, "unit": "USD", "version_order": 2, "period_end": dt.date(2015, 12, 31)},
        {"stock_code": "AAA#c1", "statement": "income_statement", "report_date": dt.date(2015, 12, 31),
         "field_name": "net_margin", "value": 0.9, "available_at": dt.datetime(2016, 2, 16, 12, 0, 0),
         "version_key": "v-uncert", "announcement_id": "accn-x", "revision_kind": "original",
         "certified": False, "unit": "USD", "version_order": 1, "period_end": dt.date(2015, 12, 31)},
    ])
    data = UsStagingData.from_frames(
        prices_df=prices, securities_df=securities, actions_df=actions,
        terminals_df=terminals, financial_df=financial,
    )
    rd = dt.date(2015, 12, 31)
    # cutoff 2016-05-01 15:00：只看到 2016-02-15 的 0.20（未认证的 0.9 被过滤）
    early = data.financial_at("AAA#c1", rd, dt.datetime(2016, 5, 1, 15, 0), fields=["net_margin"], certified_only=True)
    assert early["net_margin"].value == pytest.approx(0.2)
    late = data.financial_at("AAA#c1", rd, dt.datetime(2016, 7, 1, 15, 0), fields=["net_margin"], certified_only=True)
    assert late["net_margin"].value == pytest.approx(0.25)
    # 无 cutoff 必须 FutureDataError
    from app.core.backtest import FutureDataError

    with pytest.raises(FutureDataError):
        data.financial_at("AAA#c1", rd, None, certified_only=True)
