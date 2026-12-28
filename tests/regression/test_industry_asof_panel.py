"""D7 行业面板 mode A（逐期 as-of 未认证近似）引擎回归。

合成内存数据；不读正式库、不写文件。覆盖：
- mode A 选 ``available_at <= as_of 当日 15:00`` 的最新可得逐期标签，不选未来 available 的标签；
- 与 mode L（latest-restated）的成员差异（A 不被未来回填分类影响）；
- payload ``mode=A`` / ``backtest_eligible=False`` / warnings / membership_basis；
- ``run_backtest`` verdict=PARTIAL、reason_codes、audit（pit_only/latest_restated_used/backtest_eligible）。

契约来源：``.planning/2026-12-28-backtest-next/PLAN.md`` §1（D7 mode A）；引擎实现见
``app/core/backtest/industry_panel.py`` / ``engine.py``。所有断言只针对 A/L 描述性面板，P 路径不改。
"""
from __future__ import annotations

import datetime as dt
import math
from pathlib import Path

import pytest

from app.core.backtest import (
    FinancialObservation,
    IndustryObservation,
    SecurityInfo,
    ShareObservation,
    SyntheticBacktestData,
    business_days,
    compute_industry_panel,
    run_backtest,
)
from app.core.backtest.contracts import LATEST_ONLY_DERIVED_SOURCE, BenchmarkPoint
from app.core.backtest.synthetic import make_bar

ROOT = Path(__file__).resolve().parents[2]
CODES = ("S1", "S2", "S3", "S4", "S5")
NOPAT = {"S1": 0.18, "S2": 0.14, "S3": 0.10, "S4": 0.04, "S5": 0.02}
CAL = business_days(dt.date(2018, 1, 2), dt.date(2022, 12, 31))
TAXONOMY = "capco_association"


def _fin_values(code: str, year: int) -> dict[str, float]:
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
    return {k: float(v) for k, v in out.items()}


def _fin_series(
    code: str, year: int, *, include_debt_capex: bool = True
) -> list[FinancialObservation]:
    out = _fin_values(code, year)
    if not include_debt_capex:
        for key in ("short_term_loans", "long_term_loans", "bonds_payable", "capex"):
            out.pop(key, None)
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
    avail = dt.datetime(year + 1, 4, 20, 8, 0)
    return [
        FinancialObservation(
            stock_code=code, statement=stmt[f], report_date=dt.date(year, 12, 31),
            field_name=f, value=float(v), available_at=avail,
            version_key=f"{code}-{year}-{f}-orig", certified=False,
            announcement_id=f"{code}-{year}", source="synthetic",
            observation_kind="annual_report",
        )
        for f, v in out.items()
    ]


def _derived_obs(
    code: str, year: int, field: str, value: float, available_at: dt.datetime
) -> FinancialObservation:
    """separate not_mapped 派生账本行（interest_bearing_debt/capex；非 PIT）。"""
    return FinancialObservation(
        stock_code=code,
        statement="balance_sheet" if field == "interest_bearing_debt" else "cash_flow_activity",
        report_date=dt.date(year, 12, 31), field_name=field, value=float(value),
        available_at=available_at, version_key=f"{code}-{year}-{field}-derived", certified=False,
        announcement_id=f"{code}-{year}-derived", source=LATEST_ONLY_DERIVED_SOURCE,
        observation_kind="annual_report", review_status="not_mapped", usable_pit_candidate=False,
    )


def _industry(code: str, level1: str, report_year: int) -> IndustryObservation:
    """逐期未认证行业标签：report_date=年末，available_at=次年 4 月 30 日（法定披露截止代理）。"""
    return IndustryObservation(
        stock_code=code, taxonomy=TAXONOMY, taxonomy_version="v1",
        level1_code=level1, level1_name=level1, level2_code=level1, level2_name=level1,
        report_date=dt.date(report_year, 12, 31),
        available_at=dt.datetime(report_year + 1, 4, 30, 8, 0),
        certified=False, source="synthetic",
        availability_basis="statutory_deadline_only",
        statutory_deadline=dt.date(report_year + 1, 4, 30),
        evidence_id=f"synthetic:ind:{code}:{report_year}",
    )


