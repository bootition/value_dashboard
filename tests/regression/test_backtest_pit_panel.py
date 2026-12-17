"""回测核心：PIT 数据适配、更正时点、未来分类、L/P 面板、规则拒绝当前快照字段、A/B/U/E 分区。

全部合成内存数据；不读正式库、不写文件。回归 2026-12-17 backtest-core。
"""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from app.core.backtest import (
    DataContractError,
    FinancialObservation,
    IndustryObservation,
    RuleError,
    SecurityInfo,
    ShareObservation,
    StatusInterval,
    SyntheticBacktestData,
    TerminalInfo,
    build_stock_metrics,
    business_days,
    classify_universe,
    compute_industry_panel,
    run_backtest,
)
from app.core.backtest.contracts import BenchmarkPoint, FutureDataError
from app.core.backtest.rules import normalize_rule
from app.core.backtest.synthetic import make_bar

CODES = ("S1", "S2", "S3", "S4", "S5", "S6")
NOPAT = {"S1": 0.18, "S2": 0.14, "S3": 0.10, "S4": 0.04, "S5": 0.02, "S6": 0.01}
IND = {"S1": "C1", "S2": "C1", "S3": "C1", "S4": "K1", "S5": "K1", "S6": "J1"}
CAL = business_days(dt.date(2018, 1, 2), dt.date(2022, 12, 31))


def _fin_series(code, year, *, missing=False, certified=True):
    i = CODES.index(code)
    equity = (80.0 + 10.0 * (i + 1)) * (1.06 ** (year - 2013))
    prev_eq = (80.0 + 10.0 * (i + 1)) * (1.06 ** (year - 2014))
    debt = 25.0
    avg_ic = ((equity + debt) + (prev_eq + debt)) / 2.0
    op = avg_ic * NOPAT[code] / 0.75
    tp = op * 1.10
    tax = tp * 0.25
    np_ = tp - tax
    out = {
        "revenue": avg_ic * 2.0, "operating_profit": op, "total_profit": tp,
        "income_tax": tax, "net_profit": np_, "parent_net_profit": np_,
        "total_equity": equity, "total_equity_parent": equity,
        "total_assets": equity + debt + 15.0, "total_liabilities": debt + 15.0,
        "short_term_loans": 10.0, "long_term_loans": 10.0, "bonds_payable": 5.0,
        "cf_from_operating": np_ * 1.25, "capex": np_ * 1.25 * 0.3,
    }
    stmt = {
        "revenue": "income_statement", "operating_profit": "income_statement",
        "total_profit": "income_statement", "income_tax": "income_statement",
        "net_profit": "income_statement", "parent_net_profit": "income_statement",
        "total_equity": "balance_sheet", "total_equity_parent": "balance_sheet",
        "total_assets": "balance_sheet", "total_liabilities": "balance_sheet",
        "short_term_loans": "balance_sheet", "long_term_loans": "balance_sheet",
        "bonds_payable": "balance_sheet", "cf_from_operating": "cash_flow",
        "capex": "cash_flow_activity",
    }
    if missing:
        return []
    avail = dt.datetime(year + 1, 4, 20, 8, 0)
    return [
        FinancialObservation(
            stock_code=code, statement=stmt[f], report_date=dt.date(year, 12, 31),
            field_name=f, value=float(v), available_at=avail,
            version_key=f"{code}-{year}-{f}-orig", certified=certified,
            announcement_id=f"{code}-{year}", source="synthetic",
            observation_kind="annual_report",
        )
        for f, v in out.items()
    ]


