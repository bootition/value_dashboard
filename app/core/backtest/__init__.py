"""可信回测核心（纯函数/可注入数据；不读写正式库、不改共享 app/cli/web/schema）。

入口::

    from app.core.backtest import run_backtest, replay_run, build_demo_market, demo_definition
    data = build_demo_market()
    run = run_backtest(demo_definition("research_ab"), data)
    replay_run(run, data)
    run_pf = run_backtest(demo_definition("portfolio"), data)

真实 staging 接入::

    from app.core.backtest.staging import from_staging_root, StagingData

正式库 ``backtest`` schema 接入（只读）::

    from app.core.backtest.db_source import from_backtest_db
"""

from app.core.backtest.contracts import (
    ENGINE_VERSION,
    EVENT_STUDY_FORMULA_VERSION,
    NAV_METRICS_FORMULA_VERSION,
    PANEL_FORMULA_VERSION,
    BacktestError,
    BenchmarkPoint,
    CorporateActionEvent,
    DataContractError,
    FinancialObservation,
    FutureDataError,
    IndustryObservation,
    PanelMetric,
    PolicyViolation,
    PriceBar,
    RawPriceRequiredError,
    RuleError,
    SecurityInfo,
    ShareObservation,
    StatusInterval,
    TerminalInfo,
    TradingCalendar,
    UncertifiedDataError,
    as_date,
    as_datetime,
    mean,
    median,
    stable_hash,
    stdev,
)
from app.core.backtest.data import BacktestData, SyntheticBacktestData
from app.core.backtest.db_source import DbBacktestData, from_backtest_db
from app.core.backtest.engine import (
    DEFAULT_DEFINITION,
    compare_runs,
    definition_hash,
    normalize_definition,
    replay_run,
    run_backtest,
)
from app.core.backtest.event_study import (
    benchmark_window,
    classify_universe,
    generate_formation_dates,
    run_event_study,
)
from app.core.backtest.fundamentals import (
    STOCK_FIELDS,
    build_stock_metrics,
    compute_year_metrics,
    interval_total_return,
)
from app.core.backtest.industry_panel import (
    DEFAULT_HURDLE,
    DEFAULT_LOOKBACK_YEARS,
    INDUSTRY_METRIC_NAMES,
    compute_industry_panel,
)
from app.core.backtest.metrics import compute_nav_metrics
from app.core.backtest.portfolio import (
    DEFAULT_FEE_SCHEDULE,
    PORTFOLIO_FORMULA_VERSION,
    fee_for_trade,
    run_portfolio,
    sellable_shares,
)
from app.core.backtest.preregistration import (
    build_freeze_document,
    compute_freeze_hash,
    verify_rule_selection_evidence,
)
from app.core.backtest.rules import (
    FORBIDDEN_CURRENT_TOKENS,
    INDUSTRY_CONDITION_FIELDS,
    STOCK_CONDITION_FIELDS,
    normalize_rule,
    rule_hash,
)
from app.core.backtest.staging import StagingData, from_backtest_staging, from_staging_root
from app.core.backtest.synthetic import (
    DEMO_CODES,
    build_demo_market,
    business_days,
    demo_definition,
    demo_rule,
    limit_prices,
    make_bar,
)

__all__ = [
    "ENGINE_VERSION", "EVENT_STUDY_FORMULA_VERSION", "NAV_METRICS_FORMULA_VERSION",
    "PANEL_FORMULA_VERSION", "PORTFOLIO_FORMULA_VERSION", "DEFAULT_DEFINITION", "DEFAULT_HURDLE", "DEFAULT_LOOKBACK_YEARS",
    "DEFAULT_FEE_SCHEDULE", "DEMO_CODES", "STOCK_FIELDS", "INDUSTRY_METRIC_NAMES",
    "INDUSTRY_CONDITION_FIELDS", "STOCK_CONDITION_FIELDS", "FORBIDDEN_CURRENT_TOKENS",
    "BacktestData", "SyntheticBacktestData", "normalize_definition", "definition_hash",
    "BacktestError", "FutureDataError", "UncertifiedDataError", "RuleError", "DataContractError",
    "RawPriceRequiredError", "PolicyViolation", "TradingCalendar", "PanelMetric",
    "BenchmarkPoint", "CorporateActionEvent", "FinancialObservation", "IndustryObservation",
    "PriceBar", "SecurityInfo", "ShareObservation", "StatusInterval", "TerminalInfo",
    "as_date", "as_datetime", "median", "mean", "stdev", "stable_hash",
    "run_backtest", "replay_run", "compare_runs", "run_event_study", "run_portfolio",
    "generate_formation_dates", "classify_universe", "benchmark_window",
    "compute_industry_panel", "build_stock_metrics", "compute_year_metrics",
    "interval_total_return", "compute_nav_metrics", "normalize_rule", "rule_hash",
    "build_freeze_document", "compute_freeze_hash", "verify_rule_selection_evidence",
    "fee_for_trade", "sellable_shares", "build_demo_market", "demo_definition",
    "demo_rule", "business_days", "limit_prices", "make_bar",
    "StagingData", "from_backtest_staging", "from_staging_root",
    "DbBacktestData", "from_backtest_db",
]