def _assemble(
    fin: list[FinancialObservation],
    derived: list[FinancialObservation] | None = None,
) -> SyntheticBacktestData:
    securities, ind, shares, prices = [], [], [], {}
    for code in CODES:
        securities.append(SecurityInfo(
            stock_code=code, exchange="SSE", board="main", listing_date=dt.date(2015, 1, 5),
        ))
        ind.append(_industry(code, "C1", 2019))
        if code == "S1":
            # 未来标签：report_date 2021-12-31，available_at 2022-04-30（在 2021-05-06 之后可得）
            ind.append(_industry("S1", "C2", 2021))
        else:
            ind.append(_industry(code, "C1", 2021))
        for year in range(2018, 2023):
            shares.append(ShareObservation(
                stock_code=code, effective_date=dt.date(year, 1, 2),
                total_shares=1_000_000_000.0, available_at=dt.datetime(year, 1, 2, 8, 0),
            ))
        rows = []
        prev = 10.0 + CODES.index(code)
        for idx, day in enumerate(CAL):
            op = prev
            close = prev * (1.0 + 0.0004 + 0.0003 * math.sin(idx * 0.07 + CODES.index(code)))
            rows.append(make_bar(
                code, day, open=op, high=max(op, close) * 1.004, low=min(op, close) * 0.996,
                close=close, pre_close=prev, volume=50_000_000.0,
            ))
            prev = close
        prices[code] = rows
    bench = []
    level = 1000.0
    for idx, day in enumerate(CAL):
        close = level * (1.0 + 0.0003 + 0.0002 * math.sin(idx * 0.05))
        bench.append(BenchmarkPoint("BM", day, close=close, open=level, is_total_return=True))
        level = close
    return SyntheticBacktestData(
        calendar=CAL, securities=securities, prices=prices, financial=fin, industry=ind,
        latest_only_derived_financial=derived or [],
        shares=shares, benchmarks={"BM": bench}, terminals={},
    )


def make_fixture() -> SyntheticBacktestData:
    """S1 在 2021 年末标签从 C1 变为 C2（available_at=2022-04-30）；其余股票一直 C1。

    - as_of 2021-05-06：S1 的未来 C2 标签（available_at 2022-04-30）尚未可得 → A 走 C1；
      L（latest-restated）却已取到 C2 → A/L 成员差异。
    - as_of 2022-05-06：C2 标签 available_at<=cutoff → A 也归 C2（动态 as-of 成员）。
    """
    fin: list[FinancialObservation] = []
    for code in CODES:
        for year in range(2016, 2022):
            fin.extend(_fin_series(code, year))
    return _assemble(fin)


def make_derived_fixture(*, late_derived: bool = False) -> SyntheticBacktestData:
    """常规财务**不含** short_term_loans/long_term_loans/bonds_payable/capex；
    interest_bearing_debt/capex 只在 separate not_mapped derived 账本（非 PIT）。

    - late_derived=False：derived 行 available_at = 次年 4/20 08:00（<= as_of 2021-05-06 15:00 cutoff），
      A（l_descriptive + cutoff + derived ledger）应能读到并算出 ROIC / capex_to_ocf；
    - late_derived=True：derived 行 available_at = 2022-04-20 08:00（> cutoff），A 不得读这些 future 行
      （ROIC / capex_to_ocf 为 null）；L 无 cutoff（latest-restated）仍可读，用作反证。
    """
    fin: list[FinancialObservation] = []
    derived: list[FinancialObservation] = []
    for code in CODES:
        for year in range(2016, 2022):
            fin.extend(_fin_series(code, year, include_debt_capex=False))
            values = _fin_values(code, year)
            avail = (
                dt.datetime(2022, 4, 20, 8, 0)
                if late_derived else dt.datetime(year + 1, 4, 20, 8, 0)
            )
            debt = (
                values["short_term_loans"] + values["long_term_loans"] + values["bonds_payable"]
            )
            derived.append(_derived_obs(code, year, "interest_bearing_debt", debt, avail))
            derived.append(_derived_obs(code, year, "capex", values["capex"], avail))
    return _assemble(fin, derived)


