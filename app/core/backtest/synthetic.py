"""合成/演示数据工厂（纯内存，不读正式库）：用于 tests、demo 与可复play 反例。

``make_bar`` 按交易所规则近似计算涨跌停价（仅测试/演示；真实生产优先使用权威涨跌停表）。
``build_demo_market`` 生成一个含 8 只股票、2018–2024 周内日历、年度财务
（含 600002 的 2018 年真实时点更正）、行业分类切换（600008 自 2020 年报起转行业）、
ST 区间（600005）、停牌（600006 每年 3 月初）、现金分红/送转/配股（600001）、
退市结算（600008 2022-12-30 现金要约）与宽基总收益基准（DEMO300）的演示市场。
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Any

from app.core.backtest.contracts import (
    BenchmarkPoint,
    CorporateActionEvent,
    FinancialObservation,
    IndustryObservation,
    PriceBar,
    SecurityInfo,
    ShareObservation,
    StatusInterval,
    TerminalInfo,
    round_price,
)
from app.core.backtest.data import SyntheticBacktestData
from app.core.backtest.rules import rule_hash

#: 演示/测试用股票池：代码、行业（初始 K1→后来 C1 的 600008 单列）、基础 ROIC 目标。
DEMO_CODES = ("600001", "600002", "600003", "600004", "600005", "600006", "600007", "600008")
DEMO_IND = {c: "C1" for c in ("600001", "600002", "600003", "600004")}
DEMO_IND.update({"600005": "K1", "600006": "K1", "600007": "J1", "600008": "K1"})
#: 税前营业 ROIC 目标（NOPAT ROIC ≈ ×0.75）：1,2,3,4 高→低；5..8 分散。
DEMO_ROIC_PRETAX = {
    "600001": 0.24, "600002": 0.1867, "600003": 0.1467, "600004": 0.0533,
    "600005": 0.0667, "600006": 0.0267, "600007": 0.0133, "600008": 0.0933,
}
DEMO_INDUSTRY_NAMES = {"C1": "制造业", "K1": "房地产业", "J1": "金融业"}


def business_days(start: dt.date, end: dt.date) -> list[dt.date]:
    """周一至周五交易日历（合成/演示用；中国节假日未建模；生产用 trading_dates）。"""
    out: list[dt.date] = []
    day = start
    while day <= end:
        if day.weekday() < 5:
            out.append(day)
        day += dt.timedelta(days=1)
    return out


def limit_prices(board: str | None, is_st: bool, pre_close: float) -> tuple[float, float]:
    """按板块/ST 近似计算涨跌停价（仅供合成/演示；真实回测应使用权威逐日涨跌停事实）。"""
    if board in ("chinext", "star"):
        rate = 0.20
    elif board == "bse":
        rate = 0.30
    else:
        rate = 0.05 if is_st else 0.10
    return round_price(pre_close * (1.0 + rate)), round_price(pre_close * (1.0 - rate))


def make_bar(
    code: str,
    day: dt.date,
    *,
    open: float,
    high: float,
    low: float,
    close: float,
    pre_close: float,
    volume: float | None = 50_000_000.0,
    tradestatus: int = 1,
    is_st: bool | None = False,
    board: str | None = "main",
    up_limit: float | None = None,
    down_limit: float | None = None,
    adjust: str = "raw",
    source: str = "synthetic",
    compute_limits: bool = True,
) -> PriceBar:
    if compute_limits and (up_limit is None or down_limit is None):
        up, dn = limit_prices(board, bool(is_st), pre_close)
        up_limit = up if up_limit is None else up_limit
        down_limit = dn if down_limit is None else down_limit
    return PriceBar(
        stock_code=code, trade_date=day, open=open, high=high, low=low, close=close,
        pre_close=pre_close, volume=volume, turnover=None, tradestatus=tradestatus,
        is_st=is_st, up_limit=up_limit, down_limit=down_limit, adjust=adjust, source=source,
    )


def _fin(
    code: str, statement: str, report_date: dt.date, field: str, value: float,
    available_at: dt.datetime, *, version_key: str, certified: bool = True,
    revision_kind: str = "original", version_order: int = 0, announcement_id: str = "",
) -> FinancialObservation:
    return FinancialObservation(
        stock_code=code, statement=statement, report_date=report_date, field_name=field,
        value=float(value), available_at=available_at, version_key=version_key,
        announcement_id=announcement_id, revision_kind=revision_kind, certified=certified,
        unit="CNY", period_start=dt.date(report_date.year, 1, 1), period_end=report_date,
        version_order=version_order, source="synthetic_demo", observation_kind="annual_report",
    )


def _annual_financials(
    code: str, year: int, roic_pretax: float, *, listed_scale: float = 1.0
) -> tuple[float, float, float, float, float, float, float, float, dict[str, float]]:
    """返回某年财务字段 dict（与正式库规范字段名一致）。"""
    i = DEMO_CODES.index(code)
    equity = (80.0 + 10.0 * (i + 1)) * (1.06 ** (year - 2014))
    debt = 25.0  # 10 短借 + 10 长借 + 5 应付债券
    ic = equity + debt
    prev_equity = (80.0 + 10.0 * (i + 1)) * (1.06 ** (year - 2015))
    prev_ic = prev_equity + debt
    avg_ic = (ic + prev_ic) / 2.0
    operating_profit = avg_ic * roic_pretax
    total_profit = operating_profit * 1.10
    income_tax = total_profit * 0.25
    net_profit = total_profit - income_tax
    revenue = avg_ic * (1.7 + 0.18 * i) * (1.0 + 0.01 * (year - 2014))
    ocf = net_profit * 1.25
    capex = ocf * 0.30
    fields = {
        "revenue": revenue,
        "operating_profit": operating_profit,
        "total_profit": total_profit,
        "income_tax": income_tax,
        "net_profit": net_profit,
        "parent_net_profit": net_profit,
        "total_equity": equity,
        "total_equity_parent": equity,
        "total_assets": equity + debt + 15.0,
        "total_liabilities": debt + 15.0,
        "short_term_loans": 10.0,
        "long_term_loans": 10.0,
        "bonds_payable": 5.0,
        "cf_from_operating": ocf,
        "capex": capex,
    }
    return fields


def build_demo_market() -> SyntheticBacktestData:
    cal_start, cal_end = dt.date(2014, 1, 2), dt.date(2024, 12, 31)
    calendar = business_days(cal_start, cal_end)
    # ── 证券与状态 ────────────────────────────────────────────────────
    securities: list[SecurityInfo] = []
    for code in DEMO_CODES:
        st_intervals = ()
        if code == "600005":
            st_intervals = (
                StatusInterval(stock_code=code, kind="st", effective_from=dt.date(2020, 6, 1),
                               effective_to=dt.date(2021, 6, 1), value=True, source="synthetic"),
            )
        delist = dt.date(2022, 12, 30) if code == "600008" else None
        securities.append(SecurityInfo(
            stock_code=code, name=f"演示{code[-2:]}", exchange="SSE", board="main",
            listing_date=dt.date(2015, 1, 5), delisting_date=delist,
            status_intervals=st_intervals, instrument_type="stock", source="synthetic_demo",
        ))
    # ── 年度财务（2014–2023；2018 年报告在 2019-04-20 可见）────────────
    fin: list[FinancialObservation] = []
    stmt_of = {
        "revenue": "income_statement", "operating_profit": "income_statement",
        "total_profit": "income_statement", "income_tax": "income_statement",
        "net_profit": "income_statement", "parent_net_profit": "income_statement",
        "total_equity": "balance_sheet", "total_equity_parent": "balance_sheet",
        "total_assets": "balance_sheet", "total_liabilities": "balance_sheet",
        "short_term_loans": "balance_sheet", "long_term_loans": "balance_sheet",
        "bonds_payable": "balance_sheet",
        "cf_from_operating": "cash_flow", "capex": "cash_flow_activity",
    }
    for code in DEMO_CODES:
        for year in range(2013, 2024):
            fields = _annual_financials(code, year, DEMO_ROIC_PRETAX[code])
            avail = dt.datetime(year + 1, 4, 20, 8, 0)
            announcement_id = f"demo-ann-{code}-{year}"
            for field_name, val in fields.items():
                fin.append(_fin(
                    code, stmt_of[field_name], dt.date(year, 12, 31), field_name, val, avail,
                    version_key=f"{code}-{year}-{field_name}-original",
                    announcement_id=announcement_id,
                ))
            if code == "600002" and year == 2018:
                # 真实时点更正：2020-05-10 08:00 起才可见；只改利润表五项，收入/资产不变
                corr_avail = dt.datetime(2020, 5, 10, 8, 0)
                corr = {
                    "operating_profit": fields["operating_profit"] * 0.55,
                    "total_profit": fields["total_profit"] * 0.60,
                    "income_tax": fields["total_profit"] * 0.60 * 0.25,
                    "net_profit": fields["total_profit"] * 0.60 * 0.75,
                    "parent_net_profit": fields["total_profit"] * 0.60 * 0.75,
                }
                for field_name, val in corr.items():
                    fin.append(_fin(
                        code, "income_statement", dt.date(2018, 12, 31), field_name, val, corr_avail,
                        version_key=f"{code}-2018-{field_name}-correction-1",
                        certified=True, revision_kind="correction", version_order=1,
                        announcement_id="demo-ann-600002-2018-correction",
                    ))
    # ── 行业观察（report 2013–2023；协会口径；披露截止日 4-30 08:00）──
    industry: list[IndustryObservation] = []
    for code in DEMO_CODES:
        for year in range(2013, 2024):
            ind_code = DEMO_IND[code]
            if code == "600008" and year >= 2020:
                ind_code = "C1"  # 2020 年报起转制造业；2021-04-30 08:00 起可知
            industry.append(IndustryObservation(
                stock_code=code, taxonomy="capco_association",
                taxonomy_version="capco_association_v1",
                level1_code=ind_code, level1_name=DEMO_INDUSTRY_NAMES[ind_code],
                level2_code=ind_code + "01", level2_name=DEMO_INDUSTRY_NAMES[ind_code] + "细类",
                report_date=dt.date(year, 12, 31),
                available_at=dt.datetime(year + 1, 4, 30, 8, 0),
                certified=True, source="synthetic_demo", membership_kind="period_tag",
                available_at_precision="date_only_conservative",
                disclosure_source="periodic_report",
                evidence_id=f"demo-ind-{code}-{year}",
                availability_basis="max_statutory_and_announcement",
                statutory_deadline=dt.date(year + 1, 4, 30),
                actual_announcement_at=dt.datetime(year + 1, 4, 30, 8, 0),
                announcement_evidence_ref=f"synthetic:demo-ind-{code}-{year}",
            ))
    # ── 股本（每年 1 月 2 日起 10 亿股）───────────────────────────────
    shares: list[ShareObservation] = []
    for code in DEMO_CODES:
        for year in range(2014, 2025):
            shares.append(ShareObservation(
                stock_code=code, effective_date=dt.date(year, 1, 2), total_shares=1_000_000_000.0,
                available_at=dt.datetime(year, 1, 2, 8, 0), source="synthetic_demo",
            ))
    # ── 原始行情（不含涨跌停/停牌/ST 之外的现实数据）─────────────────
    prices: dict[str, list[PriceBar]] = {}
    last_close_by_code: dict[str, float] = {}
    for i, code in enumerate(DEMO_CODES):
        rows: list[PriceBar] = []
        prev = 10.0 + i
        for idx, day in enumerate(calendar):
            if code == "600008" and day > dt.date(2022, 12, 30):
                break
            st_flag = code == "600005" and dt.date(2020, 6, 1) <= day < dt.date(2021, 6, 1)
            up, dn = limit_prices("main", st_flag, prev)
            suspended = (
                (code == "600006" and day.month == 3 and day.day <= 7)
                or (code == "600007" and day == dt.date(2020, 9, 7))
            )
            if suspended:
                rows.append(make_bar(
                    code, day, open=prev, high=prev, low=prev, close=prev, pre_close=prev,
                    volume=0.0, tradestatus=0, is_st=st_flag, board="main",
                    up_limit=up, down_limit=dn,
                ))
                continue
            gap = 0.0005 * math.sin((i + 1) * 0.7 + idx * 0.03)
            op = prev * (1.0 + gap)
            drift = 0.00045 if i < 4 else 0.00025
            wobble = 0.0008 * math.sin((i + 2) * 1.3 + idx * 0.05)
            close = op * (1.0 + drift + wobble)
            op = min(max(op, dn), up)
            close = min(max(close, dn), up)
            high = min(round_price(max(op, close) * 1.004), up)
            low = max(round_price(min(op, close) * 0.996), dn)
            rows.append(make_bar(
                code, day, open=round_price(op), high=max(high, op, close), low=min(low, op, close),
                close=round_price(close), pre_close=prev,
                volume=50_000_000.0 + 1_000_000.0 * (i + 1) + 5000.0 * idx,
                tradestatus=1, is_st=st_flag, board="main", up_limit=up, down_limit=dn,
            ))
            prev = round_price(close)
        prices[code] = rows
        last_close_by_code[code] = prev
    # ── 公司行动（600001：现金分红、送转、配股；600002：现金分红）────
    actions: list[CorporateActionEvent] = [
        CorporateActionEvent("600001", dt.date(2020, 6, 15), cash_per_share=0.50,
                             evidence_id="demo-act-600001-div-2020", announcement_date=dt.date(2020, 5, 20)),
        CorporateActionEvent("600001", dt.date(2021, 6, 15), cash_per_share=0.30,
                             bonus_per_share=0.10, transfer_per_share=0.20,
                             evidence_id="demo-act-600001-shares-2021", announcement_date=dt.date(2021, 5, 20)),
        CorporateActionEvent("600001", dt.date(2022, 6, 15), rights_ratio=0.15, rights_price=5.0,
                             evidence_id="demo-act-600001-rights-2022", announcement_date=dt.date(2022, 5, 20)),
        CorporateActionEvent("600002", dt.date(2019, 6, 17), cash_per_share=0.20,
                             evidence_id="demo-act-600002-div-2019", announcement_date=dt.date(2019, 5, 20)),
    ]
    terminals = {
        "600008": TerminalInfo(
            "600008", settlement_status="settled", settlement_type="cash_offer",
            offer_price=round_price(last_close_by_code["600008"] * 0.92),
            evidence_id="demo-terminal-600008",
        )
    }
    # ── 独立宽基总收益基准 DEMO300（全收益指数，非股票裸码）──────────
    bench: list[BenchmarkPoint] = []
    level = 1000.0
    for idx, day in enumerate(calendar):
        gap = 0.0002 * math.sin(idx * 0.07)
        op = level * (1.0 + gap)
        ret = 0.00025 + 0.0005 * math.sin(idx * 0.04 + 0.3)
        close = op * (1.0 + ret)
        bench.append(BenchmarkPoint(
            benchmark_id="DEMO300", trade_date=day, close=round_price(close),
            open=round_price(op), is_total_return=True,
            source="synthetic_demo", name="演示宽基总收益指数",
        ))
        level = close
    return SyntheticBacktestData(
        calendar=calendar, securities=securities, prices=prices,
        corporate_actions=actions, terminals=terminals, financial=fin,
        industry=industry, shares=shares, benchmarks={"DEMO300": bench},
    )


def demo_rule() -> dict[str, Any]:
    """演示/验收规则：行业 5 年 ROIC 中位 >= 4.5% 且个股 NOPAT ROIC >= 5.5%。"""
    return {
        "name": "demo_quality_industry",
        "match": "all",
        "conditions": [
            {"field": "industry.roic_nopat_median_5y", "op": ">=", "value": 0.045},
            {"field": "stock.roic_nopat", "op": ">=", "value": 0.055},
        ],
        "eligible": {"include_st": False, "include_suspended": False, "min_listing_years": 1},
    }


def demo_definition(mode: str = "research_ab") -> dict[str, Any]:
    """可直接运行的演示 definition（research_ab / portfolio / industry_panel）。"""
    base: dict[str, Any] = {
        "name": "demo_quality_industry_ab" if mode == "research_ab" else f"demo_quality_industry_{mode}",
        "mode": mode,
        "rule": demo_rule(),
        "formation": {
            "dates": ["2019-05-01", "2020-05-01", "2022-05-02"],
            "holding_days": 250,
        },
        "market": {
            "taxonomy": "capco_association", "level": "L1",
            "lookback_years": 5, "hurdle": 0.08, "hurdle_basis": "after_tax",
        },
        "benchmark_id": "DEMO300",
        "good_outcome": {"kind": "beat_benchmark"},
        "walk_forward": {
            "train_start": "2019-01-01", "train_end": "2020-12-31",
            "test_start": "2022-01-01", "test_end": "2024-12-31",
        },
        "rule_selected_on": "2020-12-31",
        "rule_selection": {
            "selected_on": "2020-12-31",
            "rule_hash": rule_hash(demo_rule()),
            "freeze_hash": "d395a0371764ec929a3ba4038080b4b021eef4310ba24483ef80a701b9725e65",
            "evidence_ref": "app/core/backtest/frozen/demo_quality_industry_v1.json",
            "variant_id": "demo_quality_industry_v1",
            "source_commit": "uncommitted",
        },
        "thresholds": {
            "min_A": 2, "min_B": 2, "max_u_ratio": 0.10, "max_unprovable_ratio": 0.05,
        },
        "execution": {
            "rights_policy": "decline", "entry_defer_days": 0, "require_limit_data": True,
        },
        "portfolio": {
            "initial_cash": 1_000_000.0, "lot_size": 100, "fee_schedule": None,
            "slippage_bps": 5.0, "max_participation_pct": 0.05, "risk_free_rate": 0.0,
            "start_date": "2019-01-02", "end_date": "2024-12-31",
        },
        "research": {"run_ablation": mode == "research_ab"},
        "panel": {"mode": "P", "as_of": "2022-05-02", "cutoff": None},
    }
    return base