def make_fixture(
    *,
    missing_stock_fin: tuple[str, int] | None = None,
    st_stock: str | None = None,
    industry_change: tuple[str, str, str, int] | None = None,
    corrected: tuple[str, int] | None = None,
    benchmark_tr: bool = True,
    delisting: tuple[str, dt.date, bool] | None = None,
) -> SyntheticBacktestData:
    """构造 S1..S6、2018–2022 的 PIT 实验数据。

    - ``missing_stock_fin``: (code, year) 去掉该年财务（触发 U）。
    - ``st_stock``: 该股 2021 年份 ST 区间（触发 E）。
    - ``industry_change``: (code, old, new, from_report_year) 报告年 >= from 转新行业。
    - ``corrected``: (code, year) 在 cutoff 后追加更正值（检验旧/更正时点）。
    - ``delisting``: (code, date, settled) 在该日退市；settled=True 给出核实现金要约，否则未结算。
    """
    securities, fin, ind, shares, prices = [], [], [], [], {}
    terminals: dict[str, TerminalInfo] = {}
    for code in CODES:
        st = ()
        if code == st_stock:
            st = (StatusInterval(code, "st", dt.date(2021, 1, 1), dt.date(2021, 12, 31), True),)
        delist_date = delisting[1] if delisting and code == delisting[0] else None
        securities.append(SecurityInfo(
            stock_code=code, exchange="SSE", board="main", listing_date=dt.date(2015, 1, 5),
            delisting_date=delist_date, status_intervals=st,
        ))
        for year in range(2013, 2022):
            if missing_stock_fin == (code, year):
                continue
            fin.extend(_fin_series(code, year))
        for year in range(2014, 2022):
            code_name = IND[code]
            if industry_change and code == industry_change[0] and year >= industry_change[3]:
                code_name = industry_change[2]
            ind.append(IndustryObservation(
                stock_code=code, taxonomy="capco_association", taxonomy_version="v1",
                level1_code=code_name, level1_name=code_name, level2_code=code_name, level2_name=code_name,
                report_date=dt.date(year, 12, 31), available_at=dt.datetime(year + 1, 4, 30, 8, 0),
                certified=True, source="synthetic",
                availability_basis="max_statutory_and_announcement",
                statutory_deadline=dt.date(year + 1, 4, 30),
                actual_announcement_at=dt.datetime(year + 1, 4, 30, 8, 0),
                announcement_evidence_ref=f"synthetic:ind:{code}:{year}",
            ))
        for year in range(2018, 2023):
            shares.append(ShareObservation(
                stock_code=code, effective_date=dt.date(year, 1, 2), total_shares=1_000_000_000.0,
                available_at=dt.datetime(year, 1, 2, 8, 0),
            ))
        rows = []
        prev = 10.0 + CODES.index(code)
        for idx, day in enumerate(CAL):
            op = prev
            close = prev * (1.0 + 0.0004 + 0.0003 * __import__("math").sin(idx * 0.07 + CODES.index(code)))
            up, dn = prev * 1.1, prev * 0.9
            rows.append(make_bar(
                code, day, open=op, high=min(max(op, close) * 1.004, up),
                low=max(min(op, close) * 0.996, dn), close=close, pre_close=prev,
                volume=50_000_000.0,
            ))
            prev = close
        if delisting and code == delisting[0]:
            rows = [b for b in rows if b.trade_date <= delisting[1]]
            last_close = rows[-1].close
            if delisting[2]:
                terminals[code] = TerminalInfo(
                    code, settlement_status="settled", settlement_type="cash_offer",
                    offer_price=round(last_close * 0.95, 2), evidence_id="test-terminal",
                )
            else:
                terminals[code] = TerminalInfo(
                    code, settlement_status="delist_settlement_missing", evidence_id="test-terminal-missing",
                )
        prices[code] = rows
    if corrected is not None:
        code, year = corrected
        base = _fin_series(code, year)
        corr_avail = dt.datetime(year + 1, 5, 10, 8, 0)
        for obs in base:
            if obs.field_name in ("operating_profit", "total_profit", "income_tax", "net_profit", "parent_net_profit"):
                factor = 0.2 if obs.field_name not in ("income_tax",) else 1.0
                new_val = obs.value * factor
                if obs.field_name in ("total_profit",):
                    new_val = obs.value * 0.2
                if obs.field_name == "income_tax":
                    new_val = obs.value * 0.2
                if obs.field_name in ("net_profit", "parent_net_profit"):
                    new_val = obs.value * 0.2
                fin.append(FinancialObservation(
                    stock_code=code, statement=obs.statement, report_date=obs.report_date,
                    field_name=obs.field_name, value=float(new_val), available_at=corr_avail,
                    version_key=f"{code}-{year}-{obs.field_name}-corr", certified=True,
                    revision_kind="correction", version_order=1, announcement_id="corr-ann",
                    observation_kind="annual_report",
                ))
    bench = []
    level = 1000.0
    for idx, day in enumerate(CAL):
        op = level
        close = level * (1.0 + 0.0003 + 0.0002 * __import__("math").sin(idx * 0.05))
        bench.append(BenchmarkPoint("BM", day, close=close, open=op, is_total_return=benchmark_tr))
        level = close
    return SyntheticBacktestData(
        calendar=CAL, securities=securities, prices=prices, financial=fin, industry=ind,
        shares=shares, benchmarks={"BM": bench}, terminals=terminals,
    )