def test_mode_a_uses_asof_available_label_and_never_future_label() -> None:
    data = make_fixture()
    payload = compute_industry_panel(
        data, "2021-05-06", mode="A", taxonomy=TAXONOMY, level="L1",
        lookback_years=5, hurdle=0.10, hurdle_basis="after_tax",
    )
    assert payload["mode"] == "A"
    assert payload["backtest_eligible"] is False
    assert payload["as_of_date"] == "2021-05-06"
    assert payload["target_year"] == 2020
    assert payload["cutoff"] == "2021-05-06T15:00:00"
    # 在 2021-05-06 15:00，S1 的 C2 标签 available_at=2022-04-30 尚不可得 → 不得选未来标签/未来分类
    codes = {row["industry_code"]: row["n_stocks"] for row in payload["rows"]}
    assert codes == {"C1": 5}, codes
    assert payload["n_industry_unknown"] == 0
    for row in payload["rows"]:
        assert row["mode"] == "A"
        assert row["backtest_eligible"] is False
    for warning in (
        "asof_uncertified_view",
        "backtest_eligible=false",
        "industry_labels_uncertified_asof_available_at_proxy",
    ):
        assert warning in payload["warnings"], warning
    notes = payload["panel_notes"]
    assert "available_at <= as_of 15:00 cutoff" in notes["membership_basis"]
    assert "uncertified" in notes["membership_basis"]
    assert "NOT PIT" in notes["membership_basis"]
    # derive 已成事实后（as_of 2022-05-06），A 动态地跟着标签迁移：S1 → C2
    later = compute_industry_panel(data, "2022-05-06", mode="A", taxonomy=TAXONOMY, level="L1")
    later_codes = {row["industry_code"]: row["n_stocks"] for row in later["rows"]}
    assert later_codes.get("C2") == 1 and later_codes.get("C1") == 4, later_codes
    assert later["cutoff"] == "2022-05-06T15:00:00"


def test_mode_l_latest_restated_differs_from_mode_a_same_asof() -> None:
    data = make_fixture()
    l_panel = compute_industry_panel(data, "2021-05-06", mode="L", taxonomy=TAXONOMY, level="L1")
    a_panel = compute_industry_panel(data, "2021-05-06", mode="A", taxonomy=TAXONOMY, level="L1")
    l_codes = {row["industry_code"]: row["n_stocks"] for row in l_panel["rows"]}
    a_codes = {row["industry_code"]: row["n_stocks"] for row in a_panel["rows"]}
    # L 取全库最新标签（S1 2021 年报 C2，available_at 2022-04-30 也能回填到 2020 目标年）
    assert l_codes == {"C1": 4, "C2": 1}, l_codes
    # A 只认 available_at<=2021-05-06 15:00 的标签（S1 的 C2 尚不可得 → 全 C1）
    assert a_codes == {"C1": 5}, a_codes
    assert l_panel["mode"] == "L" and l_panel["cutoff"] is None
    assert l_panel["backtest_eligible"] is False
    assert "latest_restated_view" in l_panel["warnings"]
    assert "asof_uncertified_view" in a_panel["warnings"]
    assert l_panel["non_pit_latest_only_derived_inputs"]["policy"].startswith("L latest-restated")
    if "non_pit_latest_only_derived_inputs" in a_panel:
        assert a_panel["non_pit_latest_only_derived_inputs"]["policy"].startswith(
            "A as-of uncertified"
        )


def test_run_backtest_mode_a_is_partial_and_audit_refuses_pit_claims() -> None:
    data = make_fixture()
    definition = {
        "mode": "industry_panel",
        "research": {"run_ablation": False},
        "panel": {
            "mode": "A", "as_of": "2021-05-06", "taxonomy": TAXONOMY, "level": "L1",
            "lookback_years": 5, "hurdle": 0.10, "hurdle_basis": "after_tax",
        },
    }
    run = run_backtest(definition, data)
    payload = run["payload"]
    assert payload["mode"] == "A"
    assert payload["backtest_eligible"] is False
    assert payload["cutoff"] == "2021-05-06T15:00:00"
    assert run["verdict"] == "PARTIAL"
    assert run["reason_codes"] == ["asof_uncertified_approximation", "backtest_eligible=false"]
    audit = run["audit"]
    assert audit["pit_only"] is False
    assert audit["latest_restated_used"] is False
    assert audit["backtest_eligible"] is False
    assert audit["lookahead_guard"] is True
    assert all(
        row["mode"] == "A" and row["backtest_eligible"] is False for row in payload["rows"]
    )


def _real_db_path() -> Path | None:
    for base in (ROOT, *ROOT.parents):
        candidate = base / "data" / "valuedashboard.duckdb"
        if candidate.is_file():
            return candidate
    return None


def test_real_db_small_sample_asof_membership_differs_from_latest_restated_if_db_present() -> None:
    """可选：正式库只读 5 只股票，A（2021-05-06 可得标签）vs L（全库最新标签）行业成员不同。

    该样本经只读探针挑选（csrc_2012）：000409/000032/000509/000524/000785 在 as_of 2021-05-06
    的可得标签与最新标签分属不同 L1；仅读正式库、不改任何数据。正式库不在本环境时 skip。
    """
    db = _real_db_path()
    if db is None:
        pytest.skip("正式库 data/valuedashboard.duckdb 不在当前环境")
    pytest.importorskip("duckdb")
    from app.core.backtest.db_source import from_backtest_db

    codes = ["000409", "000032", "000509", "000524", "000785"]
    try:
        data = from_backtest_db(
            db, stock_codes=codes, date_from="2014-01-01", date_to="2025-05-06",
            benchmark_id="000300",
        )
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"正式库 backtest schema 不可读: {type(exc).__name__}: {exc}")
    a = compute_industry_panel(data, "2021-05-06", mode="A", taxonomy="csrc_2012", level="L1")
    l_panel = compute_industry_panel(data, "2021-05-06", mode="L", taxonomy="csrc_2012", level="L1")
    a_rows = {row["industry_code"]: row["n_stocks"] for row in a["rows"]}
    l_rows = {row["industry_code"]: row["n_stocks"] for row in l_panel["rows"]}
    # A 按 as-of 2021-05-06 可得标签分组；L 按 2023-03-31 最新标签回填 → 成员集合完全不同
    assert a_rows == {"C": 1, "F": 2, "H": 1, "S": 1}, a_rows
    assert l_rows == {"E": 1, "I": 1, "L": 2, "Q": 1}, l_rows
    assert a["mode"] == "A" and a["backtest_eligible"] is False
    assert a["cutoff"] == "2021-05-06T15:00:00"
    assert l_panel["mode"] == "L" and l_panel["cutoff"] is None
    cutoff = dt.datetime(2021, 5, 6, 15, 0)
    obs_a = data.industry_as_of(
        "000409", cutoff, taxonomy="csrc_2012", level="L1",
        certified_only=False, allow_latest=False,
    )
    obs_l = data.industry_as_of(
        "000409", None, taxonomy="csrc_2012", level="L1",
        certified_only=False, allow_latest=True,
    )
    assert obs_a is not None and obs_a.code_for("L1")[0] == "S"
    assert obs_a.report_date.isoformat() == "2021-03-31"
    assert obs_a.available_at <= cutoff
    assert obs_a.certified is False and obs_a.pit_verified is False
    assert obs_l is not None and obs_l.code_for("L1")[0] == "I"
    assert obs_l.report_date.isoformat() == "2023-03-31"
    assert "industry_labels_uncertified_asof_available_at_proxy" in a["warnings"]


def test_mode_a_reads_cutoff_visible_not_mapped_derived_ledger_mf2() -> None:
    """MF-2：常规财务不含债务明细/capex，仅 separate not_mapped derived 账本有值。

    A 用 l_descriptive + allow_latest=True（并入 derived）+ cutoff 仍生效：
    derived 行 available_at<=cutoff（2021-04-20 <= 2021-05-06 15:00）时必须入选，
    使 ROIC(NOPAT) 与 capex_to_ocf 有值；且不能靠合成 fixture 自带的 short_term_loans 等字段。
    """
    data = make_derived_fixture(late_derived=False)
    payload = compute_industry_panel(data, "2021-05-06", mode="A", taxonomy=TAXONOMY, level="L1")
    row = next(r for r in payload["rows"] if r["industry_code"] == "C1")
    roic = row["metrics"]["roic_nopat_median"]
    capex = row["metrics"]["capex_to_ocf"]
    assert roic["value"] is not None and roic["status"] == "ok", roic
    assert capex["value"] is not None and capex["status"] == "ok", capex
    # 与常规字段同样有值的 baseline 同值：证明 derived 账本补上了缺失的债务明细/capex
    baseline = compute_industry_panel(
        make_fixture(), "2021-05-06", mode="A", taxonomy=TAXONOMY, level="L1"
    )
    base_row = next(r for r in baseline["rows"] if r["industry_code"] == "C1")
    assert roic["value"] == pytest.approx(base_row["metrics"]["roic_nopat_median"]["value"])
    assert capex["value"] == pytest.approx(base_row["metrics"]["capex_to_ocf"]["value"])
    warning = next(
        (
            w for w in payload["warnings"]
            if w.startswith("asof_uncertified_uses_not_mapped_derived_inputs:")
        ),
        None,
    )
    assert warning is not None
    assert "interest_bearing_debt" in warning and "capex" in warning
    assert "NON_PIT" in warning and "NOT_backtest_eligible" in warning
    derived = payload["non_pit_latest_only_derived_inputs"]
    assert derived["present"] is True
    assert "interest_bearing_debt" in derived["fields_stock_year_counts"]
    assert "capex" in derived["fields_stock_year_counts"]
    assert derived["policy"].startswith("A as-of uncertified descriptive only")
    notes = payload["panel_notes"]
    assert "A mode only" in notes["latest_only_derived_inputs"]
    assert "not_mapped derived fields" in notes["latest_only_derived_inputs"]
    assert "uncertified approximation, NOT PIT" in notes["membership_basis"]
    assert row["mode"] == "A" and row["backtest_eligible"] is False