def _rule(industry_threshold=0.045, stock_threshold=0.05):
    return {
        "name": "test_rule", "match": "all",
        "conditions": [
            {"field": "industry.roic_nopat_median_5y", "op": ">=", "value": industry_threshold},
            {"field": "stock.roic_nopat", "op": ">=", "value": stock_threshold},
        ],
        "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1},
    }


# ── PIT 财务：旧值/更正值时点、cutoff 必需 ──────────────────────────────
def test_financial_at_requires_cutoff_and_old_correction_values_differ():
    data = make_fixture(corrected=("S2", 2019))
    cutoff_before = dt.datetime(2020, 5, 1, 15, 0)   # 更正 2020-05-10 08:00 之前
    cutoff_after = dt.datetime(2020, 6, 1, 15, 0)    # 之后
    before = data.financial_at("S2", dt.date(2019, 12, 31), cutoff_before, fields=("operating_profit", "net_profit"))
    after = data.financial_at("S2", dt.date(2019, 12, 31), cutoff_after, fields=("operating_profit", "net_profit"))
    assert before["operating_profit"].value > after["operating_profit"].value
    assert before["operating_profit"].revision_kind == "original"
    assert after["operating_profit"].revision_kind == "correction"
    # 未更正字段（revenue）在更正前后同值且仍是 original
    b_rev = data.financial_at("S2", dt.date(2019, 12, 31), cutoff_before, fields=("revenue",))
    a_rev = data.financial_at("S2", dt.date(2019, 12, 31), cutoff_after, fields=("revenue",))
    assert b_rev["revenue"].value == pytest.approx(a_rev["revenue"].value)
    assert a_rev["revenue"].revision_kind == "original"
    with pytest.raises(FutureDataError):
        data.financial_at("S2", dt.date(2019, 12, 31), None)  # 不给 cutoff 即拒绝 latest


def test_rule_groups_use_old_value_before_correction_and_new_after():
    data = make_fixture(corrected=("S2", 2019))
    r = _rule()
    before = classify_universe(data, dt.date(2020, 5, 1), rule=r)
    after = classify_universe(data, dt.date(2020, 6, 1), rule=r)
    assert {e["stock_code"] for e in before["entries"] if e["group"] == "A"} == {"S1", "S2", "S3"}
    assert {e["stock_code"] for e in after["entries"] if e["group"] == "A"} == {"S1", "S3"}
    assert {e["stock_code"] for e in after["entries"] if e["group"] == "B"} == {"S2", "S4", "S5", "S6"}
    # S2 的 2019 年经更正的 NOPAT ROIC 下降但没有被错误置 None
    sm = build_stock_metrics(data, "S2", dt.datetime(2020, 6, 1, 15, 0), target_year=2019)
    assert sm["metrics"]["roic_nopat"] < 0.05


def test_latest_restated_panel_is_labeled_and_never_used_for_ab():
    data = make_fixture(corrected=("S2", 2019))
    p_old = compute_industry_panel(data, "2020-05-01", mode="P")
    l_panel = compute_industry_panel(data, "2020-05-01", mode="L")
    p_after = compute_industry_panel(data, "2020-06-01", mode="P")
    c1_old = next(r for r in p_old["rows"] if r["industry_code"] == "C1")
    l_c1 = next(r for r in l_panel["rows"] if r["industry_code"] == "C1")
    c1_after = next(r for r in p_after["rows"] if r["industry_code"] == "C1")
    assert p_old["backtest_eligible"] is True and l_panel["backtest_eligible"] is False
    assert "latest_restated_view" in l_panel["warnings"]
    # L 面板用更正后的值（S2 低 ROIC 拉低 C1 中位），P 机构时点用旧值；更正后 P 才追上 L
    assert c1_old["metrics"]["roic_nopat_median"]["value"] == pytest.approx(0.14, abs=1e-3)
    assert l_c1["metrics"]["roic_nopat_median"]["value"] < c1_old["metrics"]["roic_nopat_median"]["value"]
    assert c1_after["metrics"]["roic_nopat_median"]["value"] == pytest.approx(l_c1["metrics"]["roic_nopat_median"]["value"], abs=1e-3)
    # P 面板带 cutoff；L 的 latest_restated 不得进入 A/B 分类（classify 只接受 P 面板）
    with pytest.raises(FutureDataError):
        data.industry_as_of("S1", None, taxonomy="capco_association")