def test_mode_a_excludes_derived_rows_available_after_cutoff_mf2_negative() -> None:
    """MF-2 负例：derived 行 available_at=2022-04-20 > cutoff 2021-05-06 15:00 → A 不得入选。

    同一数据 L（无 cutoff、latest-restated）能读到这些行并算出 ROIC/capex，反证是 A 的 cutoff 生效，
    而不是数据缺失导致的 null。
    """
    data = make_derived_fixture(late_derived=True)
    payload = compute_industry_panel(data, "2021-05-06", mode="A", taxonomy=TAXONOMY, level="L1")
    row = next(r for r in payload["rows"] if r["industry_code"] == "C1")
    roic = row["metrics"]["roic_nopat_median"]
    capex = row["metrics"]["capex_to_ocf"]
    assert roic["value"] is None and roic["status"] != "ok"
    assert roic["null_reason"]
    assert capex["value"] is None and capex["status"] != "ok"
    assert capex["null_reason"]
    assert payload["non_pit_latest_only_derived_inputs"]["present"] is False
    assert not any(
        w.startswith("asof_uncertified_uses_not_mapped_derived_inputs:")
        for w in payload["warnings"]
    )
    l_panel = compute_industry_panel(data, "2021-05-06", mode="L", taxonomy=TAXONOMY, level="L1")
    l_row = next(r for r in l_panel["rows"] if r["industry_code"] == "C1")
    assert l_row["metrics"]["roic_nopat_median"]["value"] is not None
    assert l_row["metrics"]["capex_to_ocf"]["value"] is not None
    assert any(
        w.startswith("latest_restated_uses_not_mapped_derived_inputs:")
        for w in l_panel["warnings"]
    )
    assert l_panel["non_pit_latest_only_derived_inputs"]["present"] is True


def test_real_db_000002_mode_a_roic_not_null_via_derived_if_db_present() -> None:
    """推荐项（只读，可选）：真实库 000002 @ as-of 2021-05-06 → A 的 ROIC 中位非空。"""
    db = _real_db_path()
    if db is None:
        pytest.skip("正式库 data/valuedashboard.duckdb 不在当前环境")
    pytest.importorskip("duckdb")
    from app.core.backtest.db_source import from_backtest_db

    try:
        data = from_backtest_db(
            db, stock_codes=["000002"], date_from="2014-01-01", date_to="2021-05-06",
            benchmark_id="000300",
        )
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"正式库 backtest schema 不可读: {type(exc).__name__}: {exc}")
    payload = compute_industry_panel(data, "2021-05-06", mode="A", taxonomy="csrc_2012", level="L1")
    assert payload["mode"] == "A" and payload["backtest_eligible"] is False
    assert payload["cutoff"] == "2021-05-06T15:00:00"
    roic_values = [
        row["metrics"]["roic_nopat_median"]["value"] for row in payload["rows"]
    ]
    assert any(value is not None for value in roic_values), roic_values
    assert any(
        w.startswith("asof_uncertified_uses_not_mapped_derived_inputs:")
        for w in payload["warnings"]
    )


def test_mode_a_rejects_explicit_cutoff_later_than_as_of() -> None:
    """N-6：A 显式 panel.cutoff 晚于 as_of 15:00 必须拒绝（防绕过 as-of 时点）。"""
    data = make_fixture()
    with pytest.raises(ValueError, match="cutoff must not be later than as_of 15:00"):
        compute_industry_panel(
            data, "2021-05-06", mode="A", taxonomy=TAXONOMY, level="L1",
            cutoff=dt.datetime(2021, 5, 7, 0, 0),
        )