def test_industry_change_does_not_leak_backwards():
    data = make_fixture(industry_change=("S5", "K1", "C1", 2020))
    r = {"name": "stock_only", "match": "all", "conditions": [
        {"field": "stock.roic_nopat", "op": ">=", "value": 0.0},
    ], "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1}}
    old = classify_universe(data, dt.date(2020, 5, 1), rule=r)
    new = classify_universe(data, dt.date(2021, 5, 3), rule=r)
    assert next(e for e in old["entries"] if e["stock_code"] == "S5")["industry_code"] == "K1"
    assert next(e for e in new["entries"] if e["stock_code"] == "S5")["industry_code"] == "C1"
    # 同一票在各自时点只出现一次
    for res in (old, new):
        codes = [e["stock_code"] for e in res["entries"]]
        assert len(codes) == len(set(codes))
    p_old = compute_industry_panel(data, "2020-05-01", mode="P")
    p_new = compute_industry_panel(data, "2021-05-03", mode="P")
    k1_old = next(r for r in p_old["rows"] if r["industry_code"] == "K1")
    k1_new = next(r for r in p_new["rows"] if r["industry_code"] == "K1")
    assert k1_old["n_stocks"] == 2 and k1_new["n_stocks"] == 1  # S5 2021 起在 C1，不回写 K1
    c1_new = next(r for r in p_new["rows"] if r["industry_code"] == "C1")
    assert c1_new["n_stocks"] == 4


def test_rule_rejects_current_snapshot_fields_and_bad_operators():
    for field in ("stock.current_st", "industry.current_industry", "indicator_snapshot.roic",
                  "stock.latest_restated_roic", "industry.csrc_l1", "stock.is_st"):
        with pytest.raises(RuleError):
            normalize_rule({"conditions": [{"field": field, "op": ">=", "value": 0}]})
    with pytest.raises(RuleError):
        normalize_rule({"conditions": [{"field": "stock.roic_nopat", "op": "~=", "value": 0.1}]})
    with pytest.raises(RuleError):
        normalize_rule({"conditions": []})


def test_abue_partition_and_u_not_silently_merged_into_b():
    # S3 缺 2018 年财务：无法判定 → U（不是 B，也不是 E）；A=2,B=3,U=1。
    data = make_fixture(missing_stock_fin=("S3", 2018))
    r = _rule()
    res = classify_universe(data, dt.date(2020, 5, 1), rule=r)
    groups = {e["stock_code"]: e["group"] for e in res["entries"]}
    assert groups["S3"] == "U"
    assert groups["S1"] == groups["S2"] == "A"
    assert groups["S4"] == groups["S5"] == groups["S6"] == "B"
    c = res["counts"]
    assert (c["A"], c["B"], c["U"], c["E"]) == (2, 3, 1, 0)
    assert c["A"] + c["B"] + c["U"] + c["E"] == c["universe_listed_asof"] == len(res["entries"]) == 6
    assert res["partition_ok"] is True
    s3 = next(e for e in res["entries"] if e["stock_code"] == "S3")
    assert any("stock.roic_nopat:missing_or_unavailable" in x for x in s3["reasons"])
    # U 原因被计入计数，不被丢进 B
    assert "stock.roic_nopat:missing_or_unavailable" in c["u_reasons"]
    # 事件研究：U 比例 1/6 > 默认上限 5% → 必须不得 CERTIFIED
    defn = {
        "mode": "research_ab", "rule": r, "benchmark_id": "BM",
        "formation": {"frequency": "annual", "start": "2020-01-01", "end": "2021-12-31", "holding_days": 40},
        "thresholds": {"min_A": 2, "min_B": 2, "max_u_ratio": 0.05, "max_unprovable_ratio": 0.05},
    }
    run = run_backtest(defn, data)
    assert "u_ratio_above_threshold" in run["reason_codes"]
    assert run["payload"]["overall_verdict"] == "PARTIAL"
    cohort = run["payload"]["cohorts"][0]
    assert cohort["counts"]["U"] == 1 and cohort["verdict"] != "CERTIFIED"


def test_e_exclusions_are_asof_state_not_current_flags():
    # S4 2021 年 ST：2020 形成日应正常在 B，2021 形成日应 E，且不读当前 is_st。
    data = make_fixture(st_stock="S4")
    r = _rule()
    old = classify_universe(data, dt.date(2020, 5, 1), rule=r)
    new = classify_universe(data, dt.date(2021, 5, 3), rule=r)
    assert next(e for e in old["entries"] if e["stock_code"] == "S4")["group"] == "B"
    e_new = next(e for e in new["entries"] if e["stock_code"] == "S4")
    assert e_new["group"] == "E" and "st" in e_new["reasons"]
    assert new["counts"]["E"] == 1
    # 新股未上市 / 已退市不计入 listed universe；后来退市但形成日仍上市的必须在池中
    secs = list(data.securities())
    secs.append(SecurityInfo(stock_code="LATE", exchange="SSE", board="main",
                             listing_date=dt.date(2022, 1, 4)))
    secs.append(SecurityInfo(stock_code="GONE", exchange="SSE", board="main",
                             listing_date=dt.date(2015, 1, 5), delisting_date=dt.date(2020, 1, 2)))
    from app.core.backtest.data import SyntheticBacktestData as SBD

    data2 = SBD(
        calendar=data.trading_dates(), securities=secs,
        prices={s.stock_code: data.price_bars(s.stock_code) for s in data.securities()},
        financial=[], industry=[], shares=[], benchmarks={},
    )
    res = classify_universe(data2, dt.date(2020, 5, 1), rule={"name": "x", "conditions": [
        {"field": "stock.roic_nopat", "op": ">=", "value": 0.0},
    ]})
    assert "LATE" not in [e["stock_code"] for e in res["entries"]]
    assert "GONE" not in [e["stock_code"] for e in res["entries"]]
    assert res["outside_universe"].get("not_yet_listed") == 1
    assert res["outside_universe"].get("delisted_before_or_on") == 1
    assert res["partition_ok"] is True


def test_industry_panel_metric_rules_and_reasons():
    data = make_fixture()
    panel = compute_industry_panel(data, "2022-05-02", mode="P", hurdle=0.08)
    c1 = next(r for r in panel["rows"] if r["industry_code"] == "C1")
    m = c1["metrics"]
    # S1 0.18, S2 0.14, S3 0.10（NOPAT ROIC）；中位=0.14；全部 >8% 固定门槛 → share=1.0
    assert m["roic_nopat_median"]["value"] == pytest.approx(0.14, abs=1e-3)
    assert m["roic_hurdle_share"]["value"] == pytest.approx(1.0)
    assert m["roic_nopat_median_5y"]["value"] is not None
    assert m["cr3"]["value"] == pytest.approx(1.0)  # 仅 3 家，全部计入 top3
    assert m["hhi"]["value"] is not None and 0 < m["hhi"]["value"] <= 10000
    assert m["cr5"]["value"] is None and "fewer_than_5" in m["cr5"]["null_reason"]
    assert m["leader_top3_stability"]["value"] == pytest.approx(1.0)
    assert m["capex_to_ocf"]["value"] == pytest.approx(0.3, abs=1e-6)
    assert m["fcf_to_net_profit"]["value"] == pytest.approx(0.875, abs=1e-6)  # (1.25*0.7)/1 = 0.875
    assert m["pe_median"]["value"] is not None and m["pe_median"]["n_effective"] == 3
    assert m["pe_percentile"]["value"] is not None
    assert m["pe_percentile"]["unit"] == "percentile_0_100"
    assert c1["details"]["concentration_basis"] == "listed_company_disclosed_revenue_proxy"
    assert c1["details"]["leader_membership_basis"] == "asof_cohort"
    assert "valuation_membership_basis" in c1["details"]
    # 单家 J1：CR3 不足 3 家 → null + 原因；不是 0
    j1 = next(r for r in panel["rows"] if r["industry_code"] == "J1")
    assert j1["metrics"]["cr3"]["value"] is None and "fewer_than_3" in j1["metrics"]["cr3"]["null_reason"]
    assert panel["backtest_eligible"] is True and panel["mode"] == "P"
    # 每个指标都有 n_effective/n_total/null_reason/unit/formula
    for row in panel["rows"]:
        for _name, cell in row["metrics"].items():
            assert set(("metric", "value", "unit", "n_effective", "n_total", "null_reason", "formula_version")) <= set(cell)
            assert cell["n_total"] >= cell["n_effective"]


def test_rule_hash_stable_and_demo_l_never_backtest_eligible():
    data = make_fixture()
    p = run_backtest({"mode": "industry_panel", "panel": {"as_of": "2020-05-01", "mode": "L"}}, data)
    assert p["payload"]["backtest_eligible"] is False
    assert p["verdict"] == "PARTIAL" and "latest_restated_descriptive_only" in p["reason_codes"]
    assert p["audit"]["latest_restated_used"] is True
    pp = run_backtest({"mode": "industry_panel", "panel": {"as_of": "2020-05-01", "mode": "P"}}, data)
    assert pp["payload"]["backtest_eligible"] is True
    assert pp["audit"]["latest_restated_used"] is False


def _clone_payload(p, *, industry=None, financial=None):
    return SyntheticBacktestData(
        calendar=p["trading_dates"], securities=p["securities"], prices=p["prices"],
        corporate_actions=p["corporate_actions"], terminals=p["terminals"],
        financial=financial if financial is not None else p["financial_observations"],
        industry=industry if industry is not None else p["industry_observations"],
        shares=p["share_observations"], benchmarks=p["benchmarks"],
    )


def test_industry_late_announcement_not_visible_and_statutory_basis_not_pit_verified():
    """标签法定 4/30、真实财报/公告 5/20、cutoff 5/6：不得给出该股行业标签/分组。"""
    base = make_fixture()
    p = base.snapshot_payload()
    s1_late = None
    inds = []
    for o in p["industry_observations"]:
        if o.stock_code == "S1":
            if o.report_date.year != 2019:
                continue
            s1_late = dataclasses.replace(
                o,
                availability_basis="max_statutory_and_announcement",
                statutory_deadline=dt.date(2020, 4, 30),
                actual_announcement_at=dt.datetime(2020, 5, 20, 20, 0),
                available_at=dt.datetime(2020, 5, 20, 20, 0),
                announcement_evidence_ref="test:late-announcement-2020-05-20",
            )
            inds.append(s1_late)
            continue
        inds.append(o)
    assert s1_late is not None
    data = _clone_payload(p, industry=inds)
    cutoff = dt.datetime(2020, 5, 6, 15, 0)
    assert data.industry_as_of("S1", cutoff, taxonomy="capco_association", certified_only=True) is None
    assert data.industry_as_of("S2", cutoff, taxonomy="capco_association", certified_only=True) is not None
    res = classify_universe(data, dt.date(2020, 5, 6), rule=_rule())
    s1 = next(e for e in res["entries"] if e["stock_code"] == "S1")
    assert s1["group"] == "U"
    assert "missing_or_uncertified_industry" in ";".join(s1["reasons"])
    # 5/20 20:00 之后真实公告可见才可用于分组
    after = data.industry_as_of("S1", dt.datetime(2020, 5, 20, 21, 0), taxonomy="capco_association", certified_only=True)
    assert after is not None and after.available_at == dt.datetime(2020, 5, 20, 20, 0)
    # 构造时 available_at 早于 max(法定截止日, 真实公告) → 拒绝
    with pytest.raises(DataContractError):
        dataclasses.replace(s1_late, available_at=dt.datetime(2020, 4, 30, 8, 0))
    # basis 仅 statutory_report_deadline：即使 certified=True 也不是 P 可认证（pit_verified=False）
    stat = dataclasses.replace(
        s1_late, availability_basis="statutory_report_deadline", certified=True,
        available_at=dt.datetime(2020, 4, 30, 8, 0),
    )
    assert stat.pit_verified is False
    stat_inds = [stat if o.stock_code == "S1" and o.report_date.year == 2019 else o for o in inds]
    data_stat = _clone_payload(p, industry=stat_inds)
    assert data_stat.industry_as_of("S1", cutoff, taxonomy="capco_association", certified_only=True) is None
    # L/描述性路径仍可读取该观察（但明确不可回测）
    assert data_stat.industry_as_of("S1", None, taxonomy="capco_association", allow_latest=True) is not None
    panel_p = compute_industry_panel(data_stat, "2022-05-02", mode="P")
    assert "S1" in panel_p["industry_unknown_codes"] or all(
        m["value"] is None for m in panel_p["rows"][0]["metrics"].values()
    )
    # 认证撤回（全 certified=False）→ P 面板无行，不得复用旧结论
    uncert_inds = [dataclasses.replace(o, certified=False) for o in p["industry_observations"]]
    data_unc = _clone_payload(p, industry=uncert_inds)
    run_p = run_backtest({"mode": "industry_panel", "panel": {"as_of": "2022-05-02", "mode": "P"}}, data_unc)
    assert run_p["verdict"] == "FAIL" and "no_industry_panel_rows" in run_p["reason_codes"]


def test_express_report_is_not_treated_as_annual_financials():
    base = make_fixture()
    p = base.snapshot_payload()
    s1_2019 = [o for o in _fin_series("S1", 2019)]
    express = [
        dataclasses.replace(
            o, observation_kind="express_report", available_at=dt.datetime(2020, 1, 20, 8, 0),
            version_key=f"express-{o.field_name}", announcement_id="express-2019",
        )
        for o in s1_2019
    ]
    data = _clone_payload(p, financial=[*p["financial_observations"], *express])
    cutoff_ex = dt.datetime(2020, 2, 14, 15, 0)
    sm = build_stock_metrics(data, "S1", cutoff_ex, target_year=2019)
    assert sm["target_year_available"] is False
    assert sm["metrics"]["roic_nopat"] is None  # 快报不得当年报
    stock_rule = {"name": "stock_only", "match": "all",
                  "conditions": [{"field": "stock.roic_nopat", "op": ">=", "value": 0.05}],
                  "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1}}
    early = classify_universe(data, dt.date(2020, 2, 14), rule=stock_rule)
    assert next(e for e in early["entries"] if e["stock_code"] == "S1")["group"] == "U"
    # 年报 2020-04-20 可见后才可用
    later = classify_universe(data, dt.date(2020, 5, 1), rule=stock_rule)
    assert next(e for e in later["entries"] if e["stock_code"] == "S1")["group"] == "A"


def test_panel_verdict_small_sample_or_missing_core_metrics_not_certified():
    data = make_fixture()
    run = run_backtest({"mode": "industry_panel", "panel": {"as_of": "2022-05-02", "mode": "P"}}, data)
    assert run["verdict"] == "PARTIAL"
    reasons = run["reason_codes"]
    assert any(r.startswith("industry_small_sample:") for r in reasons)
    assert any(r.startswith("industry_metric_unavailable:") for r in reasons) or any(
        r.startswith("industry_small_sample:") for r in reasons
    )
    # 每个 P 行都有 coverage 字段；覆盖不足/核心指标 null 出现即不能 CERTIFIED
    rows = run["payload"]["rows"]
    assert rows and all("coverage" in r["details"] for r in rows)


def test_industry_pit_verified_requires_announcement_evidence_ref():
    """P1 R4：basis/时点齐全但 announcement_evidence_ref 为空 → 不得 pit_verified/P。"""
    base = make_fixture()
    p = base.snapshot_payload()
    inds = []
    for o in p["industry_observations"]:
        if o.stock_code == "S1":
            if o.report_date.year != 2019:
                continue
            no_ref = dataclasses.replace(o, announcement_evidence_ref="")
            assert no_ref.pit_verified is False
            inds.append(no_ref)
        else:
            inds.append(o)
    data = _clone_payload(p, industry=inds)
    assert data.industry_as_of("S1", dt.datetime(2020, 5, 20, 21, 0), taxonomy="capco_association",
                               certified_only=True) is None
    assert data.industry_as_of("S1", None, taxonomy="capco_association", allow_latest=True) is not None
    res = classify_universe(data, dt.date(2020, 5, 20), rule=_rule())
    s1 = next(e for e in res["entries"] if e["stock_code"] == "S1")
    assert s1["group"] == "U"


@pytest.mark.parametrize("field", ["statutory_deadline", "actual_announcement_at", "announcement_evidence_ref"])
def test_industry_pit_verified_requires_all_three_evidence_fields(field):
    base = make_fixture()
    p = base.snapshot_payload()
    obs = next(o for o in p["industry_observations"] if o.stock_code == "S1" and o.report_date.year == 2019)
    missing = dataclasses.replace(obs, **{field: None if field != "announcement_evidence_ref" else ""})
    assert missing.pit_verified is False, field
    assert obs.pit_verified is True
