"""Schema 定义与迁移机制

版本化 Schema 管理：通过 SQLite 中的 schema_migrations 表跟踪已应用的迁移。
每次启动时检查并执行未应用的迁移。

DuckDB 表：分析数据（价格、财务、指标快照、溯源审计）
SQLite 表：操作数据（DSL、规则、自选、覆写、计划、日志）
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.path_policy import DatabasePathSet, PathIsolationError
from app.core.storage.sqlite_store import SQLiteStore
from app.core.watchlist_groups import DEFAULT_GROUP_NAME
from app.core.watchlist_ops import CREATE_INDEX_SQL as OPS_CREATE_INDEX_SQL
from app.core.watchlist_ops import CREATE_TABLE_SQL as OPS_CREATE_TABLE_SQL

logger = logging.getLogger(__name__)

# 当前 schema 版本（依据 S3 方案 C 快速启动依据）：
# 任何迁移新增后必须递增对应常量，否则 skip_if_current 会错误跳过待应用迁移。
DUCKDB_SCHEMA_VERSION = 55
SQLITE_SCHEMA_VERSION = 23

# ─── v50：被判「没用」的二级索引全清单（唯一来源）─────────────────────────
# 依据 reports/151（2026-11-21 逐索引 A/B 实测，副本上真跑，每索引 3 次取中位数）
# ＋ 2026-11-21 独立审查对"机制解释"的纠正（下面第 1 条就是纠正，别再翻回旧说法）：
#   · **DuckDB 1.5.5 是会选这批 ART 索引的**：`EXPLAIN ANALYZE` 下等值查询的计划节点就是
#     `Type: Index Scan`（22.9M 行 source_audit 实测 0.49ms；DROP 后同一查询 24.57ms；
#     重建索引后 0.42ms）。普通 `EXPLAIN` 不打印 `INDEX_SCAN`，所以
#     "EXPLAIN 全是 SEQ_SCAN ⇒ 这批 ART 索引被优化器弃用"是**错的机制解释，已作废**。
#   · 真正的判决理由：**这些索引的列与真实查询形状不匹配** —— 代码里做的是 JOIN /
#     `IN (子查询)` / 范围扫描，**没有任何 `col = 字面量`** 这种形状；42 条真实代码路径
#     查询删索引后**没有一条变慢 ≥2 倍**（最慢 1.43 倍、绝对值 <2ms）。
#   · 30 个里有 11 个的列是 PRIMARY KEY 的**严格前缀**（PK 的 ART 已经覆盖前缀查找）。
#   · 留在库里的代价是真实的：每次 DELETE/INSERT 都要维护 ART；CREATE INDEX 在
#     source_audit（22.9M 行）上要 34s，索引一旦与堆失步就抛
#     `DuckDBIndexInconsistencyError`，把整轮自动更新打死（reports/136 §7 事故链）。
# 维护纪律：**不要再建**。若将来真要加，必须先找到一条**真实**的 `col = 字面量` 查询
# （静态扫描守卫在 tests/regression/test_schema_secondary_index_removal.py），
# 再用 `EXPLAIN ANALYZE` 证明它走 Index Scan、A/B 证明 ≥2 倍 —— 三条缺一条就继续不要索引。
DROPPED_SECONDARY_INDEXES: tuple[str, ...] = (
    "idx_ah_market_snapshot_asof",
    "idx_balance_sheet_ext_date",
    "idx_business_breakdown_stock_report",
    "idx_buyback_events_stock",
    "idx_cash_flow_activity_date",
    "idx_cash_flow_indirect_date",
    "idx_company_employee_history_stock",
    "idx_etf_daily_code",
    "idx_field_coverage_history_field",
    "idx_financial_report_dates_announce",
    "idx_financial_report_dates_stock",
    "idx_financial_sector_items_stock",
    "idx_funding_events_stock",
    "idx_hk_dividends_stock",
    "idx_hk_price_daily_date",
    "idx_index_valuation_code",
    "idx_indicator_ext_date",
    "idx_indicator_null_reason_field",
    "idx_industry_history_stock",
    "idx_institution_holdings_report_date",
    "idx_report_metadata_stock",
    "idx_research_statistics_lookup",
    "idx_roce_history_date",
    "idx_share_capital_history_stock",
    "idx_source_audit_archive_hash",
    "idx_source_audit_archive_stock_date_field",
    "idx_source_audit_fetch_batch",
    "idx_source_audit_hash",
    "idx_source_audit_stock_date_field",
    "idx_treasury_yield_curve_date",
)

# ─── 依据索引（本文件所有「为什么」的唯一落点；行内只写「依据 S<n>」，不再重复报告号）───
# schema 有 3000 行 DDL + 60 条迁移历史，同一个报告的小节号曾被逐行重复十几次，
# 新人改一列要跳出去翻 N 次报告。下面每条保留报告号 + 原文小节号，查证按 S 编号回溯。
#
# S1   reports/68 P3 / §3 / §5 / §6 —— 低频外部域三件套：国债收益率曲线与股息率利差（P3）、
#         历史总股本链主链（§3，CNINFO p_stock2215）、历史研究统计域（§5/§6，独立只读域）。
# S2   reports/67 —— 个股业务概览：独立低频域（公司资料 + 主营构成 + 溯源），不进主链 readiness。
# S3   reports/79 方案 C —— 迁移「快速启动」：两库 schema_migrations 都已到位就跳过待应用迁移。
# S4   reports/82 —— 分红融资比前置列（2026-08-25 数据补全批）。
# S5   reports/119 §5 P2-1 / §5 C2 / §5 P2-2 —— indicator_null_reason 空值原因表（P2-1）、
#         字段覆盖率历史与看门狗基线（C2）、行业变更历史（P2-2）。
# S6   reports/120 —— 空值原因表 + 字段覆盖率历史落地（schema v39）。
# S7   reports/121 —— 2026-11-14 第二批修复新增域（公告台账索引等，v40）。
# S8   reports/122 §2.1 J3 / §2.7 J12 —— 报告元数据（CSMAR IfCorrect/DeclareDate/Typrep）、
#         港股日行情与 A+H「H 股市值」快照（行业口径总市值 = A 价 × 总股本，H 股按 A 价计）。
# S9   reports/127 —— A+H「H 股市值」快照接入 API 出口。
# S10  reports/123 —— csmar_risk_factors 迁至 Parquet 冷库（2026-11-15）。
# S11  reports/130 —— ROCE 域（v42 roce_history 年度序列；口径 C：CE = 总资产 − 流动负债，
#         取年报中位数，不剔现金、不设比例护栏）。
# S12  reports/131 §9.2 P0-4 / P0-6 / P0-7 / P0-8 / K5 —— 同比双口径（*_yoy = TTM，*_yoy_fy = 年报，
#         两列不可互相回填）、保险股「保险合同负债」专用落点、资产减值损失符号 FY2018 翻转、
#         预收款项 FY2020 语义已变（CAS14 重分类到合同负债）、派生列未登记保全被快照重发静默清成 NULL。
# S13  reports/132 —— ROCE 筛选标志（v45；v46 起门槛由 8 年降为 5 年）。
# S14  reports/133 —— ROCE 增加 20 年窗口（v46）。
# S15  reports/139 §2.2 / §2.2 #13 / §7 前置 3 / §3.1 #27 / §11.3 / §11.5 —— 资产负债表 7 项补采科目、
#         「8 类外部序列」中 GDP/CPI/beta 之外的口径、PEG 每日快照（接口只给当期横截面，故必须打点）、
#         ROCE 持久性（n10 必须恰好 10 年）、机构持仓（唯一还能免费拿到的外部序列）、
#         缺科目时留 NULL（indicator_null_reason=SOURCE_EMPTY）不要用推导值冒充。
#
# 原则：这里只登记 (报告, 小节, 一句话结论)。结论本身已写进下面的列注释/迁移注释，
# 索引只负责「想深挖该翻哪一节」，因此行内不再重复报告号。
# ─────────────────────────────────────────────────────────────────────
# ─── DuckDB Schema (分析库) ───────────────────────────────────────────

DUCKDB_SCHEMA_V1 = """
-- 股票元数据
CREATE TABLE IF NOT EXISTS stock_meta (
    stock_code     VARCHAR PRIMARY KEY,
    name           VARCHAR NOT NULL,
    pinyin         VARCHAR,
    exchange       VARCHAR NOT NULL,   -- SSE / SZSE / BSE
    listing_date   DATE,
    is_listed      BOOLEAN DEFAULT TRUE,
    is_st          BOOLEAN,
    is_suspended   BOOLEAN,
    sw_level1      VARCHAR,            -- 申万一级（缺失为 NULL；已废弃，仅保留追溯）
    sw_level2      VARCHAR,            -- 申万二级（已废弃，仅保留追溯）
    sw_level1_code VARCHAR,
    sw_level2_code VARCHAR,
    csrc_l1        VARCHAR,            -- CSRC（证监会）一级门类（当前行业口径）
    csrc_l2        VARCHAR,            -- CSRC（证监会）二级大类
    total_shares   BIGINT,             -- 总股本（股）
    circ_shares    BIGINT,             -- 流通股本（股）
    updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 原始日线
CREATE TABLE IF NOT EXISTS price_daily_raw (
    stock_code    VARCHAR NOT NULL,
    trade_date    DATE NOT NULL,
    open          DOUBLE,
    high          DOUBLE,
    low           DOUBLE,
    close         DOUBLE,
    volume        DOUBLE,
    turnover      DOUBLE,            -- 成交额
    turnover_rate DOUBLE,            -- 换手率(%)
    PRIMARY KEY (stock_code, trade_date)
);

-- 前复权日线
CREATE TABLE IF NOT EXISTS price_daily_qfq (
    stock_code       VARCHAR NOT NULL,
    trade_date       DATE NOT NULL,
    open             DOUBLE,
    high             DOUBLE,
    low              DOUBLE,
    close            DOUBLE,
    volume           DOUBLE,
    turnover         DOUBLE,
    turnover_rate    DOUBLE,            -- P2修复: 与raw表一致
    PRIMARY KEY (stock_code, trade_date)
);

-- 资产负债表
CREATE TABLE IF NOT EXISTS balance_sheet (
    stock_code   VARCHAR NOT NULL,
    report_date  DATE NOT NULL,
    report_type  VARCHAR,              -- annual / quarterly / semi_annual
    -- 流动资产
    monetary_funds             DOUBLE,   -- 货币资金
    trading_financial_assets   DOUBLE,   -- 交易性金融资产
    notes_receivable           DOUBLE,   -- 应收票据
    accounts_receivable        DOUBLE,   -- 应收账款
    prepayments                DOUBLE,   -- 预付款项
    other_receivables          DOUBLE,   -- 其他应收款
    inventory                  DOUBLE,   -- 存货
    contract_assets            DOUBLE,   -- 合同资产
    total_current_assets       DOUBLE,   -- 流动资产合计
    -- 非流动资产
    long_term_equity_investment DOUBLE,  -- 长期股权投资
    fixed_assets               DOUBLE,   -- 固定资产
    construction_in_progress   DOUBLE,   -- 在建工程
    right_of_use_assets        DOUBLE,   -- 使用权资产
    intangible_assets          DOUBLE,   -- 无形资产
    goodwill                   DOUBLE,   -- 商誉
    deferred_tax_assets        DOUBLE,   -- 递延所得税资产
    total_non_current_assets   DOUBLE,   -- 非流动资产合计
    total_assets               DOUBLE,   -- 资产总计
    -- 流动负债
    short_term_loans           DOUBLE,   -- 短期借款
    notes_payable              DOUBLE,   -- 应付票据
    accounts_payable           DOUBLE,   -- 应付账款
    prepayments_received       DOUBLE,   -- 预收款项。**FY2020 起语义已变（依据 S12 §9.2 P0-8）**：
    --   新收入准则 CAS14（境内上市 2020-01-01 起施行）把「与客户合同相关的预收款」
    --   重分类为 contract_liabilities，本列一夜掉 96.6%（37,379.8 亿 → 1,284.3 亿，
    --   非空率 94.9% → 28.2%），残留只有租金等非合同类。
    --   跨 2020 不得单列使用，须用合并口径 advance_from_customers
    --   = COALESCE(prepayments_received,0) + COALESCE(contract_liabilities,0)
    --   （派生字段的唯一 SQL 真源：app/core/dsl/derived_fields.py；DSL 字段
    --   balance.advance_from_customers；两列都缺失时返回 NULL 而不是 0）。
    contract_liabilities       DOUBLE,   -- 合同负债。CAS14 2020-01-01 起施行，2019 及以前基本不存在
    --   （仅个别提前执行准则的公司有值）→ 与 prepayments_received 同属「预收+合同负债」
    --   合并口径的一半，跨 2019/2020 单列不可比。见上一条注释的合并口径。
    employee_benefits_payable  DOUBLE,   -- 应付职工薪酬
    taxes_payable              DOUBLE,   -- 应交税费
    total_current_liabilities  DOUBLE,   -- 流动负债合计
    -- 非流动负债
    long_term_loans            DOUBLE,   -- 长期借款
    bonds_payable              DOUBLE,   -- 应付债券
    lease_liabilities          DOUBLE,   -- 租赁负债
    total_non_current_liabilities DOUBLE, -- 非流动负债合计
    total_liabilities          DOUBLE,   -- 负债合计
    -- 所有者权益
    paid_in_capital            DOUBLE,   -- 实收资本(股本)
    capital_reserve            DOUBLE,   -- 资本公积
    surplus_reserve            DOUBLE,   -- 盈余公积
    undistributed_profit       DOUBLE,   -- 未分配利润
    minority_interest          DOUBLE,   -- 少数股东权益
    total_equity               DOUBLE,   -- 所有者权益合计
    total_equity_parent        DOUBLE,   -- 归属于母公司所有者权益
    -- 补采科目（schema v48，依据 S15 §2.2 的 7 项；来源见 scripts/fetch_balance_sheet_subjects.py）
    -- 单位统一为「元」，与同表其他金额列一致。取不到时保留 NULL，原因写 indicator_null_reason。
    fixed_assets_gross         DOUBLE,   -- 固定资产原值（新浪「固定资产原值」；东财无此列）
    -- 累计折旧。**不要再从「原值 − 净值」推导**：那个差里混着「固定资产减值准备」
    -- （库内没有该科目），实测 2,515/4,403 行无法闭合，且银行/保险模板根本没有这一列。
    -- 正式勾稽式：原值 − 累计折旧 − 减值准备 = 净值；缺科目时该列留 NULL
    -- （indicator_null_reason=SOURCE_EMPTY），不要用推导值冒充（依据 S15 §11.5）。
    accumulated_depreciation   DOUBLE,
    other_current_assets       DOUBLE,   -- 其他流动资产（东财 OTHER_CURRENT_ASSET；**勿与 CURRENT_ASSET_OTHER 混用**）
    receivables_financing      DOUBLE,   -- 应收款项融资（东财 FINANCE_RECE，FY2019 新金融工具准则后才有）
    long_term_payables         DOUBLE,   -- 长期应付款（东财 LONG_PAYABLE）
    investment_property        DOUBLE,   -- 投资性房地产（东财 INVEST_REALESTATE）
    development_expenditure    DOUBLE,   -- 开发支出/资本化研发（东财 DEVELOP_EXPENSE）
    -- 金融行业监管指标（不适用或来源不可得时保留 NULL，并在 missing_list 记录原因）
    core_tier1_capital_adequacy_ratio DOUBLE, -- 核心一级资本充足率(%)
    tier1_capital_adequacy_ratio      DOUBLE, -- 一级资本充足率(%)
    capital_adequacy_ratio            DOUBLE, -- 资本充足率(%)
    non_performing_loan_ratio         DOUBLE, -- 不良贷款率(%)
    provision_coverage_ratio          DOUBLE, -- 拨备覆盖率(%)
    risk_coverage_ratio               DOUBLE, -- 证券公司风险覆盖率(%)
    -- 完整原始数据（JSON列存储Eastmoney/TDX返回的全部500+字段）
    raw_data                   JSON,
    PRIMARY KEY (stock_code, report_date)
);

-- 利润表
CREATE TABLE IF NOT EXISTS income_statement (
    stock_code       VARCHAR NOT NULL,
    report_date      DATE NOT NULL,
    report_type      VARCHAR,
    total_operating_revenue DOUBLE,        -- 营业总收入
    revenue                   DOUBLE,        -- 营业收入
    total_operating_cost     DOUBLE,        -- 营业总成本
    cost_of_revenue          DOUBLE,        -- 营业成本
    -- 税金及附加
    taxes_and_surcharges     DOUBLE,
    selling_expenses         DOUBLE,        -- 销售费用
    administrative_expenses  DOUBLE,        -- 管理费用
    rd_expenses              DOUBLE,        -- 研发费用
    financial_expenses       DOUBLE,        -- 财务费用
    -- 其中: 利息费用/利息收入
    interest_expense         DOUBLE,        -- 利息费用
    interest_income          DOUBLE,        -- 利息收入
    asset_impairment_loss    DOUBLE,        -- 资产减值损失。**符号在 FY2018 翻转（依据 S12 §9.2 P0-7）**：
    --   财会〔2018〕15 号起「资产减值损失/信用减值损失」按**损失以负号列示**；
    --   2017 及以前按**损失为正**。库内两段直接透传、未做符号归一，2018 年为混合年
    --   （同年不同公司混用两种约定），逐年汇总会正负相消成「假低值」。
    --   ⇒ 本列保持原始值不动（断点两侧各自正确）；跨 2018 的减值率/EBIT 修正/扣非还原
    --     必须改用派生字段 income.impairment_loss_positive（损失恒为正）：
    --     CASE WHEN report_date >= DATE '2018-12-31' THEN ABS(x) ELSE x END
    --     唯一 SQL 真源 app/core/dsl/derived_fields.py；DSL/筛选引用本原始列会收到
    --     field_semantics_break 警告（不整列标废弃，否则断点另一侧的历史查询全废）。
    credit_impairment_loss   DOUBLE,        -- 信用减值损失。符号分段规则同 asset_impairment_loss
    --   （2018-12-31 起以负号列示）；另注意该科目自 2019 年新金融工具准则起才成建制出现
    --   （2018 及以前覆盖率仅 5.5%）。派生字段：
    --   income.credit_impairment_loss_positive。
    exchange_gain            DOUBLE,        -- 公允价值变动收益
    investment_income        DOUBLE,        -- 投资收益
    -- 其中: 对联营/合营企业投资收益
    operating_profit         DOUBLE,        -- 营业利润
    non_operating_income     DOUBLE,        -- 营业外收入
    non_operating_expenses   DOUBLE,        -- 营业外支出
    total_profit             DOUBLE,        -- 利润总额
    income_tax               DOUBLE,        -- 所得税费用
    net_profit               DOUBLE,        -- 净利润
    parent_net_profit        DOUBLE,        -- 归属于母公司所有者的净利润
    minority_shareholder_profit DOUBLE,     -- 少数股东损益
    deducted_net_profit      DOUBLE,        -- 扣除非经常性损益后的净利润
    basic_eps                DOUBLE,        -- 基本每股收益
    diluted_eps              DOUBLE,        -- 稀释每股收益
    -- 完整原始数据
    raw_data                  JSON,
    PRIMARY KEY (stock_code, report_date)
);

-- 现金流量表
CREATE TABLE IF NOT EXISTS cash_flow (
    stock_code            VARCHAR NOT NULL,
    report_date           DATE NOT NULL,
    report_type           VARCHAR,
    -- 经营活动
    cash_received_sales   DOUBLE,            -- 销售商品提供劳务收到的现金
    taxes_refunded        DOUBLE,            -- 收到的税费返还
    other_operating_cf_in DOUBLE,            -- 收到其他与经营活动有关的现金
    total_operating_cf_in DOUBLE,            -- 经营活动现金流入小计
    cash_paid_goods       DOUBLE,            -- 购买商品接受劳务支付的现金
    cash_paid_employees   DOUBLE,            -- 支付给职工以及为职工支付的现金
    cash_paid_taxes       DOUBLE,            -- 支付的各项税费
    other_operating_cf_out DOUBLE,           -- 支付其他与经营活动有关的现金
    total_operating_cf_out DOUBLE,           -- 经营活动现金流出小计
    cf_from_operating     DOUBLE,            -- 经营活动产生的现金流量净额
    -- 投资活动
    cf_from_investing     DOUBLE,            -- 投资活动产生的现金流量净额
    -- 筹资活动
    cf_from_financing     DOUBLE,            -- 筹资活动产生的现金流量净额
    -- 汇率变动影响
    exchange_rate_effect  DOUBLE,            -- 汇率变动对现金的影响
    cf_net                DOUBLE,            -- 现金及现金等价物净增加额
    -- 期初/期末现金余额
    cash_beginning        DOUBLE,            -- 期初现金及现金等价物余额
    cash_ending           DOUBLE,            -- 期末现金及现金等价物余额
    -- 完整原始数据
    raw_data              JSON,
    PRIMARY KEY (stock_code, report_date)
);

-- 分红记录
CREATE TABLE IF NOT EXISTS dividends (
    stock_code        VARCHAR NOT NULL,
    ex_date           DATE,
    announcement_date DATE,
    dividend_per_share DOUBLE,          -- 每股股息(税前)
    stock_dividend     DOUBLE,          -- 每股送股
    transfer_share     DOUBLE,          -- 每股转增
    rights_issue       DOUBLE,          -- 每股配股
    rights_issue_price DOUBLE,          -- 配股价
    PRIMARY KEY (stock_code, ex_date)
);

-- 除权除息记录
CREATE TABLE IF NOT EXISTS xdxr (
    stock_code   VARCHAR NOT NULL,
    event_date   DATE NOT NULL,
    category     INTEGER,               -- 1=除权除息, 2-10=股本变动, etc.
    fenhong      DOUBLE,
    songzhuangu  DOUBLE,
    peigu        DOUBLE,
    peigujia     DOUBLE,
    PRIMARY KEY (stock_code, event_date, category)
);

-- 指标快照（预计算，筛选核心表）
CREATE TABLE IF NOT EXISTS indicator_snapshot (
    stock_code   VARCHAR NOT NULL,
    report_date  DATE NOT NULL,
    -- 估值
    pe_ttm       DOUBLE,
    pb_mrq       DOUBLE,
    ps_ttm       DOUBLE,
    pcf_ttm      DOUBLE,
    dividend_yield DOUBLE,
    total_market_cap DOUBLE,
    circ_market_cap  DOUBLE,
    -- 盈利
    roe          DOUBLE,
    roa          DOUBLE,
    gross_margin DOUBLE,
    net_margin   DOUBLE,
    roic         DOUBLE,
    cf_to_net_profit DOUBLE,
    -- 成长：同比双口径（2026-11-16，依据 S12 §9.2 P0-4，schema v43）
    --   *_yoy    = TTM 口径：最新报告期 TTM ÷ 上年最后一个报告期 TTM − 1，
    --              与详情页 /api/stock/{code}/metric-history?metric=*_yoy 同源；
    --   *_yoy_fy = 年报口径：最近两个完整年报的同比（旧算法保留列）。
    -- 快照 report_date 是季报期（如 2026-09-30）时，两列本来就应当不同：
    -- TTM 是"截至该季度的滚动 12 个月"，FY 是"上一个完整财年"。
    -- 两列单位均为小数比例（0.25 = +25%），绝不可混用或互相回填。
    revenue_yoy       DOUBLE,           -- TTM 同比
    revenue_yoy_fy    DOUBLE,           -- 年报同比
    net_profit_yoy    DOUBLE,           -- TTM 同比（归母净利润）
    net_profit_yoy_fy DOUBLE,           -- 年报同比（归母净利润）
    deducted_profit_yoy      DOUBLE,    -- TTM 同比（扣非归母净利润）
    deducted_profit_yoy_fy   DOUBLE,    -- 年报同比（扣非归母净利润）
    revenue_cagr3     DOUBLE,
    revenue_cagr5     DOUBLE,
    net_profit_cagr3  DOUBLE,
    net_profit_cagr5  DOUBLE,
    deducted_profit_cagr3 DOUBLE,
    deducted_profit_cagr5 DOUBLE,
    -- 安全
    debt_ratio       DOUBLE,
    current_ratio    DOUBLE,
    quick_ratio      DOUBLE,
    interest_bearing_debt DOUBLE,
    interest_coverage DOUBLE,
    goodwill_ratio   DOUBLE,
    -- 股东回报
    payout_ratio     DOUBLE,
    dps              DOUBLE,            -- 每股股息
    consecutive_div_years INTEGER,
    -- 分红融资比数据前置（2026-08-25，依据 S4 后续指标）
    cumulative_dividend_amount DOUBLE,   -- A股累计现金分红金额（元，按A股流通股本折算，H股不计入）
    cumulative_financing_amount DOUBLE,  -- A股累计股权融资金额（元，IPO+增发+配股，优先募资额/净额）
    dividend_financing_ratio_pct DOUBLE, -- 分红融资比（%，A股口径）：广义分红/股权融资 × 100
    -- 已动用资本回报率 ROCE（2026-11-16，schema v42，依据 S11）
    -- 小数比例：0.2034 = 20.34%。口径 C：CE = 总资产 − 流动负债，
    -- 取**年报**序列的中位数（书中「历史 ROCE」用法），不剔现金、不设比例护栏。
    -- 明细见 app/core/indicators/roce.py 模块 docstring。
    roce_latest      DOUBLE,            -- 最近一年年报 ROCE
    roce_5y_median   DOUBLE,            -- 最近 5 个有效年报 ROCE 中位数（主口径）
    roce_5y_years    INTEGER,           -- 上者实际用到的年数（1 = 只有一年，别当中位数看）
    roce_10y_median  DOUBLE,            -- 最近 10 个有效年报 ROCE 中位数
    roce_10y_years   INTEGER,
    roce_20y_median  DOUBLE,            -- 最近 20 个有效年报 ROCE 中位数（必须拿满 20 年）
    roce_20y_years   INTEGER,
    -- 持久性两列（schema v47，依据 S15 §7 前置 3 / #27 ROCE 持久性）。
    -- 窗口纪律与 10y_median 相同：**最近 10 个有效年报必须恰好 10 个**（n10 >= 10），
    -- 不足 10 年一律 NULL（不允许 7 年冒充 10 年）。
    roce_10y_min     DOUBLE,            -- 最近 10 个有效年报 ROCE 的**最小值**（地板；n10<10 → NULL）
    roce_10y_cv      DOUBLE,            -- 变异系数 = STDDEV_SAMP(roce) / MEDIAN(roce)，小数比例。
                                        -- **仅在 n10 >= 10 且 MEDIAN(roce) >= 0.02 时输出**，否则 NULL：
                                        -- 0 < 中位 < 0.02 时中位数接近零，比值会炸成无意义的"伪变异系数"
                                        -- （实测 158 只 cv>10 全部由 0<中位<0.01 造成，依据 S15 #27）。
    -- 筛选口径标志（依据 S13；v46 起门槛由 8 年降为 5 年）：
    -- 非金融 且 市值 >= 100 亿 且 有效 ROCE 年数 >= 5
    roce_eligible    BOOLEAN,
    -- 行情
    ma5             DOUBLE,
    ma10            DOUBLE,
    ma20            DOUBLE,
    ma60            DOUBLE,
    ma120           DOUBLE,
    ma250            DOUBLE,
    latest_close     DOUBLE,
    latest_price_date DATE,
    turnover_rate    DOUBLE,            -- 换手率(最近20日平均%)
    avg_volume       DOUBLE,
    period_return    DOUBLE,
    annualized_volatility DOUBLE,
    max_drawdown     DOUBLE,
    -- 国债基准与股息率利差（依据 S1 P3：TTM已实施股息率与相对各期限利差）
    ttm_dividend_yield DOUBLE,          -- TTM已实施现金股息率(%)
    div_yield_spread_0p25y DOUBLE,      -- 相对0.25年期国债利差(%)
    div_yield_spread_0p5y DOUBLE,       -- 相对0.5年期国债利差(%)
    div_yield_spread_1y DOUBLE,         -- 相对1年期国债利差(%)
    div_yield_spread_2y DOUBLE,         -- 相对2年期国债利差(%)
    div_yield_spread_3y DOUBLE,         -- 相对3年期国债利差(%)
    div_yield_spread_5y DOUBLE,         -- 相对5年期国债利差(%)
    div_yield_spread_7y DOUBLE,         -- 相对7年期国债利差(%)
    div_yield_spread_10y DOUBLE,        -- 相对10年期国债利差(%)
    div_yield_spread_30y DOUBLE,        -- 相对30年期国债利差(%)
    calculated_at    TIMESTAMP,
    data_version     VARCHAR,
    PRIMARY KEY (stock_code, report_date)
);

-- 批次级溯源（每次抓取一条记录）
CREATE SEQUENCE IF NOT EXISTS fetch_batch_id_seq;
CREATE TABLE IF NOT EXISTS fetch_batch (
    id              BIGINT PRIMARY KEY DEFAULT nextval('fetch_batch_id_seq'),
    batch_id        VARCHAR NOT NULL,
    data_type       VARCHAR NOT NULL,
    source          VARCHAR NOT NULL,
    adapter_version VARCHAR NOT NULL,
    fetch_time      TIMESTAMP NOT NULL,
    raw_response_hash VARCHAR NOT NULL,
    row_count       INTEGER NOT NULL,
    report_date_range VARCHAR,
    confidence      VARCHAR NOT NULL,
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 关键字段级逐值溯源（仅 PRD §14 要求的字段）
CREATE SEQUENCE IF NOT EXISTS source_audit_id_seq;
CREATE TABLE IF NOT EXISTS source_audit (
    id                BIGINT PRIMARY KEY DEFAULT nextval('source_audit_id_seq'),
    stock_code        VARCHAR NOT NULL,
    field_name        VARCHAR NOT NULL,
    report_date       DATE,
    value             DOUBLE,
    source            VARCHAR NOT NULL,
    fetch_batch_id    VARCHAR NOT NULL,
    fetch_time        TIMESTAMP NOT NULL,
    raw_response_hash VARCHAR NOT NULL,
    confidence        VARCHAR NOT NULL,
    reason_code       VARCHAR,
    api_version       VARCHAR,
    is_override       BOOLEAN DEFAULT FALSE,
    override_id       BIGINT,
    created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Legacy records removed from active research remain available as evidence.
CREATE TABLE IF NOT EXISTS source_audit_quarantine (
    id                BIGINT PRIMARY KEY,
    stock_code        VARCHAR NOT NULL,
    field_name        VARCHAR NOT NULL,
    report_date       DATE,
    value             DOUBLE,
    source            VARCHAR NOT NULL,
    fetch_batch_id    VARCHAR NOT NULL,
    fetch_time        TIMESTAMP NOT NULL,
    raw_response_hash VARCHAR NOT NULL,
    confidence        VARCHAR NOT NULL,
    reason_code       VARCHAR,
    api_version       VARCHAR,
    is_override       BOOLEAN DEFAULT FALSE,
    override_id       BIGINT,
    created_at        TIMESTAMP,
    effective_date    DATE,
    data_version      VARCHAR,
    formula           VARCHAR,
    quarantine_reason VARCHAR NOT NULL,
    quarantined_at    TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS dividends_quarantine (
    stock_code        VARCHAR NOT NULL,
    ex_date           DATE,
    announcement_date DATE,
    dividend_per_share DOUBLE,
    stock_dividend     DOUBLE,
    transfer_share     DOUBLE,
    rights_issue       DOUBLE,
    rights_issue_price DOUBLE,
    quarantine_reason  VARCHAR NOT NULL,
    quarantined_at     TIMESTAMP NOT NULL,
    PRIMARY KEY (stock_code, ex_date)
);

-- Immutable source material retained by content hash for traceability and repair.
CREATE TABLE IF NOT EXISTS raw_response_archive (
    raw_response_hash VARCHAR PRIMARY KEY,
    source            VARCHAR NOT NULL,
    fetch_time        TIMESTAMP NOT NULL,
    payload           BLOB,
    api_version       VARCHAR,
    integrity_verified BOOLEAN DEFAULT FALSE,
    created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 个股业务概览（依据 S2 独立低频域）──────────────────────────────────
-- 独立于 stock_meta / indicator_snapshot / readiness；失败保留旧值，
-- 不进筛选池，不阻断日常价格、财务与 A 股 readiness。
CREATE TABLE IF NOT EXISTS company_profile (
    stock_code     VARCHAR PRIMARY KEY,
    code           VARCHAR,
    name           VARCHAR,
    org_name       VARCHAR,
    profile        TEXT,               -- 公司简介（事实概览，confidence=approximate）
    scope          TEXT,               -- 经营范围
    employee_num   BIGINT,
    csrc_industry  VARCHAR,
    trade_market   VARCHAR,
    source         VARCHAR NOT NULL,   -- 来源（eastmoney_f10）
    fetch_time     TIMESTAMP NOT NULL, -- 抓取时间
    raw_hash       VARCHAR NOT NULL,   -- 原始响应 SHA-256
    confidence     VARCHAR NOT NULL,   -- approximate / missing
    batch_id       VARCHAR NOT NULL,   -- 批次
    updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS business_breakdown (
    stock_code   VARCHAR NOT NULL,
    report_date  DATE NOT NULL,        -- 主营构成报告期
    type         INTEGER NOT NULL,     -- 1=产品 2=行业 3=地区
    item_name    VARCHAR NOT NULL,
    amount       DOUBLE,               -- 主营收入金额
    ratio        DOUBLE,               -- 占比(%)
    rank         INTEGER,
    source       VARCHAR NOT NULL,
    fetch_time   TIMESTAMP NOT NULL,
    raw_hash     VARCHAR NOT NULL,
    confidence   VARCHAR NOT NULL,
    batch_id     VARCHAR NOT NULL,
    PRIMARY KEY (stock_code, report_date, type, item_name)
);

-- 财政部-中国国债收益率曲线（依据 S1 P3 独立低频基准域）
-- 每个点保存曲线日期、期限、收益率、来源、抓取时间、原始响应哈希和置信度；
-- 独立于 A 股 stock_meta / 价格 / 财报 / 筛选池 / readiness，失败不得阻塞股票研究。
-- 宏观序列（schema v48，依据 S15 §2.2 的「8 类外部序列」中的 GDP / CPI / beta 之外的口径）
-- 一个指标一行，按 (indicator, period_date, source) 唯一；单位记在 unit 列（亿元 / % 等）。
CREATE TABLE IF NOT EXISTS macro_series (
    indicator    VARCHAR NOT NULL,      -- gdp_quarterly / gdp_yoy / cpi_yoy / cpi_mom ...
    period_date  DATE    NOT NULL,      -- 该期的期末日（季度 GDP 用季末日）
    value        DOUBLE,                -- 实测值（单位见 unit，不做隐式换算）
    unit         VARCHAR,               -- 'CNY_100M' / 'percent' / 'index'
    source       VARCHAR NOT NULL,      -- akshare:macro_china_gdp / akshare:macro_china_cpi ...
    fetch_time   TIMESTAMP NOT NULL,
    raw_hash     VARCHAR NOT NULL,
    confidence   VARCHAR NOT NULL,      -- strict / approximate
    batch_id     VARCHAR NOT NULL,
    PRIMARY KEY (indicator, period_date, source)
);

-- 中债收益率曲线（schema v48；信用利差 = 曲线 − 同期限国债，全部免费源）
-- 实测 bond_china_yield 只返回 3 条：国债 / 商金债AAA / 中短票AAA（**无 AA**，所以只能做 AAA 级利差）
CREATE TABLE IF NOT EXISTS bond_yield_curve (
    curve_name   VARCHAR NOT NULL,      -- '国债' / '商金债AAA' / '中短票AAA'
    curve_date   DATE    NOT NULL,
    tenor        VARCHAR NOT NULL,      -- '1Y' / '5Y' / '10Y' ...
    yield_pct    DOUBLE,                -- 收益率（百分数，3.12 = 3.12%）
    source       VARCHAR NOT NULL,
    fetch_time   TIMESTAMP NOT NULL,
    raw_hash     VARCHAR NOT NULL,
    confidence   VARCHAR NOT NULL,
    batch_id     VARCHAR NOT NULL,
    PRIMARY KEY (curve_name, curve_date, tenor)
);

-- 个股 beta（schema v48；不依赖外部源，用 price_daily_qfq 与基准指数日收益回归自建）
CREATE TABLE IF NOT EXISTS stock_beta (
    stock_code     VARCHAR NOT NULL,
    report_date    DATE    NOT NULL,    -- 计算该值时可见的最近报告期（与指标对齐用）
    benchmark      VARCHAR NOT NULL,    -- '000300' 等
    window_days    INTEGER NOT NULL,    -- 250 / 500
    beta           DOUBLE,
    alpha          DOUBLE,
    r2             DOUBLE,
    n_obs          INTEGER,
    source         VARCHAR NOT NULL,    -- self:price_daily_qfq
    fetch_time     TIMESTAMP NOT NULL,
    raw_hash       VARCHAR NOT NULL,
    confidence     VARCHAR NOT NULL,
    batch_id       VARCHAR NOT NULL,
    PRIMARY KEY (stock_code, report_date, benchmark, window_days)
);

-- 分析师一致预期**快照**（schema v48；接口只给当期快照、**无法回补历史**，
-- 所以从今天起按天/按周打点，越早开始越好：依据 S15 §2.2 #13 PEG 的原意需要它）
CREATE TABLE IF NOT EXISTS analyst_forecast_snapshot (
    snapshot_date  DATE    NOT NULL,    -- 抓取日（不是报告期）
    stock_code     VARCHAR NOT NULL,
    fiscal_year    VARCHAR NOT NULL,    -- '2025E' / '2026E' ...
    eps_forecast   DOUBLE,              -- 机构一致预期 EPS（元）
    analyst_count  INTEGER,
    source         VARCHAR NOT NULL,    -- akshare:stock_profit_forecast_em
    fetch_time     TIMESTAMP NOT NULL,
    raw_hash       VARCHAR NOT NULL,
    confidence     VARCHAR NOT NULL,
    batch_id       VARCHAR NOT NULL,
    PRIMARY KEY (snapshot_date, stock_code, fiscal_year)
);

-- 机构持仓（schema v49；依据 S15 §11.3「机构持仓」= 8 类外部序列里唯一还能免费拿到的）
-- 一个 (股票 × 报告期 × 持有人类型) 一行，是「按报告期的机构持股比例」的规范形。
-- 源：东方财富数据中心「主力数据-机构持仓」列表 `dataapi/zlsj/list`（akshare
-- `stock_report_fund_hold` 的底层接口）—— 6 类持有人（基金/QFII/社保/券商/保险/信托）
-- × 1 报告期 = 全市场一次拿全。**不走 akshare 包装**：1.18.81 把 22 个原始字段
-- 按 23 个列名硬套，整表错位一格（「股票代码」列里是持股市值），详见
-- `.planning/2026-11-18-indicator-feasibility-audit/out/inst_holdings_probe.md`。
--
-- 单位纪律（D40/D46 同款，写死在这里，取数/换算只有一处实现）：
--   * `shares`         单位 = **股**（源端 TOTAL_SHARES 已是股，禁止再 ×10000）；
--   * `ratio_of_float` 单位 = **百分数**（3.12 表示占流通股 3.12%，**不是** 0.0312）。
--     源端 FREESHARES_RATIO 同为百分数，两端口径一致，落库不做任何缩放。
--   * `holder_count`   = 持有该股的该类型机构家数（整数，源端 HOULD_NUM）。
CREATE TABLE IF NOT EXISTS institution_holdings (
    stock_code     VARCHAR NOT NULL,    -- 6 位股票代码
    report_date    DATE    NOT NULL,    -- 报告期末（2025-06-30 等四个季末之一）
    holder_type    VARCHAR NOT NULL,    -- 基金/QFII/社保/券商/保险/信托
    shares         DOUBLE,              -- 持股数（**股**，不是万股、不是元）
    ratio_of_float DOUBLE,              -- 占流通股比例（**百分数**：3.12 = 3.12%）
    holder_count   INTEGER,             -- 该类型机构家数
    source         VARCHAR NOT NULL,    -- eastmoney:zlsj_holder_list
    fetch_time     TIMESTAMP NOT NULL,  -- naive UTC 抓取时刻（D19）
    raw_hash       VARCHAR NOT NULL,    -- 原始响应 SHA-256
    confidence     VARCHAR NOT NULL,    -- exact（比例齐全）/ approximate（只有股数，比例源端缺失）
    batch_id       VARCHAR NOT NULL,
    PRIMARY KEY (stock_code, report_date, holder_type)
);

CREATE TABLE IF NOT EXISTS treasury_yield_curve (
    curve_date   DATE NOT NULL,        -- 曲线日期（交易日）
    tenor_years  DOUBLE NOT NULL,      -- 期限（年），如 10.0 / 0.25
    yield_pct    DOUBLE NOT NULL,      -- 收益率（%）
    source       VARCHAR NOT NULL,     -- 来源（czb_mof）
    fetch_time   TIMESTAMP NOT NULL,   -- 抓取时间
    raw_hash     VARCHAR NOT NULL,     -- 原始响应 SHA-256
    confidence   VARCHAR NOT NULL,     -- strict / approximate / missing
    batch_id     VARCHAR NOT NULL,     -- 批次
    PRIMARY KEY (curve_date, tenor_years)
);

-- 历史总股本链（P4，依据 S1 §3 主链：CNINFO p_stock2215）
-- 半年/年报期末锚点 + 变动事件共同构成历史骨架；verified 由东财 F10 近邻交叉核验。
-- 仅用于历史 PE/PB 研究序列，不替代 stock_meta 的当前股本；缺失日 fail-closed。
CREATE TABLE IF NOT EXISTS share_capital_history (
    stock_code     VARCHAR NOT NULL,
    effective_date DATE NOT NULL,     -- 生效日（变动日期或定期报告锚点日）
    total_shares   DOUBLE NOT NULL,   -- 总股本（股）
    change_reason  VARCHAR,           -- 变动原因（CN 变动原因简称，锚点为 NULL）
    is_anchor      BOOLEAN,           -- 是否定期报告期末锚点
    verified       BOOLEAN,           -- 是否经东财近邻交叉核验无冲突
    source         VARCHAR NOT NULL,  -- cninfo_capital
    raw_hash       VARCHAR NOT NULL,
    batch_id       VARCHAR NOT NULL,
    PRIMARY KEY (stock_code, effective_date)
);

-- 历史研究统计域（P4，依据 S1 §5/§6 独立只读域）
-- 每股票×序列×窗口×方法一行；staging→原子发布，版本+输入指纹；筛选只能 join 已发布域。
CREATE TABLE IF NOT EXISTS research_statistics (
    stock_code       VARCHAR NOT NULL,
    metric           VARCHAR NOT NULL,   -- pe_ttm / pb_mrq / ttm_dividend_yield / spread_10y
    window_years     INTEGER NOT NULL,   -- 1/3/5/10/99(全部)
    method           VARCHAR NOT NULL,   -- percentile / zscore
    value            DOUBLE,             -- 当前值的历史分位(0-100) 或 z-score
    samples          INTEGER,            -- 有效样本数
    coverage_pct     DOUBLE,             -- 有效日 / 有行情日（%）
    min_date         DATE,
    max_date         DATE,
    reason           VARCHAR,            -- 不可用时原因码
    version          INTEGER NOT NULL,
    input_fingerprint VARCHAR NOT NULL,
    published_at     TIMESTAMP NOT NULL,
    PRIMARY KEY (stock_code, metric, window_years, method, version)
);

-- 融资事件域（2026-08-25，数据补全：分红融资比指标的数据前置）
-- 覆盖 IPO 首发 / A 股增发 / 配股三类历史融资事件；
-- 募资额缺失绝不伪造：增发由 ISSUE_NUM×ISSUE_PRICE 推算时 derived=true 如实标注；
-- 独立于 stock_meta / 筛选池 / readiness，失败保留旧值并记录独立 retry/missing。
-- 注意：东财 F10 会把一次增发按发行对象拆成多条同 list_date 记录（如
-- 000008 2015-02-05 两条、600900 2016-04-15 两条，价同量不同），故不设
-- 复合主键，仅以 stock_code 索引 + 单股原子替换（DELETE→INSERT）保证无累积。
CREATE TABLE IF NOT EXISTS funding_events (
    stock_code      VARCHAR NOT NULL,
    event_type      VARCHAR NOT NULL,   -- ipo / a_placement(增发) / rights(配股)
    announce_date   DATE,               -- 发行公告日（IPO 招股公告 / 增发上市公告 / 配股上市公告）
    list_date       DATE,               -- 上市日 / 股份上市日
    issue_price     DOUBLE,             -- 发行价 / 增发价 / 配股价（元）
    issue_shares    DOUBLE,             -- 发行数量（股）
    raise_funds     DOUBLE,             -- 募资总额（元）；null 时由 price×shares 推算并记 derived=true
    raise_funds_net DOUBLE,             -- 募资净额（元，仅 CNINFO IPO 可得）
    derived         BOOLEAN DEFAULT FALSE, -- true=raise_funds 为 price×shares 推算值
    source          VARCHAR NOT NULL,   -- cninfo_funding / eastmoney_f10
    fetch_time      TIMESTAMP NOT NULL,
    raw_hash        VARCHAR NOT NULL,
    confidence      VARCHAR NOT NULL,   -- strict / approximate / missing
    batch_id        VARCHAR NOT NULL
);

-- 回购/注销事件域（2026-08-26，分红融资比“广义分红”数据补充）
-- 东财回购明细全市场单次低频拉取；金额为“已回购金额”（元），
-- 用于把回购注销纳入广义分红，弥补 funding_events 只覆盖融资侧的缺口。
CREATE TABLE IF NOT EXISTS buyback_events (
    stock_code      VARCHAR NOT NULL,
    start_date      DATE,
    announce_date   DATE,
    buyback_shares  DOUBLE,
    buyback_amount  DOUBLE,
    progress        VARCHAR,
    source          VARCHAR NOT NULL,
    fetch_time      TIMESTAMP NOT NULL,
    raw_hash        VARCHAR NOT NULL,
    confidence      VARCHAR NOT NULL,
    batch_id        VARCHAR NOT NULL
);

-- 港股分红域（2026-09-04，总市场分红融资比数据前置之一）
-- 仅覆盖 stock_zh_ah_spot() 能映射到 A 股 stock_meta 的 A+H 公司；
-- 独立于 A 股 dividends / stock_meta / indicator_snapshot / readiness。
-- stock_code 为 5 位港股代码（如 00941），A 股映射由
-- app/core/ah_hk_mapping.py 维护，不在本表内冗余。
CREATE TABLE IF NOT EXISTS hk_dividends (
    stock_code              VARCHAR NOT NULL,
    ex_date                 DATE,
    announcement_date       DATE,
    report_period           VARCHAR,
    plan_explain            VARCHAR,
    dividend_per_share_hkd  DOUBLE,
    dividend_per_share_cny  DOUBLE,
    transfer_end_date       VARCHAR,
    dividend_date           DATE,
    source                  VARCHAR NOT NULL,
    fetch_time              TIMESTAMP NOT NULL,
    raw_response_hash       VARCHAR NOT NULL,
    confidence              VARCHAR NOT NULL,
    batch_id                VARCHAR NOT NULL,
    PRIMARY KEY (stock_code, ex_date, plan_explain)
);

-- 指数估值域（2026-08-25，数据补全：沪深300 ERP 指标的数据前置）
-- 2026-09-05 v21：扩展为多指数四源——乐咕宽基月度 PE/PB（主）、申万一级行业
-- 日度 PE/PB（sws 主）、中证官网交叉、同花顺补充；pe_metric 记录口径，
-- extra 为 JSON 字符串（点位/静态PE/中位数等附加字段）。
CREATE TABLE IF NOT EXISTS index_valuation (
    index_code   VARCHAR NOT NULL,      -- 000300 / SW801010 等
    trade_date   DATE NOT NULL,
    pe_ttm       DOUBLE,                -- 市盈率（口径见 pe_metric）
    pe_metric    VARCHAR,               -- ttm / static / sws_daily / null=未披露
    pb           DOUBLE,                -- 市净率
    div_yield    DOUBLE,                -- 股息率(%)
    source       VARCHAR NOT NULL,      -- legulegu / sws / csindex / ths
    fetch_time   TIMESTAMP NOT NULL,
    raw_hash     VARCHAR NOT NULL,
    confidence   VARCHAR NOT NULL,      -- strict / approximate / missing
    batch_id     VARCHAR NOT NULL,
    extra        VARCHAR,               -- 附加字段 JSON 字符串
    PRIMARY KEY (index_code, trade_date, source)
);

-- ETF 日线行情域（2026-09-05，同花顺官方 Financial-API 主源）
-- 供 ETF 轮动工作台的网格价/持仓盈亏计算；源失败保留旧值，不阻断个股主链。
-- track_pe_ttm_five_year_percentile 为同花顺"跟踪指数 PE-TTM 五年分位"，
-- 用于无指数估值历史的 ETF（港股/中概等）兜底信号。
CREATE TABLE IF NOT EXISTS etf_daily (
    etf_code    VARCHAR NOT NULL,      -- 510300（无交易所后缀）
    trade_date  DATE NOT NULL,
    close_price DOUBLE,
    open_price  DOUBLE,
    high_price  DOUBLE,
    low_price   DOUBLE,
    volume      DOUBLE,
    turnover    DOUBLE,
    track_pe_ttm_five_year_percentile DOUBLE,
    source      VARCHAR NOT NULL,      -- ths
    fetch_time  TIMESTAMP NOT NULL,
    raw_hash    VARCHAR NOT NULL,
    confidence  VARCHAR NOT NULL,
    batch_id    VARCHAR NOT NULL,
    PRIMARY KEY (etf_code, trade_date, source)
);

-- 间接法现金流量表（2026-09-19 v24，Phase B 数据层）
-- 来源：CSMAR C17 的 FS_Comscfi.dta（216,862 行，1997-06-30 ~ 2025-03-31），
-- 属上市公司原始披露科目（非二次计算值），按「三色灯」green 直接导入。
-- 域纪律：独立低频域，不进入 A 股 readiness；自由现金流、杠杆（EBITDA/EBIT）
-- 与折旧摊销类指标依赖本表；缺失时相关指标必须如实 NULL，不得回退估算。
-- 列名语义见 config/csmar_field_verdict.json（裁定表只含本项目判定，不含原文）。
CREATE TABLE IF NOT EXISTS cash_flow_indirect (
    stock_code                          VARCHAR NOT NULL,
    report_date                         DATE    NOT NULL,
    report_type                         VARCHAR,
    net_profit                          DOUBLE,
    credit_impairment_loss              DOUBLE,
    unconfirmed_investment_loss         DOUBLE,
    asset_impairment_provision          DOUBLE,
    fixed_asset_depreciation            DOUBLE,
    investment_property_depreciation    DOUBLE,
    right_of_use_asset_depreciation     DOUBLE,
    intangible_asset_amortization       DOUBLE,
    long_term_prepaid_amortization      DOUBLE,
    disposal_long_term_asset_loss       DOUBLE,
    fixed_asset_scrap_loss              DOUBLE,
    fair_value_change_loss              DOUBLE,
    financial_expense                   DOUBLE,
    investment_loss                     DOUBLE,
    deferred_tax_asset_decrease         DOUBLE,
    deferred_tax_liability_increase     DOUBLE,
    inventory_decrease                  DOUBLE,
    operating_receivable_decrease       DOUBLE,
    operating_payable_increase          DOUBLE,
    other_adjustment                    DOUBLE,
    cf_from_operating_indirect          DOUBLE,
    debt_to_capital                     DOUBLE,
    convertible_bond_due_within_1y      DOUBLE,
    finance_lease_fixed_assets          DOUBLE,
    cash_ending_balance                 DOUBLE,
    cash_beginning_balance              DOUBLE,
    cash_equivalent_ending              DOUBLE,
    cash_equivalent_beginning           DOUBLE,
    cash_equivalent_net_increase        DOUBLE,
    source                              VARCHAR NOT NULL,
    fetch_time                          TIMESTAMP NOT NULL,
    raw_response_hash                   VARCHAR NOT NULL,
    confidence                          VARCHAR NOT NULL,
    batch_id                            VARCHAR NOT NULL,
    raw_data                            VARCHAR,
    PRIMARY KEY (stock_code, report_date)
);

-- 财报公布日期域（2026-09-19 v24，Phase B「时点可见性」）
-- 来源：CSMAR C17 的 FAR_Finidx.Annodt（1990-2024 年报）。实测覆盖率 97.7%
-- （74,509/76,262 条有效；1,753 条缺失集中在 2014-2021 年），缺失如实登记不补齐。
-- 用途：本项目历史研究此前只能采用「最新重述回看」口径（用今天才知道的数字判断
-- 当年），PRD §8.1 明确标注「非当时可见、不用于回测」。本表提供每份年报的公开日，
-- 使「当时可见」口径成为可能（年度频率；季报/中报公布日 CSMAR 不提供）。
-- 纪律：本表只描述「何时公开」，不改变任何财务数值口径。
CREATE TABLE IF NOT EXISTS financial_report_dates (
    stock_code     VARCHAR NOT NULL,
    report_date    DATE    NOT NULL,
    announce_date  DATE    NOT NULL,
    source         VARCHAR NOT NULL,
    fetch_time     TIMESTAMP NOT NULL,
    batch_id       VARCHAR NOT NULL,
    PRIMARY KEY (stock_code, report_date, source)
);

-- 投资/筹资活动现金流量补充域（2026-09-19 v25，Phase B）
-- 来源：CSMAR C17 的 FS_Comscfd.dta（直接法现金流量表）中本项目此前未映射的
-- 投资/筹资活动科目。主要为自由现金流提供「资本支出」输入
-- （资本支出 = 购建固定资产、无形资产和其他长期资产支付的现金），
-- 同时可用于交叉核验分红总额（分配股利、利润或偿付利息支付的现金）
-- 与融资活动流水（对应 funding_events）。
-- 域纪律：独立低频域；不进入 A 股 readiness；不修改 cash_flow 主表。
CREATE TABLE IF NOT EXISTS cash_flow_activity (
    stock_code                    VARCHAR NOT NULL,
    report_date                   DATE    NOT NULL,
    report_type                   VARCHAR,
    capex                         DOUBLE,   -- 购建固定资产、无形资产和其他长期资产支付的现金
    investment_recovered          DOUBLE,   -- 收回投资收到的现金
    investment_income_cash        DOUBLE,   -- 取得投资收益收到的现金
    disposal_long_asset_cash      DOUBLE,   -- 处置固定资产、无形资产和其他长期资产收回的现金净额
    disposal_subsidiary_cash      DOUBLE,   -- 处置子公司及其他营业单位收到的现金净额
    other_investing_inflow        DOUBLE,   -- 收到的其他与投资活动有关的现金
    investing_inflow_total        DOUBLE,   -- 投资活动现金流入小计
    investment_paid               DOUBLE,   -- 投资支付的现金
    acquire_subsidiary_cash       DOUBLE,   -- 取得子公司及其他营业单位支付的现金净额
    other_investing_outflow       DOUBLE,   -- 支付其他与投资活动有关的现金
    investing_outflow_total       DOUBLE,   -- 投资活动现金流出小计
    equity_investment_received    DOUBLE,   -- 吸收权益性投资收到的现金
    borrow_received               DOUBLE,   -- 取得借款收到的现金
    bond_issued                   DOUBLE,   -- 发行债券收到的现金
    other_financing_inflow        DOUBLE,   -- 收到其他与筹资活动有关的现金
    financing_inflow_total        DOUBLE,   -- 筹资活动现金流入小计
    debt_repaid                   DOUBLE,   -- 偿还债务支付的现金
    dividend_interest_paid        DOUBLE,   -- 分配股利、利润或偿付利息支付的现金
    other_financing_outflow       DOUBLE,   -- 支付其他与筹资活动有关的现金
    financing_outflow_total       DOUBLE,   -- 筹资活动现金流出小计
    other_cash_effect             DOUBLE,   -- 其他对现金的影响
    source                        VARCHAR NOT NULL,
    fetch_time                    TIMESTAMP NOT NULL,
    raw_response_hash             VARCHAR NOT NULL,
    confidence                    VARCHAR NOT NULL,
    batch_id                      VARCHAR NOT NULL,
    PRIMARY KEY (stock_code, report_date)
);

-- 扩展指标域（2026-09-19 v25，Phase B「缺失指标族」）
-- 用途：承载本项目此前完全没有、且 CSMAR C17 也无法直接采用（三色灯 yellow）的
-- 指标族。按「先接间接法、再自算、CSMAR 值作核验」的裁定，本表数值全部由本项目
-- 依据 config/csmar_field_verdict.json 记录的口径自算，source='derived_calculator'。
-- 列族：
--   turnover_*   周转率族（口径：累计营业收入或营业成本 ÷ 期末余额，CSMAR FI_T4「A」式）
--   ebit/ebitda  息税前利润 / 息税折旧摊销前利润（CSMAR FI_T5 明确定义的公式）
--   leverage_*   财务/经营/综合杠杆（CSMAR FI_T7 明确定义的公式）
--   fcf_*        自由现金流（本项目口径：经营现金流净额 − 资本支出，已在列注释标注）
-- 依赖：turnover 仅依赖 balance_sheet/income_statement；ebitda/leverage/fcf 另需
-- cash_flow_indirect 与 cash_flow_activity，缺失时对应列为 NULL（如实缺失，不估算）。
-- 域纪律：独立低频域，不进入 indicator_snapshot 主链，不影响 A 股 readiness。
CREATE TABLE IF NOT EXISTS indicator_ext (
    stock_code                    VARCHAR NOT NULL,
    report_date                   DATE    NOT NULL,
    -- 周转率族（CSMAR FI_T4「A」式：累计损益 ÷ 期末余额）
    receivables_turnover          DOUBLE,   -- 应收账款周转率
    inventory_turnover            DOUBLE,   -- 存货周转率
    accounts_payable_turnover     DOUBLE,   -- 应付账款周转率
    current_asset_turnover        DOUBLE,   -- 流动资产周转率
    fixed_asset_turnover          DOUBLE,   -- 固定资产周转率
    total_asset_turnover          DOUBLE,   -- 总资产周转率
    equity_turnover               DOUBLE,   -- 股东权益周转率
    operating_cycle_days          DOUBLE,   -- 营业周期（天）= 应收周转天数 + 存货周转天数
    -- 现金流与自由现金流族
    depreciation_amortization     DOUBLE,   -- 折旧摊销（固定资产折旧+无形资产摊销+长期待摊费用摊销）
    capex                         DOUBLE,   -- 资本支出
    operating_cash_flow           DOUBLE,   -- 经营活动现金流量净额
    free_cash_flow                DOUBLE,   -- 自由现金流（本项目口径：经营现金流净额 − 资本支出）
    fcf_margin                    DOUBLE,   -- 自由现金流 / 营业收入
    -- 利润与杠杆族
    ebit                          DOUBLE,   -- 息税前利润 = 净利润+所得税费用+财务费用
    ebitda                        DOUBLE,   -- 息税折旧摊销前利润 = EBIT + 折旧摊销
    leverage_financial            DOUBLE,   -- 财务杠杆 = EBIT / 利润总额
    leverage_operating            DOUBLE,   -- 经营杠杆 = EBITDA / EBIT
    leverage_total                DOUBLE,   -- 综合杠杆 = EBITDA / 利润总额
    calculated_at                 TIMESTAMP NOT NULL,
    source                        VARCHAR NOT NULL,
    data_version                  INTEGER NOT NULL,
    PRIMARY KEY (stock_code, report_date)
);
-- 指标空值原因（2026-11-14，依据 S5 §5 P2-1）。
-- 为什么需要：indicator_snapshot / indicator_ext 的 NULL 至少有 6 种含义
-- （源缺失 / 不适用 / 分母无效 / 没去抓 / 被遮蔽 / 该算没算），前端统一渲染成
-- "—"，用户无法区分"没有"和"坏了"，我们也失去自检信号。
-- 设计：稀疏表，只写「NULL 且原因已知」的单元格；不写正常有值的行。
-- reason_code 枚举见 app/core/quality/null_reasons.py（单一真相）。
CREATE TABLE IF NOT EXISTS indicator_null_reason (
    stock_code   VARCHAR NOT NULL,
    report_date  DATE    NOT NULL,
    field_name   VARCHAR NOT NULL,
    reason_code  VARCHAR NOT NULL,
    detail       VARCHAR,
    computed_at  TIMESTAMP NOT NULL,
    PRIMARY KEY (stock_code, report_date, field_name)
);

-- 字段覆盖率历史（2026-11-14，依据 S5 §5 C2 覆盖率看门狗基线）。
-- 为什么需要：现在"某字段覆盖率从 99.9% 掉到 1.8%"没有任何人知道
-- （2026Q3 fixed_assets 实测）。每轮体检写一行，环比跌幅超阈值即告警。
CREATE TABLE IF NOT EXISTS field_coverage_history (
    recorded_at    TIMESTAMP NOT NULL,
    run_id         VARCHAR   NOT NULL,
    domain         VARCHAR   NOT NULL,
    field_name     VARCHAR   NOT NULL,
    report_date    DATE,
    non_null_count BIGINT    NOT NULL,
    total_count    BIGINT    NOT NULL,
    coverage_pct   DOUBLE    NOT NULL,
    PRIMARY KEY (run_id, domain, field_name)
);

-- ─── 2026-11-14 第二批修复新增域（依据 S7）─────────────────────────

-- 行业变更历史（依据 S5 §5 P2-2 / 依据 S8 §2.1 J3）。
-- 为什么需要：我们只有"现在"的行业，任何回测里用"当前行业"都是未来信息。
-- 两个来源都是现成的：CSMAR 原始文件每个报告期都带 Indcd/Indnme（2012 证监会
-- 标准，1990~2025Q1），证监会接口的 `as_of_date` 也已经在适配器里排好序，
-- 只是写库时被压平成当前值。此表把"从哪天起属于哪个行业"留下来。
-- 口径纪律：只收 2012 证监会标准（Indcd）；`Indcd1`（上市公司协会口径）
-- 与 S8「只取证监会口径」冲突，不入库。
CREATE TABLE IF NOT EXISTS industry_history (
    stock_code     VARCHAR NOT NULL,
    effective_date DATE    NOT NULL,
    level1         VARCHAR,
    level2         VARCHAR,
    source         VARCHAR NOT NULL,   -- csmar_indcd | csrc_cninfo
    fetched_at     TIMESTAMP NOT NULL,
    PRIMARY KEY (stock_code, effective_date, source)
);

-- 港股日行情（依据 S8 §2.7 J12；行业口径总市值 = A 价 × 总股本，H 股按 A 价计）。
-- 只覆盖 A+H 映射表里的 H 股代码（约 202 只），日频、体量很小。
CREATE TABLE IF NOT EXISTS hk_price_daily (
    stock_code VARCHAR NOT NULL,   -- 港股代码（5 位，如 00941）
    trade_date DATE    NOT NULL,
    close      DOUBLE,
    source     VARCHAR NOT NULL,
    fetched_at TIMESTAMP NOT NULL,
    PRIMARY KEY (stock_code, trade_date)
);

-- 汇率日表（当前只需要 HKDCNY；设计成通用 pair 以便以后加 USDCNY）。
CREATE TABLE IF NOT EXISTS fx_rate_daily (
    pair       VARCHAR NOT NULL,   -- HKDCNY
    trade_date DATE    NOT NULL,
    rate       DOUBLE  NOT NULL,
    source     VARCHAR NOT NULL,
    fetched_at TIMESTAMP NOT NULL,
    PRIMARY KEY (pair, trade_date)
);

-- 报告元数据（依据 S8 §2.1 J3）：CSMAR 原始文件的 IfCorrect/DeclareDate/Typrep
-- 导入时被整体丢弃，导致 PRD 的 as_reported vs latest_restated 语义无法落地。
-- 只存"这一行是合并还是母公司报表、是否更正过、更正披露日"——
-- 数值仍在三表里，本表只做标记。
CREATE TABLE IF NOT EXISTS report_metadata (
    stock_code   VARCHAR NOT NULL,
    report_date  DATE    NOT NULL,
    report_type  VARCHAR,            -- consolidated | parent
    is_corrected BOOLEAN,
    declare_date DATE,
    source       VARCHAR NOT NULL,   -- csmar
    fetched_at   TIMESTAMP NOT NULL,
    PRIMARY KEY (stock_code, report_date, source)
);

-- A+H「H 股市值」快照（v41，依据 S8 §2.7 J12 的落地出口；依据 S9 补 API）。
-- 为什么需要：`app/core/ah_metrics.py::build_ah_snapshot()` 早已算出 203 只
-- A+H 的 `h_share_market_cap_cny`（H 价 × H 股本 × 汇率，人民币元）、AH 溢价、
-- 双侧股息率，但**没有任何出口**——无落库、无 API、前端零命中，用户永远
-- 看不到。本表就是它的持久化落点。
--
-- 口径纪律（与 ah_metrics 模块 docstring 一致，禁止在此重新解释）：
--   * 本表**不是** `indicator_snapshot` 的一部分，也**不改**它的任何列/算法；
--     行业口径的「总市值」仍是 `indicator_snapshot.total_market_cap`
--     （= A 股价格 × 总股本）。`ah_total_market_cap_cny` 只是 A+H 拆分参考量。
--   * 市值一律**人民币元**；`*_yield_pct` 是**百分数**（5.2 = 5.2%，注意
--     `build_ah_snapshot()` 返回 `a_yield`/`h_yield` 是**小数比例**，写入前
--     ×100，脚本 `scripts/refresh_ah_market_snapshot.py` 负责转换）。
--   * `h_shares` 由 `total_shares − circ_shares` 推导，`h_shares_confidence`
--     标注 `derived`（中国银行 +33%、建行 +4.8% 的已知偏差见模块 docstring）。
--   * 缺数据的股票**也写一行**（计算列为 NULL），原因码记在 `note`
--     （`status=incomplete; reason=missing_h_price` 这种格式），便于批量定位，
--     绝不伪造数值。
CREATE TABLE IF NOT EXISTS ah_market_snapshot (
    stock_code               VARCHAR   NOT NULL,
    hk_code                  VARCHAR,
    as_of                    DATE      NOT NULL,
    a_price_date             DATE,
    h_price_date             DATE,
    a_close                  DOUBLE,            -- A 股收盘价，元/股
    h_close_hkd              DOUBLE,            -- H 股收盘价，港元/股
    fx_hkd_cny               DOUBLE,            -- HKD→CNY 汇率，元/港元
    fx_date                  DATE,
    a_shares                 DOUBLE,            -- A 股股本，股
    h_shares                 DOUBLE,            -- H 股股本（推导），股
    total_shares             DOUBLE,            -- 总股本，股
    a_share_market_cap_cny   DOUBLE,            -- A 股部分，元
    h_share_market_cap_cny   DOUBLE,            -- H 股市值 = H 价 × H 股本 × 汇率，元
    ah_total_market_cap_cny  DOUBLE,            -- A 部分 + H 部分，元（参考量）
    ah_premium_pct           DOUBLE,            -- A 相对 H 溢价，百分点
    a_yield_pct              DOUBLE,            -- A 股息率，百分数
    h_yield_pct              DOUBLE,            -- H 股息率（税前），百分数
    h_yield_after_tax_pct    DOUBLE,            -- H 股息率（税后），百分数
    identity_status          VARCHAR,           -- ok/mismatch/not_comparable/insufficient_data
    identity_deviation_pct   DOUBLE,            -- 仅 ok/mismatch 两态有值，百分点
    h_shares_confidence      VARCHAR,           -- derived（唯一取值来源）
    note                     VARCHAR,           -- status=/reason= 机器可读 + 人可读说明
    source                   VARCHAR   NOT NULL,
    fetch_time               TIMESTAMP NOT NULL,
    PRIMARY KEY (stock_code, as_of)
);

-- 资产负债表补充域（2026-09-19 v27，"榨干数据包" R7）。
-- 为什么单独建表：这三项是主链 balance_sheet 未映射、但价值投资常用且**无法自算**的科目。
--   other_payables          其他应付款 —— 计算「大股东占款」（治理红旗）必需；
--                           本项目已有 other_receivables，缺的正是应付这一侧。
--   non_current_liab_due_1y 一年内到期的非流动负债 —— 有息负债完整口径必需
--                           （主链 interest_bearing_debt 目前仅 短借+长借+应付债券，低估）。
--   total_other_receivable  其他应收款合计 —— 与 other_payables 同源配对，
--                           避免主链 other_receivables（净额）与应付口径不匹配。
-- 来源：东方财富 F10 zcfzbAjaxNew（1 次请求/股票，5 个报告期），
-- 见 scripts/fetch_balance_sheet_ext.py。域纪律：独立低频域，不改主链 balance_sheet。
CREATE TABLE IF NOT EXISTS balance_sheet_ext (
    stock_code                VARCHAR NOT NULL,
    report_date               DATE    NOT NULL,
    report_type               VARCHAR,
    other_payables            DOUBLE,
    non_current_liab_due_1y   DOUBLE,
    total_other_receivable    DOUBLE,
    source                    VARCHAR NOT NULL,
    fetch_time                TIMESTAMP NOT NULL,
    raw_response_hash         VARCHAR NOT NULL,
    confidence                VARCHAR NOT NULL,
    batch_id                  VARCHAR NOT NULL,
    PRIMARY KEY (stock_code, report_date)
);

-- 已动用资本回报率 ROCE 的**年度序列**（v42，2026-11-16，依据 S11）。
-- 为什么单独建表：ROCE 的正确用法是「历史 ROCE 的中位数」（书中原文：
-- 「我们初步筛选出的约150家公司，都在过去5到10年甚至更长时间里，实现了
-- 超过20%的ROCE」）。单期值会被一次性损益和周期波动污染，而现有
-- `indicator_snapshot` 只存最新一期、`indicator_ext` 存的是逐报告期累计口径，
-- 都无法表达「十年序列」。本表每股每年一行，供中位数聚合与详情页画图。
--
-- 口径纪律（唯一真源是 `app/core/indicators/roce.py` 的 docstring，此处不复述）：
--   * CE = 总资产 − 流动负债（= 净营运资本 + 全部长期资产），**不剔现金**；
--   * EBIT = 利润总额 + 财务费用；只用年报（12-31）；
--   * 单年 ROCE = 当年 EBIT ÷ (期初CE + 期末CE)/2；
--   * **不设任何比例护栏**（用户 2026-11-16 裁决：极值不假，假的是数据源）；
--     唯一的 NULL 来自除法不成立（CE ≤ 0），status 如实标注，CE 原值保留可复核。
CREATE TABLE IF NOT EXISTS roce_history (
    stock_code    VARCHAR NOT NULL,
    report_date   DATE    NOT NULL,   -- 年报期（12-31）
    ce            DOUBLE,             -- 已动用资本（期末）
    ce_prev       DOUBLE,             -- 已动用资本（上年同期，作为期初）
    ebit          DOUBLE,             -- 息税前利润（元）
    roce          DOUBLE,             -- 小数比例；分母非正时为 NULL
    status        VARCHAR NOT NULL,   -- OK / INVALID_DENOMINATOR / MISSING_EBIT
    calculated_at TIMESTAMP NOT NULL,
    source        VARCHAR NOT NULL,
    data_version  INTEGER NOT NULL,
    PRIMARY KEY (stock_code, report_date)
);

-- 员工人数历史域（2026-09-19 v28，"榨干数据包" R8）。
-- 用途：计算「人均创收 / 人均创利」——判断公司是真高效还是靠堆人。
-- 为什么需要历史序列：本项目 company_profile.employee_num 是**当前快照**，
-- 用它去除历史期收入会把「今天的员工数」套到「当年的收入」上（同类口径错误
-- 参见 ops-knowledge-base D23）。故历史期用 CSMAR FAR_Finidx.Nstaff 的
-- 逐年员工数，当前期回退到 company_profile.employee_num。
-- 来源：CSMAR C17 FAR_Finidx.Nstaff（1990-2024）+ company_profile（当前）。
CREATE TABLE IF NOT EXISTS company_employee_history (
    stock_code      VARCHAR NOT NULL,
    report_date     DATE    NOT NULL,
    employee_count  BIGINT,
    source          VARCHAR NOT NULL,
    fetch_time      TIMESTAMP NOT NULL,
    batch_id        VARCHAR NOT NULL,
    PRIMARY KEY (stock_code, report_date, source)
);

-- 金融行业专用科目域（2026-09-19 v29，"榨干数据包" R9）。
-- 来源：CSMAR C17 的 FS_Combas / FS_Comins 中 A0b*(银行) / A0i*(保险) /
-- A0d*(证券) / A0f*(其他金融) 前缀科目，覆盖 78 只金融股（38 银行 + 36 券商 +
-- 1 保险 + 1 信托 + 2 金控），1990-2025Q1。
--
-- **为什么不进筛选界面**：银行/保险/证券的科目名称与含义只对该行业成立，
-- 对另外 5,464 只非金融股毫无意义。把它们放进全市场字段选择器，只会制造
-- 「选中后 98% 的股票都无数据」的伪条件 —— 与死条件同样有害。
-- 故本域定位为**行业研究域**：供个股详情/专项分析按行业取用，不做横截面筛选。
--
-- **已知不可得**：6 个监管比率（资本充足率/核心一级/一级/不良贷款率/
-- 拨备覆盖率/风险覆盖率）**CSMAR C17 不含**，东财 F10 的可及端点也未提供。
-- 主链 balance_sheet 的这 6 列保持 NULL 并如实披露，不用估算填充。
-- 2026-11-15：本表**不是静态冷库表**——2025Q2+ 由 FINANCIAL_SECTOR 补采（eastmoney_f10）持续写入，必须留在主库。
CREATE TABLE IF NOT EXISTS financial_sector_items (
    stock_code                     VARCHAR NOT NULL,
    report_date                    DATE    NOT NULL,
    report_type                    VARCHAR,
    -- 银行
    cash_and_cb_balance            DOUBLE,   -- 现金及存放中央银行款项
    due_from_banks                 DOUBLE,   -- 存放同业款项
    loans_and_advances             DOUBLE,   -- 发放贷款及垫款净额
    borrowing_from_cb              DOUBLE,   -- 向中央银行借款
    deposits_and_interbank         DOUBLE,   -- 吸收存款及同业存放
    interbank_deposits             DOUBLE,   -- 其中：同业及其他金融机构存放款项
    customer_deposits              DOUBLE,   -- 其中：吸收存款
    interest_income                DOUBLE,   -- 利息收入
    interest_expense               DOUBLE,   -- 利息支出
    net_interest_income            DOUBLE,   -- 利息净收入
    -- 保险
    premiums_receivable            DOUBLE,   -- 应收保费净额
    insurance_contract_reserve     DOUBLE,   -- 保险合同准备金
    -- v44（依据 S12 P0-6）：保险股「保险合同负债」专用落点。此前被误映射进
    -- 通用 `contract_liabilities`；ALTER 迁移也声明本列，两处必须保持同步。
    insurance_contract_liability   DOUBLE,   -- 保险合同负债
    policyholder_deposits          DOUBLE,   -- 保户储金及投资款
    earned_premiums                DOUBLE,   -- 已赚保费
    claim_payments_net             DOUBLE,   -- 赔付支出净额
    -- 证券
    settlement_reserve             DOUBLE,   -- 结算备付金
    customer_settlement_reserve    DOUBLE,   -- 其中：客户备付金
    margin_deposits_paid           DOUBLE,   -- 存出保证金
    client_securities_deposits     DOUBLE,   -- 代理买卖证券款
    underwriting_securities        DOUBLE,   -- 代理承销证券款
    fee_commission_income_net      DOUBLE,   -- 手续费及佣金净收入
    -- 其他金融（通用）
    interbank_lending              DOUBLE,   -- 拆出资金净额
    reverse_repo_assets            DOUBLE,   -- 买入返售金融资产净额
    interbank_borrowing            DOUBLE,   -- 拆入资金
    repo_liabilities               DOUBLE,   -- 卖出回购金融资产款
    source                         VARCHAR NOT NULL,
    fetch_time                     TIMESTAMP NOT NULL,
    raw_response_hash              VARCHAR NOT NULL,
    confidence                     VARCHAR NOT NULL,
    batch_id                       VARCHAR NOT NULL,
    PRIMARY KEY (stock_code, report_date)
);


-- CSMAR 每股指标历史域（2026-09-19 v31，"榨干数据包" R11）。
-- 来源：CSMAR C17 FI_T9.dta（每股指标，303,065 行，1990-2025Q1）。
--
-- 定位：**交叉核验源**。本项目已自算 bps / revenue_per_share / ocf_per_share /
-- retained_earnings_per_share（indicator_ext，覆盖最新报告期）；FI_T9 是
-- CSMAR 用其自有股本口径独立算出的一套，可用于验证我们自算值是否可靠，
-- 并提供我们未自算的每股明细（每股有形资产/负债/资本公积/盈余公积等）。
--
-- **不进筛选界面**：与 indicator_ext 的每股族语义重叠，且数据截止 2025Q1；
-- 放进字段表会让用户在同一概念上看到两套口径相近却不同的数（伪选择）。
-- 域纪律：独立历史域，只作核验与专项研究，不参与横截面筛选。
-- 冷库表 csmar_per_share_history：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- CSMAR 披露指标域（2026-09-19 v33）。来源 FI_T2.dta（243,202 行）。
-- 为什么单独建：这些是**上市公司年报财务摘要里的官方披露值**（非 CSMAR 二次计算），
-- 与自算口径不同，尤其「加权平均ROE」是证监会/交易所标准披露口径
-- （本项目的 roe 是简单口径：TTM 归母净利 / 平均归母权益）。
--   non_recurring_gain_loss  非经常性损益
--   roe_weighted             加权平均净资产收益率（官方口径）
--   roe_weighted_deducted    扣非加权平均ROE
--   eps_deducted_basic       扣非基本每股收益
--   ocf_per_share_disclosed  每股经营活动现金流量净额
--   bps_parent_disclosed     归属母公司每股净资产
--   eps_basic / eps_diluted  基本/稀释每股收益
-- 域纪律：独立域；duplicates 自算指标时只作交叉核验，不替换主链。
-- 冷库表 csmar_disclosure_metrics：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- CSMAR 风险与治理因子域（2026-09-19 v33）。来源 BDT_FinIndex.dta（67,193 行）。
-- 这批的核心价值是**需要多年序列才能自算**或**需要我们没有的原始科目**的因子：
--   profits_volatility_3y    盈利波动性（(EBIT/总资产) 三年滚动标准差）
--   cashflow_volatility_3y   现金流波动性（(现金流/总资产) 三年滚动标准差）
--   non_debt_tax_shield      非债务税盾（折旧/总资产）
--   tax_bearing              税负
--   bank_loan_ratio          银行借款比例
--   short_loan_dependence    短期借款依赖度
--   shareholders_occupy      大股东占款（与 indicator_ext.shareholder_occupation 交叉核验）
--   financial_liability      金融负债 / operating_liability 经营负债
--   working_capital_turnover 营运资金周转率 / cash_equivalents_turnover 现金及现金等价物周转率
--   tangible_asset_ratio     有形资产比率 / admin_expense_rate 管理费用率
--   book_to_market_bdt       账面市值比 / effective_tax_rate 实际税率
-- 域纪律：独立域，不进筛选界面（数据截止 2025Q1 且部分与自算指标重叠）。
-- 冷库表 csmar_risk_factors：已迁至 Parquet 冷库（2026-11-15，依据 S10），
-- 见 config/cold_archive.yaml + scripts/cold_archive_split.py / scripts/cold_archive_switch.py；
-- 主库仅留同名视图。恢复：CREATE TABLE ... AS SELECT * FROM read_parquet(...)。


-- ── CSMAR 剩余指标表全量导入域（2026-09-19 v34）──────────────────────
-- 「榨干数据包」的完整性收口：把此前未接入的 11 张 CSMAR 指标表**整表导入**，
-- 共 425 个数据字段。列名保留 CSMAR 原始代码（F010101A 等），
-- 中文名与口径见 data package 内的字段字典（field_dictionary.csv）。
--
-- 为什么这批用代码列名而不逐个起可读名：
--   这批字段里大量是同一概念的 A/B/C/D/TTM 变体（如 ROE 有 4 种算法 × 4 个期间），
--   逐个起中文名既无必要也易出错；保留原始代码可保证与 CSMAR 文档一一对应，
--   且查询时可用字典表 join 出中文名。
--
-- 域纪律：**不进筛选界面**。数据截止 2025-03-31，且与自算指标大量重叠；
--   把它们放进全市场字段选择器会制造「同概念多套口径」的伪选择。
--   定位是：完整归档 + 交叉核验 + 专项研究。
-- FI_T1（302,959 行）；列名为 CSMAR 原始代码，中文名见字段字典
-- 冷库表 csmar_fi_t1：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- FI_T8（302,716 行）；列名为 CSMAR 原始代码，中文名见字段字典
-- 冷库表 csmar_fi_t8：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- FI_T9（303,065 行）；列名为 CSMAR 原始代码，中文名见字段字典
-- 冷库表 csmar_fi_t9：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- FI_T3（302,959 行）；列名为 CSMAR 原始代码，中文名见字段字典
-- 冷库表 csmar_fi_t3：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- FI_T6（301,294 行）；列名为 CSMAR 原始代码，中文名见字段字典
-- 冷库表 csmar_fi_t6：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- FI_T5（305,273 行）；列名为 CSMAR 原始代码，中文名见字段字典
-- 冷库表 csmar_fi_t5：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- FI_T10（264,772 行）；列名为 CSMAR 原始代码，中文名见字段字典
-- 冷库表 csmar_fi_t10：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- FI_T4（304,505 行）；列名为 CSMAR 原始代码，中文名见字段字典
-- 冷库表 csmar_fi_t4：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- FI_T11（260,092 行）；列名为 CSMAR 原始代码，中文名见字段字典
-- 冷库表 csmar_fi_t11：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- FAR_Finidx（76,262 行）；列名为 CSMAR 原始代码，中文名见字段字典
-- 冷库表 csmar_far_finidx：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- ── CSMAR 三表剩余科目 + 金融专用科目全量（2026-09-19 v35）─────────────
-- 「榨干」的最后一格：三张报表里本项目未映射的 100 个科目
-- （投资性房地产、开发支出、长期待摊费用、库存股、其他综合收益、专项储备、
--   其他权益工具、持有待售资产、长期应收款、债权投资、持续经营/终止经营净利润、
--   其他综合收益总额、资产处置收益…），以及金融专用科目全量 109 列。
-- 列名保留 CSMAR 代码，中文名见数据包内的字段字典。
-- 域纪律：归档与专项研究用，不进筛选界面（历史期 + 口径重叠）。
-- FS_Combas 剩余科目（51 列）；列名为 CSMAR 代码，中文名见字段字典
-- 冷库表 csmar_balance_items：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- FS_Comins 剩余科目（25 列）；列名为 CSMAR 代码，中文名见字段字典
-- 冷库表 csmar_income_items：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- FS_Comscfd 剩余科目（24 列）；列名为 CSMAR 代码，中文名见字段字典
-- 冷库表 csmar_cashflow_items：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- 金融行业专用科目全量（109 列，银行/保险/证券/其他金融前缀）
-- 冷库表 csmar_financial_items：已迁至 Parquet 冷库，见 config/cold_archive.yaml +
-- scripts/cold_archive_split.py / scripts/cold_archive_switch.py；主库仅留同名视图。


-- ─── 字段级财务版本仓（schema v51，2026-12-17，依据 reports/213 §3 / reports/211 §3.2）───
-- 现有三张表（balance_sheet / income_statement / cash_flow）继续作为「最新值投影」保留；
-- 本表只 append、不删旧版本。**主键是业务内容指纹 version_key，不是 (stock_code, report_date)**：
-- 同一股票/报告期/字段可以有多份公告版本（原公告 + 更正），不同字段各自独立成版本。
-- available_at = 市场可见时间（北京时间 naive TIMESTAMP）；ingested_at = 系统首次导入时间（仅审计）。
-- 公告只知日期时，可见时间保守取「公告日后的下一个交易日 00:00」，available_precision 标
-- 'date_only_conservative'；不假设公告日当天可用。读法见 app/core/financial_versions/。
-- v50 起 DuckDB 不再建二级索引（D2 / 静态守卫）：这里只靠 PRIMARY KEY，不新增索引。
CREATE TABLE IF NOT EXISTS financial_statement_version (
    version_key           VARCHAR PRIMARY KEY,  -- 业务内容指纹（幂等键），同公告同字段同值 = 同一个 key
    stock_code            VARCHAR NOT NULL,     -- 6 位代码，与现有三表 PK 的 stock_code 对齐
    source_symbol         VARCHAR,              -- 源原始标识（如 '002714.SZ'），便于回溯
    statement             VARCHAR NOT NULL,     -- income_statement / balance_sheet / cash_flow
    report_date           DATE NOT NULL,
    statement_scope       VARCHAR NOT NULL DEFAULT 'consolidated',
    field_name            VARCHAR NOT NULL,     -- 项目/字段，如 'interest_expense'
    period_start          DATE,                 -- 累计期起（如 2026-01-01）
    period_end            DATE,                 -- 累计期止（如 2026-09-30）
    value                 DOUBLE,               -- 允许 NULL：明确的置空也是一条版本
    unit                  VARCHAR,              -- 如 'CNY'
    announcement_id       VARCHAR,              -- 公告编号；原公告与更正公告各一个
    announcement_date     DATE,                 -- 公告日期（只有日期，没有时分秒）
    available_at          TIMESTAMP NOT NULL,   -- 市场可见时间（北京时间）；绝不等于抓取时间
    available_precision   VARCHAR NOT NULL,     -- 'datetime' | 'date_only_conservative'
    ingested_at           TIMESTAMP NOT NULL,   -- 本系统首次导入时间（仅审计，不参与 PIT）
    source                VARCHAR NOT NULL,
    source_version_order  INTEGER NOT NULL DEFAULT 0, -- 同 available_at 时的源定义版本次序
    revision_kind         VARCHAR NOT NULL DEFAULT 'original', -- original/correction/restatement/supplement/unknown
    previous_version_key  VARCHAR,              -- 同字段上一版本（按 PIT 次序；无则为 NULL）
    raw_evidence_hash     VARCHAR,              -- 原始证据哈希（可选）
    raw_evidence_ref      VARCHAR,              -- 原始证据位置/URL（可选）
    normalization_rule    VARCHAR,              -- 单位/口径归一规则（可选）
    pit_certified         BOOLEAN NOT NULL DEFAULT FALSE -- 只有通过认证门禁的版本才可被要求过滤
);

-- 公告更正事件：一条「某公告把某股票某期某字段从旧版本改成新版本」的审计记录。
-- 只在 revision_kind 属于 correction/restatement/supplement 且版本是**新插入**时写入（幂等）。
CREATE TABLE IF NOT EXISTS financial_revision_event (
    event_key             VARCHAR PRIMARY KEY,  -- 事件内容指纹（公告 + 字段 + 新版本）
    stock_code            VARCHAR NOT NULL,
    statement             VARCHAR NOT NULL,
    report_date           DATE NOT NULL,
    statement_scope       VARCHAR NOT NULL DEFAULT 'consolidated',
    field_name            VARCHAR NOT NULL,
    announcement_id       VARCHAR NOT NULL,
    announcement_date     DATE,
    available_at          TIMESTAMP NOT NULL,
    previous_version_key  VARCHAR,
    new_version_key       VARCHAR NOT NULL,
    revision_kind         VARCHAR NOT NULL,
    reason                VARCHAR,
    evidence_ref          VARCHAR,
    recorded_at           TIMESTAMP NOT NULL
);

-- ─── 历史回测数据层（schema v52，2026-12-17）─────────────────────────────
-- 只增不改：旧三表、indicator_snapshot、现有页面查询完全不动。
-- 以下表提供退市/非上市证券的历史生命周期、原始价+交易状态、行业观测、
-- 基准指数/成分、公司行动事件与退市终局缺口。数据由 staging 审核后按
-- 维护脚本写入，不混入当前 latest 投影。

-- 非上市/退市证券生命周期（Baostock query_stock_basic）：身份与最后记录日。
CREATE TABLE IF NOT EXISTS security_lifecycle (
    stock_code            VARCHAR NOT NULL,
    exchange              VARCHAR,
    bs_code               VARCHAR,
    name                  VARCHAR,
    ipo_date              DATE,
    out_date              DATE,
    bs_type               VARCHAR,
    bs_status             VARCHAR,
    name_match            BOOLEAN,
    history_rows          BIGINT,
    first_date            DATE,
    last_date             DATE,
    is_st_days            BIGINT,
    suspended_days        BIGINT,
    fetched_at            TIMESTAMP,
    basic_response_hash   VARCHAR,
    history_response_hash VARCHAR,
    source                VARCHAR NOT NULL,
    PRIMARY KEY (stock_code, source)
);

-- 退市/非上市股原始日线（未复权）+ 每日交易状态；用于补齐 699 只无行情缺口，
-- 并给回测提供可成交性（tradestatus=1 才可交易）与历史 ST 标记。
CREATE TABLE IF NOT EXISTS security_price_history (
    stock_code   VARCHAR NOT NULL,
    trade_date   DATE NOT NULL,
    open         DOUBLE,
    high         DOUBLE,
    low          DOUBLE,
    close        DOUBLE,
    preclose     DOUBLE,
    volume       DOUBLE,
    amount       DOUBLE,
    turnover     DOUBLE,
    pct_chg      DOUBLE,
    tradestatus  INTEGER,
    is_st        INTEGER,
    adjustflag   VARCHAR,
    source       VARCHAR NOT NULL,
    PRIMARY KEY (stock_code, trade_date, source)
);

-- 行业分类时间轴（新轴，独立于旧 industry_history）：协会口径 Indcd1 全史 +
-- baostock continuation 快照。available_at 是保守可知时间，仍是观测口径，
-- 不等于真实业务生效日；两轴不得混拼。
CREATE TABLE IF NOT EXISTS industry_observation (
    stock_code       VARCHAR NOT NULL,
    report_date      DATE    NOT NULL,
    taxonomy         VARCHAR NOT NULL,
    taxonomy_version VARCHAR NOT NULL,
    level1_code      VARCHAR,
    level1_name      VARCHAR,
    level2_code      VARCHAR,
    level2_name      VARCHAR,
    legacy_indcd     VARCHAR,
    legacy_indcd_name VARCHAR,
    legacy_same_code BOOLEAN,
    disclosure_source VARCHAR,
    available_at     DATE,
    availability_basis VARCHAR,
    in_new_scope     BOOLEAN,
    source           VARCHAR,
    PRIMARY KEY (stock_code, report_date, taxonomy)
);

-- 基准指数日线（价格指数，非全收益）：baostock 2004/2005 起 5 个指数。
CREATE TABLE IF NOT EXISTS benchmark_price_daily (
    index_code   VARCHAR NOT NULL,
    trade_date   DATE NOT NULL,
    open         DOUBLE,
    high         DOUBLE,
    low          DOUBLE,
    close        DOUBLE,
    volume       DOUBLE,
    amount       DOUBLE,
    pct_chg      DOUBLE,
    baostock_code VARCHAR,
    source       VARCHAR NOT NULL,
    PRIMARY KEY (index_code, trade_date, source)
);

-- 指数成分区间：in_date / out_date 是观察快照边界，不是官方换样生效日；
-- out_date NULL 表示截至末次快照仍在池。多段进出各一行。
CREATE TABLE IF NOT EXISTS index_membership (
    index_code       VARCHAR NOT NULL,
    stock_code       VARCHAR NOT NULL,
    in_date          DATE NOT NULL,
    out_date         DATE,
    in_basis         VARCHAR,
    out_basis        VARCHAR,
    first_seen_as_of DATE,
    last_seen_as_of  DATE,
    snapshots_seen   INTEGER,
    source           VARCHAR NOT NULL,
    PRIMARY KEY (index_code, stock_code, in_date, source)
);

-- 公司行动归一事件账本：四个源并集、冲突保留 flags，不篡改源值。
CREATE TABLE IF NOT EXISTS corporate_action_event (
    stock_code          VARCHAR NOT NULL,
    event_date          DATE NOT NULL,
    cash_per_share      DOUBLE,
    bonus_per_share     DOUBLE,
    transfer_per_share  DOUBLE,
    rights_ratio        DOUBLE,
    rights_price        DOUBLE,
    announcement_date   TIMESTAMP,
    dividend_source     VARCHAR,
    share_source        VARCHAR,
    rights_source       VARCHAR,
    rights_price_source VARCHAR,
    xdxr_fenhong        DOUBLE,
    xdxr_songzhuangu    DOUBLE,
    xdxr_peigu          DOUBLE,
    xdxr_peigujia       DOUBLE,
    div_dividend_per_share DOUBLE,
    div_stock_dividend  DOUBLE,
    div_transfer_share  DOUBLE,
    funding_issue_price DOUBLE,
    funding_issue_shares DOUBLE,
    funding_raise_funds DOUBLE,
    funding_announce_date TIMESTAMP,
    funding_list_date   TIMESTAMP,
    quarantine_reason   VARCHAR,
    share_event_class   VARCHAR,
    status              VARCHAR,
    flags               VARCHAR,
    sources             VARCHAR,
    event_source        VARCHAR,
    alpha_match         VARCHAR,
    overlay_action      VARCHAR,
    alpha_D             DOUBLE,
    alpha_share         DOUBLE,
    alpha_numerator     DOUBLE,
    alpha_denominator   DOUBLE,
    alpha_announce_date TIMESTAMP,
    alpha_pay_date      TIMESTAMP,
    alpha_announcement  VARCHAR,
    PRIMARY KEY (stock_code, event_date)
);

-- 退市/换股终局缺口标记：免费源拿不到现金选择权/换股比例时不得默认末行兑现。
CREATE TABLE IF NOT EXISTS security_terminal_status (
    stock_code        VARCHAR PRIMARY KEY,
    name              VARCHAR,
    listing_date      DATE,
    is_listed         BOOLEAN,
    market_group      VARCHAR,
    price_rows        BIGINT,
    first_price_date  DATE,
    last_price_date   DATE,
    xdxr_rows         BIGINT,
    dividend_rows     BIGINT,
    settlement_status VARCHAR,
    flags             VARCHAR
);

-- AlphaPilot 免费 opendata `financials/cn`（2014–2026 按公告年）字段级观测：
-- 5,279,510 行；original 4,968,494 / restatement 311,016（都是“该值所在定期报告
-- 的公告日”口径，不是更正公告生效日；中间更正公告需另由 CNINFO 时间轴校准）。
-- pit_certified 全部 FALSE：本表是外部厂商重建的原始披露/比较数，不能冒充已认证。
CREATE TABLE IF NOT EXISTS financial_history_observation (
    observation_key      VARCHAR PRIMARY KEY,
    stock_code           VARCHAR NOT NULL,
    source_symbol        VARCHAR,
    statement            VARCHAR,
    item                 VARCHAR NOT NULL,
    field_name           VARCHAR,
    mapping_kind         VARCHAR,
    observation_kind     VARCHAR,
    period_start         DATE,
    period_end           DATE NOT NULL,
    value                DOUBLE,
    unit                 VARCHAR,
    announcement_id      VARCHAR,
    announcement_date    DATE,
    available_at         TIMESTAMP NOT NULL,
    available_precision  VARCHAR,
    version_group_key    VARCHAR,
    version_order        BIGINT,
    version_count        BIGINT,
    previous_observation_key VARCHAR,
    revision_kind        VARCHAR,
    value_changed_from_previous BOOLEAN,
    is_same_value_repeat BOOLEAN,
    is_latest_version    BOOLEAN,
    timing_flag          VARCHAR,
    period_end_floor_applied BOOLEAN,
    same_announced_multiple_announcements BOOLEAN,
    pit_certified        BOOLEAN NOT NULL DEFAULT FALSE,
    source               VARCHAR,
    source_file          VARCHAR,
    source_sha256        VARCHAR,
    source_row_no        BIGINT
);

-- CSMAR C17 原始附件 1990–2014 A股 as-reported 年度长历史（schema v54，2026-12-18）：
-- 686,340 字段观测 / 743,197 版本 / 375,816 主库对照；2,917 只、1990–2014。
-- 12-31 原始行 + 01-01 次年比较重述行；available_at=FAR Annodt 下一交易日（date-only保守）。
-- pit_certified 全部 FALSE；主库 declare_date 前视与 neither quarantine 仅标记、不静默改主库。
CREATE TABLE IF NOT EXISTS csmar_long_financial_observation (
    observation_key       VARCHAR PRIMARY KEY,
    version_group_key     VARCHAR,
    stock_code            VARCHAR NOT NULL,
    source_symbol         VARCHAR,
    statement             VARCHAR,
    field_name            VARCHAR,
    period_start          TIMESTAMP,
    period_end            TIMESTAMP,
    source_accper         TIMESTAMP,
    row_kind              VARCHAR,
    containing_report_date TIMESTAMP,
    value                 DOUBLE,
    unit                  VARCHAR,
    typrep                VARCHAR,
    source_file           VARCHAR,
    source_column         VARCHAR,
    source_column_index   BIGINT,
    source_column_label   VARCHAR,
    source_row_no         BIGINT,
    announcement_date     TIMESTAMP,
    announcement_source   VARCHAR,
    available_at          TIMESTAMP,  -- NULL = FAR Annodt 缺失/时间未认证（1,281 行），不得进入 PIT
    available_precision   VARCHAR,
    if_correct            BOOLEAN,
    correction_date       TIMESTAMP,
    correction_dates      VARCHAR,
    correction_date_count BIGINT,
    timing_status         VARCHAR,
    timing_certified      BOOLEAN,
    certification_status  VARCHAR,
    pit_certified         BOOLEAN NOT NULL DEFAULT FALSE,
    source                VARCHAR,
    main_value            DOUBLE,
    main_declare_date     TIMESTAMP,
    main_compare_status   VARCHAR,
    main_lookahead_flag   BOOLEAN,
    quarantine_flag       BOOLEAN,
    main_declare_before_original_announce BOOLEAN
);

CREATE TABLE IF NOT EXISTS csmar_long_financial_version (
    version_key           VARCHAR PRIMARY KEY,
    version_group_key     VARCHAR,
    stock_code            VARCHAR NOT NULL,
    statement             VARCHAR,
    field_name            VARCHAR,
    period_end            TIMESTAMP,
    version_order         BIGINT,
    version_count         BIGINT,
    version_kind          VARCHAR,
    value                 DOUBLE,
    value_known           BOOLEAN,
    announcement_date     TIMESTAMP,
    announcement_id       VARCHAR,
    available_at          TIMESTAMP,
    available_precision   DOUBLE,
    source                VARCHAR,
    source_file           VARCHAR,
    source_column         VARCHAR,
    source_column_index   BIGINT,
    source_row_no         BIGINT,
    evidence_ref          VARCHAR,
    correction_date       TIMESTAMP,
    value_changed_from_previous BOOLEAN,
    is_latest_version     BOOLEAN,
    is_latest_known_version BOOLEAN,
    main_compare_status   VARCHAR,
    main_lookahead_flag   BOOLEAN,
    quarantine_flag       BOOLEAN,
    cninfo_verification   VARCHAR,
    cninfo_evidence_ref   VARCHAR,
    timing_certified      BOOLEAN,
    pit_certified         BOOLEAN,
    certification_status  VARCHAR,
    notes                 VARCHAR,
    previous_version_key  VARCHAR,
    cninfo_label          VARCHAR
);

CREATE TABLE IF NOT EXISTS csmar_long_main_comparison (
    version_group_key     VARCHAR PRIMARY KEY,
    stock_code            VARCHAR,
    statement             VARCHAR,
    field_name            VARCHAR,
    period_end            VARCHAR,
    original_value        DOUBLE,
    original_announcement_date TIMESTAMP,
    comparative_open_value DOUBLE,
    comparative_announcement_date TIMESTAMP,
    comparative_if_correct BOOLEAN,
    comparative_correction_date TIMESTAMP,
    main_value            DOUBLE,
    main_declare_date     TIMESTAMP,
    main_compare_status   VARCHAR,
    main_lookahead_flag   BOOLEAN,
    quarantine_flag       BOOLEAN,
    main_declare_before_original_announce BOOLEAN
);

-- CNINFO 全市场历史公告时间轴（2006–2026；schema v55，2026-12-18）：
-- 511,702 唯一公告 / 6,205 只；period_report 302,606（annual 65,390 等）；
-- correction_related 35,354；announcement_at = announcement_time_utc 的 TIMESTAMPTZ。
-- 这是真实公告时间记录（非候选推断），但 period_type/报告期仍需与财务观测按公告ID/标题核对。
CREATE TABLE IF NOT EXISTS announcement_timeline (
    announcement_id         VARCHAR PRIMARY KEY,
    stock_code              VARCHAR NOT NULL,
    sec_name                VARCHAR,
    org_id                  VARCHAR,
    title                   VARCHAR,
    announcement_time_ms    BIGINT,
    announcement_time_utc   VARCHAR,
    announcement_at         TIMESTAMPTZ,
    announce_date           DATE,
    adjunct_url             VARCHAR,
    adjunct_size            VARCHAR,
    adjunct_type            VARCHAR,
    announcement_type       VARCHAR,
    page_column             VARCHAR,
    category                VARCHAR,
    searchkey               VARCHAR,
    query_kind              VARCHAR,
    query_label             VARCHAR,
    query_year              BIGINT,
    query_key               VARCHAR,
    window_start            VARCHAR,
    window_end              VARCHAR,
    page_num                BIGINT,
    raw_hash                VARCHAR,
    title_kind              VARCHAR,
    period_type             VARCHAR,
    inferred_report_date    DATE,
    is_summary              BOOLEAN,
    is_english              BOOLEAN,
    query_keys              VARCHAR[],
    categories              VARCHAR[],
    searchkeys              VARCHAR[],
    hit_count               BIGINT
);


"""

# ─── SQLite Schema (操作库) ───────────────────────────────────────────

SQLITE_SCHEMA_V1 = """
-- Schema 版本追踪
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    description TEXT NOT NULL,
    applied_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- DSL 表达式注册表（版本化，不可变）
CREATE TABLE IF NOT EXISTS dsl_expressions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    version         INTEGER NOT NULL,
    expression_text TEXT NOT NULL,
    ast_json        TEXT,
    status          TEXT NOT NULL DEFAULT 'draft',  -- draft/validated/single_previewed/previewed/published
    description     TEXT,
    direction       TEXT,                             -- higher_is_better / lower_is_better / none
    historical_capable BOOLEAN,
    content_hash    TEXT,                              -- P1-23修复: 独立列存储内容哈希
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(name, version)
);

-- 表达式依赖关系
CREATE TABLE IF NOT EXISTS dsl_dependencies (
    expression_id     INTEGER NOT NULL,
    depends_on_id     INTEGER NOT NULL,
    depends_on_version INTEGER NOT NULL,
    PRIMARY KEY (expression_id, depends_on_id),
    FOREIGN KEY (expression_id) REFERENCES dsl_expressions(id),
    FOREIGN KEY (depends_on_id) REFERENCES dsl_expressions(id)
);

-- 筛选规则
CREATE TABLE IF NOT EXISTS screening_rules (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    version         INTEGER NOT NULL,
    rule_json       TEXT NOT NULL,
    locked_indicators TEXT NOT NULL,    -- JSON: 指标名+版本快照
    status          TEXT NOT NULL DEFAULT 'draft',
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(name, version)
);

-- 保存的筛选结果
CREATE TABLE IF NOT EXISTS screening_results (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    title               TEXT NOT NULL,
    note                TEXT,
    rule_id             INTEGER,
    rule_version        INTEGER,
    data_date           TIMESTAMP NOT NULL,
    result_json         TEXT NOT NULL,
    columns_json        TEXT NOT NULL,
    sort_json           TEXT,
    confidence_summary  TEXT,
    created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (rule_id) REFERENCES screening_rules(id)
);

-- 自选列表
CREATE TABLE IF NOT EXISTS watchlist (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    stock_code      TEXT NOT NULL,
    group_name      TEXT DEFAULT 'default',
    source_rule_id  INTEGER,
    source_result_id INTEGER,
    added_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (source_rule_id) REFERENCES screening_rules(id),
    FOREIGN KEY (source_result_id) REFERENCES screening_results(id)
);

-- 股票黑名单（用户态：加入后该股票不再出现在任何研究面；
-- 原始数据仍留在 DuckDB、自动更新照常抓取。见 app/core/blacklist.py）
CREATE TABLE IF NOT EXISTS stock_blacklist (
    stock_code  TEXT PRIMARY KEY,
    reason      TEXT,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 浮动黑名单：规则库（用户态；命任一条即进浮动黑名单，OR 关系）
CREATE TABLE IF NOT EXISTS blacklist_rules (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_key        TEXT UNIQUE,          -- 预置规则用稳定 key（幂等灌入）；手工规则为 NULL
    name            TEXT NOT NULL,
    note            TEXT,
    enabled         INTEGER NOT NULL DEFAULT 1,
    conditions_json TEXT NOT NULL,        -- 与 ScreeningEngine 同一套 conditions 结构
    pool_json       TEXT NOT NULL DEFAULT '{}',  -- 池参数，如 {"max_listing_years": 1}
    origin          TEXT NOT NULL DEFAULT 'manual',  -- preset / manual
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 浮动黑名单：当前名册（每 (规则, 股票) 一行，便于解释"被哪条规则拉黑"）
CREATE TABLE IF NOT EXISTS blacklist_floating (
    rule_id       INTEGER NOT NULL,
    stock_code    TEXT NOT NULL,
    first_seen_at TIMESTAMP NOT NULL,
    last_seen_at  TIMESTAMP NOT NULL,
    PRIMARY KEY (rule_id, stock_code)
);

-- 浮动黑名单：进出事件（用户要的"有进有出"）
CREATE TABLE IF NOT EXISTS blacklist_floating_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at     TIMESTAMP NOT NULL,
    rule_id    INTEGER NOT NULL,
    stock_code TEXT NOT NULL,
    event      TEXT NOT NULL,             -- entered / exited
    UNIQUE (run_at, rule_id, stock_code, event)
);

-- 浮动黑名单：每轮重算的汇总（给前端看"上次重算时间/有进有出多少只"）
CREATE TABLE IF NOT EXISTS blacklist_floating_runs (
    run_at           TIMESTAMP PRIMARY KEY,
    rules_evaluated  INTEGER NOT NULL DEFAULT 0,
    entered          INTEGER NOT NULL DEFAULT 0,
    exited           INTEGER NOT NULL DEFAULT 0,
    status           TEXT NOT NULL DEFAULT 'ok',
    detail_json      TEXT
);

-- 人工覆写
CREATE TABLE IF NOT EXISTS manual_overrides (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    stock_code          TEXT NOT NULL,
    field_name          TEXT NOT NULL,
    report_date         DATE,
    original_value      REAL,
    override_value      REAL NOT NULL,
    reason              TEXT NOT NULL,
    correction_template TEXT,           -- JSON
    created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    rolled_back_at      TIMESTAMP,
    rolled_back_to      INTEGER,
    status              TEXT DEFAULT 'active'  -- M8-3修复: 专用状态列 (active/rolled_back/published)
);

-- 危险操作计划（两段式确认）
CREATE TABLE IF NOT EXISTS plans (
    plan_id         TEXT PRIMARY KEY,
    operation       TEXT NOT NULL,
    plan_summary    TEXT NOT NULL,      -- JSON
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    expires_at      TIMESTAMP NOT NULL,
    confirmed_at    TIMESTAMP,
    status          TEXT DEFAULT 'pending'  -- pending/executed/consumed/expired/cancelled
);

-- 任务日志
CREATE TABLE IF NOT EXISTS job_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_type    TEXT NOT NULL,
    status      TEXT NOT NULL,           -- running/success/failed
    started_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    finished_at TIMESTAMP,
    details_json TEXT
);

-- 重试列表
CREATE TABLE IF NOT EXISTS retry_list (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    stock_code    TEXT NOT NULL,
    data_type     TEXT NOT NULL,
    adapter       TEXT NOT NULL,
    error         TEXT,
    retry_count   INTEGER DEFAULT 0,
    max_retries   INTEGER DEFAULT 5,    -- P2修复: 最大重试次数
    next_retry_at TIMESTAMP,             -- P2修复: 下次重试时间
    last_attempt  TIMESTAMP,
    extra_json    TEXT,                   -- JSON: 请求补充参数，如 adjust=qfq
    -- 2026-11-12 契约 §5：失败种类。legal_empty / source_unsupported 不是
    -- 故障，直接结算进 missing_list，不得占用重试次数；unknown 兼容旧行。
    error_kind    TEXT DEFAULT 'unknown'
);

-- 缺失列表
CREATE TABLE IF NOT EXISTS missing_list (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    stock_code    TEXT NOT NULL,
    field_name    TEXT NOT NULL,
    reason_code   TEXT NOT NULL,
    resolved_at   TIMESTAMP,             -- P2修复: 解决时间
    detected_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- PDF 解析失败任务
CREATE TABLE IF NOT EXISTS pdf_tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    stock_code      TEXT NOT NULL,
    announcement_id TEXT,
    pdf_hash        TEXT,
    page            INTEGER,
    error           TEXT,
    status          TEXT DEFAULT 'pending'
);

-- 备份记录
CREATE TABLE IF NOT EXISTS backup_registry (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    type        TEXT NOT NULL,           -- full / incremental
    path        TEXT NOT NULL,
    checksum    TEXT NOT NULL,
    encrypted   BOOLEAN DEFAULT FALSE,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 用户配置
CREATE TABLE IF NOT EXISTS config (
    key         TEXT PRIMARY KEY,
    value       TEXT,
    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""


def drop_useless_secondary_indexes(store: DuckDBStore) -> dict[str, Any]:
    """v50：幂等删除 `DROPPED_SECONDARY_INDEXES` 里的全部二级索引。

    **为什么逐条独立提交、而不是塞进主迁移事务**：DuckDB 1.5.5 里 `DROP INDEX` 与
    `CREATE INDEX` 落在同一事务会抛
    ``InternalException: BoundIndex::CreateDeltaIndex is not supported for this index type``
    且连接被 invalidate（知识库 D2）。只 DROP 不 CREATE 没有这个问题 —— 副本实测 30 条
    全部删完 **0.0s**（元数据操作，不重写堆），数据零变更。
    这里仍然一条一个事务：单条失败不影响其余索引，也不污染主迁移事务。

    幂等：`DROP INDEX IF EXISTS` + 只在 `duckdb_indexes()` 里存在时才发语句，
    重复执行第二遍是纯 no-op（`dropped=[]`）。
    **失败不阻塞启动**：任何一条抛错只记 warning，返回里如实列出 `failed`。
    索引是性能设施，清理失败不该让整站起不来。

    **但"不阻塞启动"≠"假装清完了"**：返回值里带 ``complete``，只有
    「索引目录读得到 + 无失败项 + 无残留」才算完成；调用方
    （`init_duckdb_schema` 的 v50 记账）据此决定要不要写 `schema_migrations.version=50`。
    没清干净就不写 → `MAX(version)` 停在 49 → 快速启动不跳过 → 下次启动自动重试。

    返回值给测试/CLI 用：
    ``{"present_before": [...], "dropped": [...], "failed": {...}, "remaining": [...], "complete": bool}``
    """
    dropped: list[str] = []
    failed: dict[str, str] = {}
    catalog_readable = True
    try:
        present = {str(row["index_name"]) for row in store.read_query("SELECT index_name FROM duckdb_indexes()")}
    except Exception as error:  # noqa: BLE001 - 读不出清单就不能声称"清干净了"
        present = set()
        catalog_readable = False
        failed["<duckdb_indexes()>"] = f"{type(error).__name__}: {error}"
        logger.warning("v50: 读不出二级索引清单（不写迁移记账，下次启动重试）: %s", error)
    for name in DROPPED_SECONDARY_INDEXES:
        if name not in present:
            continue
        try:
            # 复用 DuckDBStore 的唯一标识符校验（拼进 SQL 的值不允许绕过）
            safe_name = store._assert_simple_identifier(name)
            with store.transaction() as connection:
                connection.execute(f"DROP INDEX IF EXISTS {safe_name}")
            dropped.append(name)
        except Exception as error:  # noqa: BLE001 - 索引清理失败不得阻塞启动
            failed[name] = f"{type(error).__name__}: {error}"
            logger.warning("v50: DROP INDEX %s 失败（忽略，不阻塞启动）: %s", name, error)
    remaining = sorted(_secondary_index_names(store) & set(DROPPED_SECONDARY_INDEXES))
    if dropped:
        logger.info("v50: 已删除 %d 个无用二级索引（剩余待删 %d）", len(dropped), len(remaining))
    return {
        "present_before": sorted(present & set(DROPPED_SECONDARY_INDEXES)),
        "dropped": dropped,
        "failed": failed,
        "remaining": remaining,
        "complete": catalog_readable and not failed and not remaining,
    }


def _secondary_index_names(store: DuckDBStore) -> set[str]:
    """当前库里**全部二级索引**名（PRIMARY KEY 的 ART 不在 `duckdb_indexes()` 里）。"""
    try:
        rows = store.read_query("SELECT index_name FROM duckdb_indexes()")
    except Exception:  # noqa: BLE001 - 读不到就当没有，交给调用方幂等重试
        return set()
    return {str(row["index_name"]) for row in rows}


def init_duckdb_schema(store: DuckDBStore) -> None:
    """初始化 DuckDB 分析库 schema"""
    logger.info("初始化 DuckDB schema...")
    store.execute_script(DUCKDB_SCHEMA_V1)
    # 迁移版本表必须先于 v12 探测存在，才能判断 v12 是否已执行。
    with store.transaction() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                description VARCHAR NOT NULL,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    # v12 迁移（2026-08-25）：funding_events 撤销复合主键
    # 东财 F10 把一次增发按发行对象拆成多条同 list_date 记录，旧主键
    # (stock_code, event_type, list_date) 会丢失同日期多批次数据。
    # 表为本次数据补全新引入、未发布，直接 DROP 重建（无用户数据可保留）。
    # 红队：DROP 重建只在 schema_migrations.version=12 未执行时进行，
    # 不能每次启动都检查/尝试 DROP（否则已重建表会在版本记录后再次被清）。
    try:
        v12_applied = bool(store.read_query(
            "SELECT 1 FROM schema_migrations WHERE version = 12"
        ))
    except Exception as error:  # noqa: BLE001
        logger.warning("funding_events v12 迁移版本检查失败(非致命): %s", error)
        v12_applied = True  # 无法确认时拒绝 DROP，避免误删已重建数据
    if not v12_applied:
        try:
            has_pk = store.read_query(
                """SELECT 1 FROM duckdb_constraints()
                   WHERE table_name = 'funding_events' AND constraint_type = 'PRIMARY KEY'"""
            )
            if has_pk:
                with store.transaction() as conn:
                    conn.execute("DROP TABLE IF EXISTS funding_events")
                store.execute_script(DUCKDB_SCHEMA_V1)
                logger.info("funding_events 主键约束已撤销并重建（v12 迁移）")
        except Exception as error:  # noqa: BLE001
            logger.warning("funding_events v12 迁移检查失败(非致命): %s", error)
    with store.transaction() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                description VARCHAR NOT NULL,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            "ALTER TABLE price_daily_qfq ADD COLUMN IF NOT EXISTS turnover_rate DOUBLE"
        )
        connection.execute(
            "ALTER TABLE indicator_snapshot ADD COLUMN IF NOT EXISTS calculated_at TIMESTAMP"
        )
        connection.execute(
            "ALTER TABLE indicator_snapshot ADD COLUMN IF NOT EXISTS data_version VARCHAR"
        )
        for column in (
            "avg_volume DOUBLE",
            "period_return DOUBLE",
            "annualized_volatility DOUBLE",
            "max_drawdown DOUBLE",
            "deducted_profit_cagr3 DOUBLE",
            "deducted_profit_cagr5 DOUBLE",
        ):
            connection.execute(f"ALTER TABLE indicator_snapshot ADD COLUMN IF NOT EXISTS {column}")
        for column in (
            "effective_date DATE",
            "data_version VARCHAR",
            "formula VARCHAR",
        ):
            connection.execute(f"ALTER TABLE source_audit ADD COLUMN IF NOT EXISTS {column}")
        try:
            connection.execute("ALTER TABLE stock_meta ALTER COLUMN is_st DROP DEFAULT")
        except Exception:
            logger.debug("stock_meta.is_st DROP DEFAULT skipped (may already be applied)")
        try:
            connection.execute("ALTER TABLE stock_meta ALTER COLUMN is_suspended DROP DEFAULT")
        except Exception:
            logger.debug("stock_meta.is_suspended DROP DEFAULT skipped (may already be applied)")
        connection.execute(
            "ALTER TABLE stock_meta ADD COLUMN IF NOT EXISTS total_shares BIGINT"
        )
        connection.execute(
            "ALTER TABLE stock_meta ADD COLUMN IF NOT EXISTS circ_shares BIGINT"
        )
        connection.execute(
            "ALTER TABLE stock_meta ADD COLUMN IF NOT EXISTS is_listed BOOLEAN"
        )
        connection.execute(
            "ALTER TABLE stock_meta ADD COLUMN IF NOT EXISTS csrc_l1 VARCHAR"
        )
        connection.execute(
            "ALTER TABLE stock_meta ADD COLUMN IF NOT EXISTS csrc_l2 VARCHAR"
        )
        for column in (
            "core_tier1_capital_adequacy_ratio DOUBLE",
            "tier1_capital_adequacy_ratio DOUBLE",
            "capital_adequacy_ratio DOUBLE",
            "non_performing_loan_ratio DOUBLE",
            "provision_coverage_ratio DOUBLE",
            "risk_coverage_ratio DOUBLE",
        ):
            connection.execute(f"ALTER TABLE balance_sheet ADD COLUMN IF NOT EXISTS {column}")
        connection.execute("UPDATE stock_meta SET is_listed = TRUE WHERE is_listed IS NULL")
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (2, 'QFQ turnover_rate and nullable stock status')
            ON CONFLICT (version) DO NOTHING
            """
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (3, 'Indicator calculation timestamp and data version')
            ON CONFLICT (version) DO NOTHING
            """
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (4, 'Add total_shares and circ_shares to stock_meta')
            ON CONFLICT (version) DO NOTHING
            """
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (5, 'Track whether a stock is present in the current listed universe')
            ON CONFLICT (version) DO NOTHING
            """
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (6, 'Financial-sector regulatory screening fields')
            ON CONFLICT (version) DO NOTHING
            """
        )
        connection.execute(
            "ALTER TABLE raw_response_archive ADD COLUMN IF NOT EXISTS integrity_verified BOOLEAN DEFAULT FALSE"
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (7, 'Pre-computed archive integrity flag to avoid full-payload re-hashing')
            ON CONFLICT (version) DO NOTHING
            """
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (8, 'Independent low-frequency business overview tables')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v9: 财政部国债收益率曲线 + 快照股息率利差列（P3，依据 S1）
        for column in (
            "ttm_dividend_yield DOUBLE",
            "div_yield_spread_0p25y DOUBLE",
            "div_yield_spread_0p5y DOUBLE",
            "div_yield_spread_1y DOUBLE",
            "div_yield_spread_2y DOUBLE",
            "div_yield_spread_3y DOUBLE",
            "div_yield_spread_5y DOUBLE",
            "div_yield_spread_7y DOUBLE",
            "div_yield_spread_10y DOUBLE",
            "div_yield_spread_30y DOUBLE",
        ):
            connection.execute(
                f"ALTER TABLE indicator_snapshot ADD COLUMN IF NOT EXISTS {column}"
            )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (9, 'Treasury yield curve domain and dividend yield spread columns')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v10: 历史总股本链 + 历史研究统计域（P4，依据 S1）
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (10, 'Share capital history chain and research statistics domain')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v11: 融资事件域 + 指数估值域（数据补全 2026-08-25，依据 S4）
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (11, 'Funding events and index valuation domains')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v12: funding_events 撤销复合主键（东财 F10 同 list_date 多批次，见上方迁移）
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (12, 'Drop funding_events composite primary key')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v13: 分红融资比数据前置（2026-08-25）
        connection.execute(
            "ALTER TABLE indicator_snapshot ADD COLUMN IF NOT EXISTS cumulative_dividend_amount DOUBLE"
        )
        connection.execute(
            "ALTER TABLE indicator_snapshot ADD COLUMN IF NOT EXISTS cumulative_financing_amount DOUBLE"
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (13, 'Dividend financing ratio snapshot inputs')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v14: 回购/注销事件域（2026-08-26，广义分红数据补充）
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (14, 'Buyback events domain')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v15: 分红融资比百分数快照列（2026-08-26）
        connection.execute(
            "ALTER TABLE indicator_snapshot ADD COLUMN IF NOT EXISTS dividend_financing_ratio_pct DOUBLE"
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (15, 'Dividend financing ratio percent column')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v16: 原始响应归档冷热分层（2026-09-01）。
        # 生产库 raw_response_archive 已积累 26GB+ BLOB；该表任何新行提交
        # 都会让 DuckDB 在提交阶段扫描整表做主键校验（实测单行提交峰值
        # 24GB / 约 134s）。把既有归档改名为 history 后，新建一个小而空的
        # active 表承接新写入，并通过 raw_response_archive_all 视图合并读取。
        # 迁移只改 catalog 元数据，不复制 BLOB。
        history_exists = connection.execute(
            "SELECT 1 FROM duckdb_tables() WHERE table_name = 'raw_response_archive_history'"
        ).fetchone()
        active_exists = connection.execute(
            "SELECT 1 FROM duckdb_tables() WHERE table_name = 'raw_response_archive'"
        ).fetchone()
        if history_exists is None and active_exists is not None:
            connection.execute(
                "ALTER TABLE raw_response_archive RENAME TO raw_response_archive_history"
            )
        if history_exists is None:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS raw_response_archive_history (
                    raw_response_hash VARCHAR PRIMARY KEY,
                    source            VARCHAR NOT NULL,
                    fetch_time        TIMESTAMP NOT NULL,
                    payload           BLOB,
                    api_version       VARCHAR,
                    integrity_verified BOOLEAN DEFAULT FALSE,
                    created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS raw_response_archive (
                raw_response_hash VARCHAR PRIMARY KEY,
                source            VARCHAR NOT NULL,
                fetch_time        TIMESTAMP NOT NULL,
                payload           BLOB,
                api_version       VARCHAR,
                integrity_verified BOOLEAN DEFAULT FALSE,
                created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            CREATE OR REPLACE VIEW raw_response_archive_all AS
            SELECT raw_response_hash, source, fetch_time, payload, api_version,
                   integrity_verified, created_at, 'history' AS storage
            FROM raw_response_archive_history
            UNION ALL
            SELECT raw_response_hash, source, fetch_time, payload, api_version,
                   integrity_verified, created_at, 'active' AS storage
            FROM raw_response_archive
            """
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (16, 'Split raw response archive into hot active and cold history tables')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v17: lineage 物化 hash 集合 + 归档分区登记表。
        # - valid_hash 让 4200 万行 source_audit 只连接小表，不在冷核对
        #   中触碰 26GB BLOB 视图；
        # - partitions 登记所有 raw_response_archive_* 表，轮转时用它重建
        #   合并视图；当前 active 行 closed_at 为 NULL。
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS raw_response_archive_valid_hash (
                raw_response_hash VARCHAR PRIMARY KEY
            )
            """
        )
        connection.execute(
            """
            INSERT INTO raw_response_archive_valid_hash
            SELECT raw_response_hash FROM raw_response_archive_all
            WHERE payload IS NOT NULL AND OCTET_LENGTH(payload) > 0
            ON CONFLICT DO NOTHING
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS raw_response_archive_partitions (
                partition_table VARCHAR PRIMARY KEY,
                created_at TIMESTAMP NOT NULL,
                closed_at TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            INSERT INTO raw_response_archive_partitions
                (partition_table, created_at, closed_at)
            SELECT 'raw_response_archive_history',
                   COALESCE(MIN(created_at), CURRENT_TIMESTAMP),
                   COALESCE(MAX(created_at), CURRENT_TIMESTAMP)
            FROM raw_response_archive_history
            ON CONFLICT DO NOTHING
            """
        )
        connection.execute(
            """
            INSERT INTO raw_response_archive_partitions
                (partition_table, created_at, closed_at)
            SELECT 'raw_response_archive', CURRENT_TIMESTAMP, NULL
            ON CONFLICT DO NOTHING
            """
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (17, 'Materialized valid archive hash set for lineage checks')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v18: 分区登记表增加行数/字节统计，避免每次归档写入都扫描 BLOB
        # 计算 SUM(OCTET_LENGTH(payload))（2026-09-01 价格更新复现：该扫描
        # 把价格流水线拖慢到约 20 只/分）。
        connection.execute(
            "ALTER TABLE raw_response_archive_partitions "
            "ADD COLUMN IF NOT EXISTS row_count BIGINT DEFAULT 0"
        )
        connection.execute(
            "ALTER TABLE raw_response_archive_partitions "
            "ADD COLUMN IF NOT EXISTS estimated_bytes BIGINT DEFAULT 0"
        )
        connection.execute(
            """
            UPDATE raw_response_archive_partitions p
            SET row_count = a.c, estimated_bytes = a.b
            FROM (
                SELECT COUNT(*) AS c, COALESCE(SUM(OCTET_LENGTH(payload)), 0) AS b
                FROM raw_response_archive
            ) a
            WHERE p.partition_table = 'raw_response_archive'
            """
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (18, 'Track raw archive partition row/byte counters')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v19: source_audit 冷热分离（2026-09-03）。
        # source_audit 保留近期热审计行；老审计行由维护命令按 report_date
        # 批量迁入 source_audit_archive。日常 readiness/lineage 只扫描热表，
        # 排查历史问题时通过 source_audit_all 视图查询热+冷。
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS source_audit_archive (
                id                BIGINT PRIMARY KEY,
                stock_code        VARCHAR NOT NULL,
                field_name        VARCHAR NOT NULL,
                report_date       DATE,
                value             DOUBLE,
                source            VARCHAR NOT NULL,
                fetch_batch_id    VARCHAR NOT NULL,
                fetch_time        TIMESTAMP NOT NULL,
                raw_response_hash VARCHAR NOT NULL,
                confidence        VARCHAR NOT NULL,
                reason_code       VARCHAR,
                api_version       VARCHAR,
                is_override       BOOLEAN DEFAULT FALSE,
                override_id       BIGINT,
                created_at        TIMESTAMP,
                effective_date    DATE,
                data_version      VARCHAR,
                formula           VARCHAR,
                archived_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            CREATE OR REPLACE VIEW source_audit_all AS
            SELECT id, stock_code, field_name, report_date, value, source,
                   fetch_batch_id, fetch_time, raw_response_hash, confidence,
                   reason_code, api_version, is_override, override_id, created_at,
                   effective_date, data_version, formula
            FROM source_audit
            UNION ALL
            SELECT id, stock_code, field_name, report_date, value, source,
                   fetch_batch_id, fetch_time, raw_response_hash, confidence,
                   reason_code, api_version, is_override, override_id, created_at,
                   effective_date, data_version, formula
            FROM source_audit_archive
            """
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (19, 'Split source audit into hot and archive tables')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v20: 港股分红域（2026-09-04，总市场分红融资比的数据前置）。
        # 表 DDL 在 DUCKDB_SCHEMA_V1 中，这里补齐索引与迁移记录。
        # 域纪律：独立于 A 股 readiness；写路径走
        # app/core/hk_dividends.py + 单写者锁，不进入指标快照公式。
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (20, 'Hong Kong dividend events for A+H dual-listed stocks')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v21: 指数估值域扩展（2026-09-05，多指数 ERP 与 ETF 轮动分位的地基）。
        # 新增 pe_metric（口径披露）与 extra（JSON 附加字段）；旧行保持 NULL，
        # 语义不变（legulegu 行即 TTM、csindex 行即 市盈率1=TTM）。
        connection.execute(
            "ALTER TABLE index_valuation ADD COLUMN IF NOT EXISTS pe_metric VARCHAR"
        )
        connection.execute(
            "ALTER TABLE index_valuation ADD COLUMN IF NOT EXISTS extra VARCHAR"
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (21, 'Index valuation multi-index extension: pe_metric and extra columns')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v22: ETF 日线行情域（2026-09-05，同花顺官方 Financial-API）。
        # 表 DDL 在 DUCKDB_SCHEMA_V1；此处补索引与迁移记录。
        # 域纪律：独立于 A 股 readiness；失败不阻断主链。
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (22, 'ETF daily quotes for rotation strategy')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v23: etf_daily 增加同花顺跟踪指数 PE-TTM 五年分位列（2026-09-05）。
        connection.execute(
            "ALTER TABLE etf_daily ADD COLUMN IF NOT EXISTS "
            "track_pe_ttm_five_year_percentile DOUBLE"
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (23, 'ETF tracking-index PE-TTM five-year percentile column')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v24: CSMAR C17 数据层两域（2026-09-19，Phase B）。
        # ① cash_flow_indirect —— 间接法现金流量表 29 科目（FS_Comscfi）。
        #    为自由现金流族、杠杆（EBITDA/EBIT）、折旧摊销类指标提供输入；
        #    此前本项目只有直接法，导致 FCF 无法编制。
        # ② financial_report_dates —— 年报公布日（FAR_Finidx.Annodt，76,262 条）。
        #    支撑「当时可见」口径，解除 PRD §8.1「不用于回测」的标注限制。
        # 两表 DDL 在 DUCKDB_SCHEMA_V1 中，这里补齐索引与迁移记录。
        # 域纪律：均为独立低频域，不进入 A 股 readiness 门禁；写路径走
        # scripts/import_csmar_phase_b.py + 单写者锁。
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (24, 'CSMAR C17: indirect cash flow statement + annual report publish dates')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v25: CSMAR C17 Phase B 指标层（2026-09-19）。
        # ① cash_flow_activity —— 直接法现金流量表的投资/筹资活动科目
        #    （为自由现金流提供资本支出输入，并提供分红总额与融资流水的核验源）；
        # ② indicator_ext —— 本项目此前完全缺失的三族指标：
        #    周转率族（CSMAR FI_T4，green 可自算）、杠杆族（FI_T7）、
        #    自由现金流族（FI_T6，yellow：公式透明但口径需自行定义）。
        # 两表 DDL 在 DUCKDB_SCHEMA_V1 中，这里补齐索引与迁移记录。
        # 域纪律：独立低频域，不进入 indicator_snapshot 主链与 readiness 门禁。
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (25, 'CSMAR C17: investing/financing cash flow + extended indicators (turnover/leverage/FCF)')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v26: indicator_ext 扩展第二批（2026-09-19，"榨干数据包" R6）。
        # 新增三族**可由本项目自算**的指标（不依赖 CSMAR，因此当期为最新）：
        #   ① 每股族：每股净资产/每股营业收入/每股经营现金流/每股留存收益
        #      —— 分母用 share_capital_history 的**当时股数**（effective_date<=报告期），
        #      不得用 stock_meta.total_shares（那是当前股本，会造成历史口径错误，
        #      参见 ops-knowledge-base D23）。
        #   ② 费用率族：销售/管理/研发/财务费用率
        #   ③ 结构族：流动资产占比、固定资产占比、权益乘数
        for column, kind in (
            ("bps", "DOUBLE"),
            ("revenue_per_share", "DOUBLE"),
            ("ocf_per_share", "DOUBLE"),
            ("retained_earnings_per_share", "DOUBLE"),
            ("selling_expense_ratio", "DOUBLE"),
            ("admin_expense_ratio", "DOUBLE"),
            ("rd_expense_ratio", "DOUBLE"),
            ("finance_expense_ratio", "DOUBLE"),
            ("current_asset_ratio", "DOUBLE"),
            ("fixed_asset_ratio", "DOUBLE"),
            ("equity_multiplier", "DOUBLE"),
        ):
            connection.execute(f"ALTER TABLE indicator_ext ADD COLUMN IF NOT EXISTS {column} {kind}")
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (26, 'indicator_ext: per-share / expense-ratio / structure families')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v27: 资产负债表补充域 + 大股东占款（2026-09-19）。
        # balance_sheet_ext 承载主链未映射的「其他应付款 / 一年内到期非流动负债 /
        # 其他应收款合计」；indicator_ext 新增 shareholder_occupation。
        # 表 DDL 在 DUCKDB_SCHEMA_V1 中，这里补索引与迁移记录。
        connection.execute(
            "ALTER TABLE indicator_ext ADD COLUMN IF NOT EXISTS shareholder_occupation DOUBLE"
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (27, 'balance_sheet_ext + shareholder occupation (governance red flag)')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v28: 员工人数历史域 + 人效指标（2026-09-19）。
        # company_employee_history 承载逐年员工数；indicator_ext 新增
        # employee_count / revenue_per_employee / profit_per_employee。
        for column in ("employee_count", "revenue_per_employee", "profit_per_employee"):
            connection.execute(
                f"ALTER TABLE indicator_ext ADD COLUMN IF NOT EXISTS {column} DOUBLE"
            )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (28, 'employee headcount history + per-employee productivity')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v29: 金融行业专用科目域（2026-09-19）。
        # 78 只金融股的行业专用科目；**不进筛选界面**（只对该行业成立，
        # 放进全市场字段表会制造「98% 股票无数据」的伪条件）。
        # 2026-11-15：本表**不是静态冷库表** —— 2025Q2+ 由 supplement.FINANCIAL_SECTOR
        # 补采（source='eastmoney_f10'）持续写入，物理表与索引必须留在主库。
        # 冷库表（csmar_per_share_history / csmar_disclosure_metrics）的索引/列迁移
        # 语句已删除：它们已转为 read_parquet 视图，CREATE INDEX / ALTER TABLE
        # 打在视图上会抛错（清单见 config/cold_archive.yaml）。
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (29, 'financial sector specific line items (banks/insurers/securities)')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v30: 报告期市值与估值衍生指标（2026-09-19）。
        # 解除 ops-knowledge-base D23「历史市值用当前股本」的阻塞：
        # 本域用【报告期当日原始收盘价 × 报告期时点股本】自算市值，而不是
        # stock_meta.total_shares。据此派生：
        #   tobin_q          托宾Q = (股权市值 + 总负债) / 总资产（CSMAR 市值A 口径）
        #   book_to_market   账面市值比 = 归母权益 / 股权市值
        #   ev_ebitda        企业价值倍数 = (股权市值 + 有息负债 − 货币资金) / EBITDA
        # **注意**：本域只服务于 indicator_ext；主链 indicator_snapshot 的历史市值
        # 仍受 D23 影响，未在本轮修复（需另立专项并评估对已发布研究结论的影响）。
        for column in ("report_date_close", "market_cap_at_report",
                       "tobin_q", "book_to_market", "ev_ebitda"):
            connection.execute(
                f"ALTER TABLE indicator_ext ADD COLUMN IF NOT EXISTS {column} DOUBLE"
            )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (30, 'point-in-time market cap + tobin Q / book-to-market / EV-EBITDA')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v31: CSMAR 每股指标历史域（2026-09-19）—— 自算每股族的交叉核验源。

        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (31, 'CSMAR per-share indicator history (cross-check source)')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v32: 修正「每股净资产」口径并补齐「归属母公司每股净资产」（2026-09-19）。
        # 交叉核验（scripts/import_per_share_history.py）发现：本项目的 bps 名为
        # 「每股净资产」却用了**归母权益**，与 CSMAR F091001A（股东权益合计口径）
        # 一致率仅 25%。改用股东权益合计后一致率 95.03%（1% 容差 96.67%）。
        # 两个概念都合法，故各自成列：
        #   bps        每股净资产         = 股东权益合计 / 股数（CSMAR F091001A）
        #   bps_parent 归属母公司每股净资产 = 归母权益   / 股数（CSMAR F091701A，95.04%）
        connection.execute(
            "ALTER TABLE indicator_ext ADD COLUMN IF NOT EXISTS bps_parent DOUBLE"
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (32, 'fix bps caliber (total equity) + add parent BPS')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v33: CSMAR 披露指标域 + 风险治理因子域（2026-09-19，"榨干" R12）。

        # csmar_risk_factors 已迁冷库（2026-11-15），索引不再在主库创建。
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (33, 'CSMAR disclosure metrics (official weighted ROE) + risk/governance factors')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v34: CSMAR 剩余指标表全量导入（2026-09-19，{n} 张表 / {c} 列）。


        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (34, 'CSMAR remaining indicator tables (full import)')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v35: CSMAR 三表剩余科目 + 金融专用科目全量（2026-09-19）。


        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (35, 'CSMAR statement remaining items + full financial sector items')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v36: AIQ 年度宽表 + 会计恒等式锚点（2026-09-19，"榨干"收尾）。
        # 注：csmar_aiq_annual 已于 v37 清理（54 列全部与 FI_T* 重叠），
        # 表与 DDL 均已移除，此处不再建索引。
        # 锚点列的 ALTER 已删除：csmar_balance_items 已转 read_parquet 视图，
        # ALTER TABLE 打在视图上会抛错（迁移只用 INSERT schema_migrations 记账）。
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (36, 'CSMAR AIQ annual wide table + accounting identity anchor')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v37: 把 CSMAR 里**有价值且可自算**的新概念落地为当期可用指标（2026-09-19）。
        # 依据用户要求「有价值的要利用要上界面，没价值的不进库」：
        # 不导入 CSMAR 的过期数值，而是**用它的公式在本项目数据上自算**，
        # 从而覆盖最新报告期、可直接进筛选界面。
        #   现金比率 / 保守速动比率 / 产权比率 / 有形净值债务率 / 经营现金流对负债 /
        #   EBITDA对负债 / 营业收入现金含量 / 营业利润现金净含量 / 应计项目 /
        #   每股有形资产 / 每股负债 / 每股资本公积
        for column, kind in (
            ("cash_ratio", "DOUBLE"),
            ("conservative_quick_ratio", "DOUBLE"),
            ("debt_to_equity", "DOUBLE"),
            ("tangible_net_debt_ratio", "DOUBLE"),
            ("ocf_to_liabilities", "DOUBLE"),
            ("ebitda_to_liabilities", "DOUBLE"),
            ("cash_content_of_revenue", "DOUBLE"),
            ("ocf_to_operating_profit", "DOUBLE"),
            ("accruals", "DOUBLE"),
            ("tangible_asset_per_share", "DOUBLE"),
            ("liability_per_share", "DOUBLE"),
            ("capital_reserve_per_share", "DOUBLE"),
        ):
            connection.execute(
                f"ALTER TABLE indicator_ext ADD COLUMN IF NOT EXISTS {column} {kind}"
            )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (37, 'CSMAR-derived self-computed indicators (solvency/cash-quality/per-share)')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v38: 把「入库了但没产出任何指标」的四份事件数据落地为可筛选指标（2026-09-20）。
        # 系统性审查发现 funding_events / buyback_events / xdxr / business_breakdown
        # 合计约 103 万行「在库、进包，但零派生指标」—— 与归档域零引用同类问题。
        #   dilution_3y           近 3 年融资发行股数 / 时点总股本（真实稀释，不含送转）
        #   buyback_ratio_3y      近 3 年回购股数 / 时点总股本
        #   bonus_share_ratio_3y  近 3 年送转比例合计（纯股本拆细，非价值创造）
        #   top_segment_share     最新报告期最大业务收入占比（业务集中度）
        for column, kind in (
            ("dilution_3y", "DOUBLE"),
            ("buyback_ratio_3y", "DOUBLE"),
            ("bonus_share_ratio_3y", "DOUBLE"),
            ("top_segment_share", "DOUBLE"),
        ):
            connection.execute(
                f"ALTER TABLE indicator_ext ADD COLUMN IF NOT EXISTS {column} {kind}"
            )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (38, 'event-driven indicators (dilution / buyback / bonus / segment concentration)')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v39（2026-11-14, 依据 S6）：空值原因表 + 字段覆盖率历史表。
        # 只建表、不加列，迁移本身零风险；版本号必须与 DUCKDB_SCHEMA_VERSION 同步，
        # 否则 skip_if_current 快速路径会永久判"未到最新"而每次启动都跑全量 DDL
        # （test_redteam_2026_08_13_fixes 的两个用例就是钉这条契约的）。
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (39, 'indicator_null_reason + field_coverage_history (asset health)')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v40（2026-11-14, 依据 S7）：行业变更历史 / 港股日行情 / 汇率 / 报告元数据。
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (40, 'industry_history + hk_price_daily + fx_rate_daily + report_metadata')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v41（v41, 依据 S8 §2.7 J12）：把 `build_ah_snapshot()` 算好的
        # 「H 股市值」落到 `ah_market_snapshot`（只建表、不加列、不动
        # indicator_snapshot）。写入路径是 scripts/refresh_ah_market_snapshot.py，
        # 读取路径是 GET /api/stock/{code}/ah-metrics。
        # 版本号必须与 DUCKDB_SCHEMA_VERSION 同步：只建表不记账会让
        # skip_if_current 快速路径认为"未到最新"而每次启动都跑全量 DDL
        # （test_redteam_2026_08_13_fixes 的两个用例钉这条契约）。
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (41, 'ah_market_snapshot (A+H H-share market cap outlet)')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v42（2026-11-16, 依据 S11）：ROCE 域。新增 roce_history 年度序列表
        # （上面 DDL 已建；此处只补 indicator_snapshot 的五列）并记账。
        # 五列全部可空：历史不足、金融股无流动/非流动划分、分母非正时保持 NULL，
        # 语义见 app/core/indicators/roce.py。
        for _col, _type in (
            ("roce_latest", "DOUBLE"),
            ("roce_5y_median", "DOUBLE"),
            ("roce_5y_years", "INTEGER"),
            ("roce_10y_median", "DOUBLE"),
            ("roce_10y_years", "INTEGER"),
        ):
            connection.execute(
                f"ALTER TABLE indicator_snapshot ADD COLUMN IF NOT EXISTS {_col} {_type}"
            )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (42, 'ROCE domain: roce_history + indicator_snapshot roce_* columns')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v43（2026-11-16, 依据 S12 §9.2 P0-4）：同比双口径。
        # `_calc_growth()` 改按 TTM 口径写 `*_yoy`（与详情页 metric-history 同源），
        # 旧的"最新两个年报"口径另存 `*_yoy_fy`。存量行由
        # `scripts/backfill_yoy_calibers.py` 一次性回填（本迁移只建列，不猜值）。
        # 版本号必须与 DUCKDB_SCHEMA_VERSION 同步（skip_if_current 快速路径据此判定）。
        for _col in (
            "revenue_yoy_fy", "net_profit_yoy_fy", "deducted_profit_yoy_fy",
        ):
            connection.execute(
                f"ALTER TABLE indicator_snapshot ADD COLUMN IF NOT EXISTS {_col} DOUBLE"
            )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (43, 'YoY dual caliber: indicator_snapshot *_yoy_fy columns (TTM vs annual)')
            ON CONFLICT (version) DO NOTHING
            """
        )

        # v44（2026-11-17, 依据 S12 P0-6）：保险股「保险合同负债」原先被误映射进
        # 通用科目 `contract_liabilities`（5 只险企占全市场合同负债 42%–68%）。
        # 守卫已禁止再写入通用列，这里给金融专用表补一个正确的落点；
        # `supplement.py` 每轮查 information_schema，列一存在就自动启用映射。
        # 本列同时已在 DUCKDB_SCHEMA_V1 的 financial_sector_items DDL 中声明：
        # schema 只能有一个声明面，单独使用 V1 的路径（测试/重建）也必须建出该列。
        connection.execute(
            "ALTER TABLE financial_sector_items "
            "ADD COLUMN IF NOT EXISTS insurance_contract_liability DOUBLE"
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (44, 'financial_sector_items.insurance_contract_liability (P0-6 outlet)')
            ON CONFLICT (version) DO NOTHING
            """
        )

        # v45（2026-11-16, 依据 S13）：ROCE 筛选标志。
        # 把用户定稿的三条筛选固化成快照列，避免每次筛选都要手写三段条件：
        #   非金融（sw_level1 不含银行/非银金融）+ 总市值 >= 100 亿 + 有效 ROCE 年数 >= 5。
        # （年数门槛最初定 8，v46 按用户裁定降到 5；判据的唯一真源是
        #   `app/core/indicators/roce.py::ELIGIBLE_MIN_YEARS`。）
        # 只加列不猜值：`vd data compute-roce` 会在同一事务里回填。
        connection.execute(
            "ALTER TABLE indicator_snapshot ADD COLUMN IF NOT EXISTS roce_eligible BOOLEAN"
        )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (45, 'ROCE eligibility flag: indicator_snapshot.roce_eligible')
            ON CONFLICT (version) DO NOTHING
            """
        )

        # v46（2026-11-16, 依据 S14）：ROCE 增加 20 年窗口。
        # 用户裁定：①门槛下限 8→5 年 ②可选 5/10/20 年窗口 ③**窗口必须拿满 N 年才出值**，
        # 不足 N 年时该窗口为 NULL（不再让 7 年数据冒充"10 年中位"）。
        for _col, _type in (
            ("roce_20y_median", "DOUBLE"),
            ("roce_20y_years", "INTEGER"),
        ):
            connection.execute(
                f"ALTER TABLE indicator_snapshot ADD COLUMN IF NOT EXISTS {_col} {_type}"
            )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (46, 'ROCE 20y window + strict N-year medians')
            ON CONFLICT (version) DO NOTHING
            """
        )

        # v47（2026-11-18, 依据 S15 §7 前置 3 / §3.1 #27「ROCE 持久性」）：
        # #27 的全部内容就是这两列——`roce_10y_min`（地板）与 `roce_10y_cv`（稳定性）。
        # 之前 131 说「零新增成本，只需加两个聚合列」，实测这两列**库里根本不存在**
        # （indicator_snapshot 只有 latest/5y/10y/20y 的 median+years 与 eligible），
        # 所以必须先建列再谈指标。
        # 两列都必须同时进 `roce.SNAPSHOT_DERIVED_COLUMNS` 与 `SNAPSHOT_UPDATE_SQL`，
        # 否则快照 DELETE+INSERT 重发会把它们静默清成 NULL（依据 S12 K5 重演）。
        # 只加列不猜值：`vd data compute-roce` 会在同一事务里回填。
        for _col, _type in (
            ("roce_10y_min", "DOUBLE"),
            ("roce_10y_cv", "DOUBLE"),
        ):
            connection.execute(
                f"ALTER TABLE indicator_snapshot ADD COLUMN IF NOT EXISTS {_col} {_type}"
            )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (47, 'ROCE persistence: indicator_snapshot.roce_10y_min / roce_10y_cv')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v48（2026-11-18, 依据 S15 §2.2 / §11.3）：
        # ① balance_sheet 补 7 个可免费获取的科目列（第 8/9 项 restricted_cash、
        #    inventory_provision 实测只存在于附注，东财 319 列与新浪 147 列都拿不到，故不建列）；
        # ② 新增 4 个低频域：macro_series（GDP/CPI）、bond_yield_curve（中债 3 条曲线）、
        #    stock_beta（价格自建）、analyst_forecast_snapshot（一致预期**只能从今天开始打点**）。
        # 依据：.planning/2026-11-18-indicator-feasibility-audit/out/source_probe.md
        for _col, _type in (
            ("fixed_assets_gross", "DOUBLE"),
            ("accumulated_depreciation", "DOUBLE"),
            ("other_current_assets", "DOUBLE"),
            ("receivables_financing", "DOUBLE"),
            ("long_term_payables", "DOUBLE"),
            ("investment_property", "DOUBLE"),
            ("development_expenditure", "DOUBLE"),
        ):
            connection.execute(
                f"ALTER TABLE balance_sheet ADD COLUMN IF NOT EXISTS {_col} {_type}"
            )
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (48, 'balance sheet补充科目(7) + 宏观/债券曲线/beta/一致预期快照四域')
            ON CONFLICT (version) DO NOTHING
            """
        )
        # v49（2026-11-18, 依据 S15 §11.3）：
        # institution_holdings = 「机构持仓」数据域（8 类外部序列里唯一还能免费拿到的一类）。
        # 表体在上面已定义（init 幂等重跑），这里只写迁移记账行。
        # 一个 (股票 × 报告期 × 持有人类型) 一行；6 类持有人 × 1 报告期 = 全市场一次拿全。
        # 唯一实现 app/core/institution_holdings.py，CLI scripts/fetch_institution_holdings.py。
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (49, 'institution_holdings：机构持仓(股票×报告期×持有人类型，6 类持有人)')
            ON CONFLICT (version) DO NOTHING
            """
        )

    # v50（2026-11-21，依据 reports/151 逐索引实测）：删除全部二级索引。
    # **必须在上面那个 `with store.transaction()` 之外**：D2 的 FATAL 就是 DROP INDEX 与
    # CREATE INDEX 落在同一事务里触发的；这里只 DROP，且一条一个事务（见函数 docstring）。
    # 放在事务外的第二个理由：索引清理失败不能回滚/阻塞主 schema 迁移。
    result = drop_useless_secondary_indexes(store)
    v50_recorded = _record_v50_drop_migration(store, result)
    v51_recorded = _record_financial_versions_migration(store, v50_recorded=v50_recorded)
    v52_recorded = _record_history_layer_migration(store, v51_recorded=v51_recorded)
    v53_recorded = _record_market_history_migration(store, v52_recorded=v52_recorded)
    v54_recorded = _record_csmar_long_history_migration(store, v53_recorded=v53_recorded)
    _record_announcement_timeline_migration(store, v54_recorded=v54_recorded)
    logger.info("DuckDB schema 初始化完成")


#: v50 记账行的描述（唯一来源；测试按它核对「谁写的 50」）。
V50_DROP_DESCRIPTION = (
    "删除全部二级索引(列与真实查询形状不匹配:无 col=字面量;删后无真实查询变慢≥2x/最慢1.43倍)"
)


def _record_v50_drop_migration(store: DuckDBStore, result: dict[str, Any]) -> bool:
    """v50 记账：**只有真清干净了才写 50**，否则一行都不写，让下次启动重试。

    为什么不能无条件写（2026-11-21 独立审查缺陷 1）：`schema_migrations.max(version)`
    就是 `init_all_schema(skip_if_current=True)` 快速启动的唯一依据
    （`_schemas_at_current_version` 只比较 `MAX(version) == DUCKDB_SCHEMA_VERSION`）。
    记账一旦写成 50，之后**再也不跑 DDL** —— 于是「某次 DROP 失败」或「从 v49 备份恢复」
    留下的索引永远不会被再清一次，静静躺到下次踩同款 `DuckDBIndexInconsistencyError`
    FATAL。审查实测：把 30 个索引全建回来再跑一次完整启动 → 30 个全在。

    所以这里把记账变成**清理完成的证书**：
    * `result["complete"]` 为真（目录读得到 + 无 failed + 无 remaining）→ 写 50；
    * 否则**不写**，并且把已存在的 50 行**删掉**（防"早先写过 50、后来索引又回来了"
      把自己锁死）；依赖该清理证书的 51 记账也一并撤销，使 `MAX(version)` 停在 49 →
      下次启动必跑完整 init → 自动重试。

    其它迁移步（v12–v49）不受影响：它们都在自己的事务里，失败即回滚即不记账，
    语义本来就是"没成功就没有记录"，这里只是把 v50 这种**容错型**步骤对齐到同一条契约。

    Returns: 是否写成了 v50 记账。
    """
    healthy = bool(result.get("complete")) and not result.get("failed") and not result.get("remaining")
    with store.transaction() as connection:
        if not healthy:
            connection.execute("DELETE FROM schema_migrations WHERE version = 50")
            # v51（财务版本仓）依赖 v50 的清理证书：50 被撤销时 51 也必须撤销，
            # 否则 MAX(version) 会停在 51 把 v50 的「失败即重试」锁死。
            connection.execute("DELETE FROM schema_migrations WHERE version = 51")
            connection.execute("DELETE FROM schema_migrations WHERE version = 52")
            connection.execute("DELETE FROM schema_migrations WHERE version = 53")
            connection.execute("DELETE FROM schema_migrations WHERE version = 54")
            connection.execute("DELETE FROM schema_migrations WHERE version = 55")
        else:
            connection.execute(
                """
                INSERT INTO schema_migrations (version, description)
                VALUES (50, ?)
                ON CONFLICT (version) DO NOTHING
                """,
                [V50_DROP_DESCRIPTION],
            )
    if healthy:
        return True
    logger.warning(
        "v50: 索引未清干净（failed=%s, remaining=%d）→ **不写 v50 记账**，"
        "下次启动会重跑完整 init 并重试删除（跳过快速启动）",
        result.get("failed"),
        len(result.get("remaining") or []),
    )
    return False


#: v51 记账行的描述（唯一来源；测试按它核对「谁写的 51」）。
V51_FINANCIAL_VERSIONS_DESCRIPTION = (
    "字段级财务版本仓: financial_statement_version / financial_revision_event"
    "(保留三张最新值投影表; available_at 与 ingested_at 分离)"
)


def _record_financial_versions_migration(
    store: DuckDBStore, *, v50_recorded: bool
) -> bool:
    """v51 条件记账：**只有 v50 已记账（索引清理完成）才写 51**。

    v51 的两张表在 ``DUCKDB_SCHEMA_V1`` 里用 ``CREATE TABLE IF NOT EXISTS`` 幂等建出，
    所以即使这里不记账，表也在；但 `MAX(version)` 不能提前变成 51 —— 否则当 v50 的
    索引清理失败、50 被 `_record_v50_drop_migration` 删掉时，`MAX(version)` 仍会
    停在 51，`init_all_schema(skip_if_current=True)` 会认为已到最新而跳过重试，
    把 v50 的「未清干净必重试」保证破坏掉。

    因此：
    * ``v50_recorded`` 为真且 50 行确实存在 → 写 51（ON CONFLICT DO NOTHING）；
    * 否则删除 51 行（若存在），让 ``MAX(version) < 51``，下次启动重跑完整 init。

    Returns: 是否写成了 v51 记账。
    """
    if not v50_recorded:
        with store.transaction() as connection:
            connection.execute("DELETE FROM schema_migrations WHERE version = 51")
            connection.execute("DELETE FROM schema_migrations WHERE version = 54")
            connection.execute("DELETE FROM schema_migrations WHERE version = 55")
        logger.warning(
            "v51: v50 索引清理未完成 → **不写 v51 记账**，MAX(version) 保持 < 51，"
            "下次启动会重跑完整 init 并重试"
        )
        return False
    with store.transaction() as connection:
        record = connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 50"
        ).fetchone()
        if record is None:
            connection.execute("DELETE FROM schema_migrations WHERE version = 51")
            logger.warning("v51: v50 记账不存在 → 不写 v51 记账，下次启动重试")
            return False
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (51, ?)
            ON CONFLICT (version) DO NOTHING
            """,
            [V51_FINANCIAL_VERSIONS_DESCRIPTION],
        )
    return True


V52_HISTORY_LAYER_DESCRIPTION = (
    "历史回测数据层: security_lifecycle / security_price_history / industry_observation / "
    "benchmark_price_daily / index_membership / corporate_action_event / security_terminal_status"
)


def _record_history_layer_migration(store: DuckDBStore, *, v51_recorded: bool) -> bool:
    """v52 条件记账：只有 v51 已记账且存在时才写 52；否则撤销 52 让下次重跑。

    新表都在 ``DUCKDB_SCHEMA_V1`` 中幂等建出；记账只控制 ``MAX(version)`` 和
    ``skip_if_current`` 快速启动。沿用 v51 的清理链：v50 未清干净或 v51 未记账，
    就删除 52，防止 MAX(version) 提前停在 52 把重试锁死。
    """
    with store.transaction() as connection:
        v51_row = connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 51"
        ).fetchone()
        if not v51_recorded or v51_row is None:
            connection.execute("DELETE FROM schema_migrations WHERE version = 52")
            connection.execute("DELETE FROM schema_migrations WHERE version = 54")
            connection.execute("DELETE FROM schema_migrations WHERE version = 55")
            logger.warning("v52: v51 未记账 → 不写 v52，MAX(version) 保持 < 52，下次启动重试")
            return False
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (52, ?)
            ON CONFLICT (version) DO NOTHING
            """,
            [V52_HISTORY_LAYER_DESCRIPTION],
        )
    return True


V53_MARKET_HISTORY_DESCRIPTION = (
    "历史市场数据补充: financial_history_observation(AlphaPilot 2014–2026字段观测) + "
    "corporate_action_event combined overlay columns"
)


def _record_market_history_migration(store: DuckDBStore, *, v52_recorded: bool) -> bool:
    """v53 条件记账：只有 v52 已记账才写 53；否则撤销 53，防 MAX 提前锁死。"""
    with store.transaction() as connection:
        # 正式库 v52 已建表时补 overlay 的 10 列（新库在 DDL 里已含，IF NOT EXISTS 幂等）。
        for column, kind in (
            ("event_source", "VARCHAR"), ("alpha_match", "VARCHAR"),
            ("overlay_action", "VARCHAR"), ("alpha_D", "DOUBLE"),
            ("alpha_share", "DOUBLE"), ("alpha_numerator", "DOUBLE"),
            ("alpha_denominator", "DOUBLE"), ("alpha_announce_date", "TIMESTAMP"),
            ("alpha_pay_date", "TIMESTAMP"), ("alpha_announcement", "VARCHAR"),
        ):
            connection.execute(
                f"ALTER TABLE corporate_action_event ADD COLUMN IF NOT EXISTS {column} {kind}"
            )
        v52_row = connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 52"
        ).fetchone()
        if not v52_recorded or v52_row is None:
            connection.execute("DELETE FROM schema_migrations WHERE version = 53")
            connection.execute("DELETE FROM schema_migrations WHERE version = 54")
            connection.execute("DELETE FROM schema_migrations WHERE version = 55")
            logger.warning("v53: v52 未记账 → 不写 v53，MAX(version) 保持 < 53，下次启动重试")
            return False
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (53, ?)
            ON CONFLICT (version) DO NOTHING
            """,
            [V53_MARKET_HISTORY_DESCRIPTION],
        )
    return True


V54_CSMAR_LONG_HISTORY_DESCRIPTION = (
    "CSMAR 1990–2014 as-reported长历史: csmar_long_financial_observation / "
    "csmar_long_financial_version / csmar_long_main_comparison"
)


def _record_csmar_long_history_migration(
    store: DuckDBStore, *, v53_recorded: bool
) -> bool:
    """v54 条件记账：只有 v53 已记账且存在时才写 54；否则撤销 54 让下次重试。"""
    with store.transaction() as connection:
        v53_row = connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 53"
        ).fetchone()
        if not v53_recorded or v53_row is None:
            connection.execute("DELETE FROM schema_migrations WHERE version = 54")
            connection.execute("DELETE FROM schema_migrations WHERE version = 55")
            logger.warning("v54: v53 未记账 → 不写 v54，MAX(version) 保持 < 54，下次启动重试")
            return False
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (54, ?)
            ON CONFLICT (version) DO NOTHING
            """,
            [V54_CSMAR_LONG_HISTORY_DESCRIPTION],
        )
    return True


V55_ANNOUNCEMENT_TIMELINE_DESCRIPTION = (
    "CNINFO 全市场公告时间轴 2006–2026: announcement_timeline"
    "（511,702唯一公告 / period_report 302,606 / correction_related 35,354）"
)


def _record_announcement_timeline_migration(
    store: DuckDBStore, *, v54_recorded: bool
) -> bool:
    """v55 条件记账：只有 v54 已记账且存在时才写 55；否则撤销 55 让下次重试。"""
    with store.transaction() as connection:
        v54_row = connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 54"
        ).fetchone()
        if not v54_recorded or v54_row is None:
            connection.execute("DELETE FROM schema_migrations WHERE version = 55")
            logger.warning("v55: v54 未记账 → 不写 v55，MAX(version) 保持 < 55，下次启动重试")
            return False
        connection.execute(
            """
            INSERT INTO schema_migrations (version, description)
            VALUES (55, ?)
            ON CONFLICT (version) DO NOTHING
            """,
            [V55_ANNOUNCEMENT_TIMELINE_DESCRIPTION],
        )
    return True


def init_sqlite_schema(store: SQLiteStore) -> None:
    """初始化 SQLite 操作库 schema + 记录迁移版本"""
    logger.info("初始化 SQLite schema...")

    with store.transaction() as conn:
        # 先创建 schema_migrations 表（如果不存在）
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version     INTEGER PRIMARY KEY,
                description TEXT NOT NULL,
                applied_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 检查 v1 是否已应用
        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 1"
        ).fetchone()

        if row is None:
            # 执行 v1 迁移：使用 executescript 一次性执行全部 SQL
            # 所有语句都是 CREATE TABLE IF NOT EXISTS，幂等安全
            conn.executescript(SQLITE_SCHEMA_V1)

            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (1, "初始 schema：DSL/规则/自选/覆写/计划/日志/重试/缺失/PDF/备份/配置"),
            )
            logger.info("SQLite schema v1 已应用")
        else:
            logger.info("SQLite schema v1 已存在，跳过")

        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 2"
        ).fetchone()
        if row is None:
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS uq_manual_overrides_published
                ON manual_overrides (
                    stock_code,
                    field_name,
                    IFNULL(report_date, '')
                )
                WHERE status = 'published' AND rolled_back_at IS NULL
                """
            )
            conn.execute(
                """
                INSERT INTO schema_migrations (version, description)
                VALUES (?, ?)
                """,
                (2, "同一股票、字段和报告期只允许一个当前 published 覆写"),
            )
            logger.info("SQLite schema v2 已应用")

        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 3"
        ).fetchone()
        if row is None:
            retry_columns = {
                column[1] for column in conn.execute("PRAGMA table_info(retry_list)").fetchall()
            }
            if "extra_json" not in retry_columns:
                conn.execute("ALTER TABLE retry_list ADD COLUMN extra_json TEXT")
            conn.execute(
                """
                INSERT INTO schema_migrations (version, description)
                VALUES (?, ?)
                """,
                (3, "重试任务保存标准化请求补充参数"),
            )
            logger.info("SQLite schema v3 已应用")

        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 4"
        ).fetchone()
        if row is None:
            plan_columns = {
                column[1] for column in conn.execute("PRAGMA table_info(plans)").fetchall()
            }
            if "confirmed_at" not in plan_columns:
                conn.execute("ALTER TABLE plans ADD COLUMN confirmed_at TIMESTAMP")
            conn.execute(
                """
                INSERT INTO schema_migrations (version, description)
                VALUES (?, ?)
                """,
                (4, "危险操作计划添加 confirmed_at 列"),
            )
            logger.info("SQLite schema v4 已应用")

        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 5"
        ).fetchone()
        if row is None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS screening_drafts (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    draft_json TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (5, "筛选页单一草稿自动保存和恢复"),
            )
            logger.info("SQLite schema v5 已应用")

        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 6"
        ).fetchone()
        if row is None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pdf_archive_manifest (
                    stock_code TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    archive_path TEXT NOT NULL,
                    checksum TEXT NOT NULL,
                    archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (stock_code, filename)
                )
                """
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (6, "PDF 冷归档文件清单和 SHA-256 恢复校验"),
            )
            logger.info("SQLite schema v6 已应用")

        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 7"
        ).fetchone()
        if row is None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS screening_runs (
                    run_id TEXT PRIMARY KEY,
                    rule_id INTEGER NOT NULL,
                    rule_version INTEGER NOT NULL,
                    result_json TEXT NOT NULL,
                    columns_json TEXT NOT NULL,
                    sort_json TEXT NOT NULL,
                    data_date TEXT,
                    base_pool_config TEXT NOT NULL,
                    strict_only BOOLEAN NOT NULL,
                    confidence_summary TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (rule_id) REFERENCES screening_rules(id)
                )
                """
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (7, "服务端筛选运行记录，保存结果不可由浏览器伪造"),
            )
            logger.info("SQLite schema v7 已应用")

        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 8"
        ).fetchone()
        if row is None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS announcement_registry (
                    announcement_id TEXT PRIMARY KEY,
                    stock_code TEXT NOT NULL,
                    announcement_time TEXT NOT NULL,
                    title TEXT,
                    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (8, "CNINFO 公告差分和增量财务更新登记"),
            )
            logger.info("SQLite schema v8 已应用")

        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 9"
        ).fetchone()
        if row is None:
            result_columns = {
                column[1] for column in conn.execute("PRAGMA table_info(screening_results)").fetchall()
            }
            if "base_pool_config" not in result_columns:
                conn.execute("ALTER TABLE screening_results ADD COLUMN base_pool_config TEXT")
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (9, "保存筛选结果绑定运行时基础池和用户列配置"),
            )
            logger.info("SQLite schema v9 已应用")

        # Historical v1-v9 databases can claim a schema version while missing
        # columns introduced in later source files, so repair shape idempotently.
        retry_columns = {column[1] for column in conn.execute("PRAGMA table_info(retry_list)").fetchall()}
        if "max_retries" not in retry_columns:
            conn.execute("ALTER TABLE retry_list ADD COLUMN max_retries INTEGER DEFAULT 5")
        if "next_retry_at" not in retry_columns:
            conn.execute("ALTER TABLE retry_list ADD COLUMN next_retry_at TIMESTAMP")
        # 2026-11-12 契约 §5：历史库补 error_kind（默认 unknown 保持旧行为：
        # 未知种类照常重试，只有明确分类的 legal_empty/source_unsupported 才直结）。
        if "error_kind" not in retry_columns:
            conn.execute(
                "ALTER TABLE retry_list ADD COLUMN error_kind TEXT DEFAULT 'unknown'"
            )
        missing_columns = {column[1] for column in conn.execute("PRAGMA table_info(missing_list)").fetchall()}
        if "resolved_at" not in missing_columns:
            conn.execute("ALTER TABLE missing_list ADD COLUMN resolved_at TIMESTAMP")
        conn.execute("UPDATE retry_list SET extra_json = '{}' WHERE extra_json IS NULL")
        # 建唯一索引前先按 (stock_code, data_type, adapter, extra_json) 保留
        # 最新一条去重（参考 missing_list 去重写法），避免历史重复行让
        # CREATE UNIQUE INDEX 失败或把旧错误重新顶出来。
        conn.execute(
            "DELETE FROM retry_list WHERE id NOT IN ("
            "SELECT MAX(id) FROM retry_list "
            "GROUP BY stock_code, data_type, adapter, extra_json)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_retry_list_request "
            "ON retry_list(stock_code, data_type, adapter, extra_json)"
        )
        conn.execute(
            "INSERT INTO schema_migrations (version, description) VALUES (?, ?) "
            "ON CONFLICT(version) DO NOTHING",
            (10, "Repair retry and missing-list columns and enforce request uniqueness"),
        )
        # The calendar is a durable numerical-input dependency, not a
        # transient cache created only after a successful initialization.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS trading_dates (trade_date TEXT PRIMARY KEY)"
        )
        conn.execute(
            "INSERT INTO schema_migrations (version, description) VALUES (?, ?) "
            "ON CONFLICT(version) DO NOTHING",
            (11, "Persisted trading calendar required for technical indicators"),
        )
        duplicate_watchlist_rows = conn.execute(
            "SELECT COUNT(*) FROM ("
            "SELECT stock_code, group_name FROM watchlist "
            "GROUP BY stock_code, group_name HAVING COUNT(*) > 1"
            ")"
        ).fetchone()[0]
        if duplicate_watchlist_rows:
            raise RuntimeError(
                "watchlist contains duplicate stock/group rows; reconcile them before schema migration"
            )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_watchlist_stock_group "
            "ON watchlist(stock_code, group_name)"
        )
        conn.execute(
            "INSERT INTO schema_migrations (version, description) VALUES (?, ?) "
            "ON CONFLICT(version) DO NOTHING",
            (12, "自选股票和分组唯一，防止重试重复写入"),
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS screening_drafts (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                draft_json TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        draft_columns = {
            column[1] for column in conn.execute("PRAGMA table_info(screening_drafts)").fetchall()
        }
        if "revision" not in draft_columns:
            conn.execute("ALTER TABLE screening_drafts ADD COLUMN revision INTEGER DEFAULT 0")
        conn.execute(
            "INSERT INTO schema_migrations (version, description) VALUES (?, ?) "
            "ON CONFLICT(version) DO NOTHING",
            (13, "筛选草稿 revision 版本号，支持并发冲突检测"),
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS data_refresh_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO schema_migrations (version, description) VALUES (?, ?) "
            "ON CONFLICT(version) DO NOTHING",
            (14, "数据域刷新状态（如 CSRC 行业低频刷新时间戳）"),
        )
        # 每只股票每个字段最多保留一条未解决缺失，去重后由数据到达时解决
        # （业务概览等独立低频域复用同一 missing_list 语义）。
        conn.execute(
            "DELETE FROM missing_list WHERE resolved_at IS NULL AND id NOT IN ("
            "SELECT MAX(id) FROM missing_list WHERE resolved_at IS NULL "
            "GROUP BY stock_code, field_name)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_missing_list_stock_field_open "
            "ON missing_list(stock_code, field_name) WHERE resolved_at IS NULL"
        )
        conn.execute(
            "INSERT INTO schema_migrations (version, description) VALUES (?, ?) "
            "ON CONFLICT(version) DO NOTHING",
            (15, "missing_list 未解决条目按股票+字段去重"),
        )

        # v16: ETF 轮动工作台操作域（2026-09-05）
        # 持仓/流水/预算均为用户录入数据，归属 SQLite 操作型存储；
        # ETF 行情在 DuckDB etf_daily（同花顺官方源）。
        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 16"
        ).fetchone()
        if row is None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS etf_meta (
                    etf_code          TEXT PRIMARY KEY,
                    name              TEXT NOT NULL,
                    category          TEXT NOT NULL DEFAULT 'industry'
                                      CHECK (category IN ('industry', 'strategy', 'market')),
                    track_index_code  TEXT,              -- 跟踪指数代码（000300 / SW801010）
                    track_index_name  TEXT,
                    primary_metric    TEXT NOT NULL DEFAULT 'pe'
                                      CHECK (primary_metric IN ('pe', 'pb')),
                    industry_group    TEXT,              -- 行业分组（一指数一 ETF 视图）
                    budget            REAL NOT NULL DEFAULT 0,  -- 该 ETF 独立预算（元）
                    step_pct          REAL NOT NULL DEFAULT 5,  -- 网格间距（默认 5%）
                    enabled           INTEGER NOT NULL DEFAULT 1,
                    note              TEXT,
                    updated_at        TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS etf_trades (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    etf_code    TEXT NOT NULL,
                    trade_date  TEXT NOT NULL,
                    direction   TEXT NOT NULL CHECK (direction IN ('buy', 'sell')),
                    price       REAL NOT NULL,
                    shares      REAL NOT NULL,
                    amount      REAL NOT NULL,
                    fee         REAL NOT NULL DEFAULT 0,
                    note        TEXT,
                    created_at  TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_etf_trades_code ON etf_trades (etf_code, trade_date)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS etf_cash_flows (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    flow_date  TEXT NOT NULL,
                    direction  TEXT NOT NULL CHECK (direction IN ('in', 'out')),
                    amount     REAL NOT NULL,
                    note       TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS etf_sell_plans (
                    etf_code         TEXT PRIMARY KEY,
                    trigger_date     TEXT NOT NULL,   -- 触发 80% 分位的日期
                    trigger_price    REAL NOT NULL,   -- 触发价（首档锚点）
                    tranche_amount   REAL NOT NULL,   -- 单档金额 = 触发时持仓市值 ÷ 10
                    tranches_done    INTEGER NOT NULL DEFAULT 0,
                    updated_at       TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS etf_settings (
                    key        TEXT PRIMARY KEY,
                    value      TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (16, "ETF rotation workbench: meta/trades/cash-flows/sell-plans/settings"),
            )
            logger.info("SQLite schema v16 已应用")

        # v17: ETF 分层（2026-09-05 用户定稿）：
        # category ∈ industry（申万一级行业）/ strategy（策略因子）/
        # market（市场指数，含沪深300/中证500/中证1000/恒生科技等）。
        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 17"
        ).fetchone()
        if row is None:
            meta_columns = {
                column[1] for column in conn.execute("PRAGMA table_info(etf_meta)").fetchall()
            }
            if "category" not in meta_columns:
                conn.execute(
                    "ALTER TABLE etf_meta ADD COLUMN category TEXT NOT NULL DEFAULT 'industry'"
                )
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (17, "ETF meta category: industry/strategy/market"),
            )
            logger.info("SQLite schema v17 已应用")

        # v18: retry_list.error_kind（2026-11-12 契约 §5）。
        # legal_empty（新股无分红等合法空）/ source_unsupported（BSE 等源不支持）
        # 不是故障：直接结算进 missing_list，不得占用重试次数、不得以
        # retry_exhausted 的假名义消失。历史行默认 unknown → 保持旧重试行为。
        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 18"
        ).fetchone()
        if row is None:
            retry_columns = {
                column[1] for column in conn.execute("PRAGMA table_info(retry_list)").fetchall()
            }
            if "error_kind" not in retry_columns:
                conn.execute(
                    "ALTER TABLE retry_list ADD COLUMN error_kind TEXT DEFAULT 'unknown'"
                )
            conn.execute("UPDATE retry_list SET error_kind = 'unknown' WHERE error_kind IS NULL")
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (18, "retry_list.error_kind: legal_empty/source_unsupported settle into missing_list"),
            )
            logger.info("SQLite schema v18 已应用")

        # v19: 公告台账索引（2026-11-14, 依据 S7）。
        # 背景：`/api/research/announcements` 按 (stock_code, announcement_time)
        # 取某股时间窗公告，但表上只有 announcement_id 主键，实测 EXPLAIN 是
        # `SCAN announcement_registry`（22,179 行全扫）。两个索引分别服务
        # 「单股时间线」与「全市场 summary」。
        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 19"
        ).fetchone()
        if row is None:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_announcement_registry_stock_time "
                "ON announcement_registry (stock_code, announcement_time)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_announcement_registry_time "
                "ON announcement_registry (announcement_time)"
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (19, "announcement_registry: (stock_code, announcement_time) + (announcement_time) indexes"),
            )
            logger.info("SQLite schema v19 已应用")

        # v20: 股票黑名单（2026-11-22，用户需求：详情页一键加入黑名单）。
        # 背景：用户态数据存 SQLite（watchlist/screening_rules/manual_overrides 同惯例），
        # DuckDB 是单写者+排他锁、自动更新期间写不进去。原始数据一行不动，
        # 只在读侧排除（实现与理由见 app/core/blacklist.py 模块 docstring）。
        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 20"
        ).fetchone()
        if row is None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS stock_blacklist (
                    stock_code  TEXT PRIMARY KEY,
                    reason      TEXT,
                    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (
                    20,
                    "stock_blacklist: user-state blacklist hidden from all research "
                    "surfaces; data still fetched, raw rows untouched",
                ),
            )
            logger.info("SQLite schema v20 已应用")



        # v21: 自选分组注册表（2026-11-26，用户需求：「除了按筛选规则分组，我难道不能
        # 自己添加进分组吗？」）。
        #
        # 根因：此前分组是 `SELECT ... GROUP BY group_name` **派生**出来的，于是
        # **空分组不可能存在** —— 「先建一个分组、再把股票挪进去」这条最自然的操作
        # 根本没有入口。本次把分组升级成一等实体：`watchlist_groups` 里有行就存在，
        # 哪怕 `cnt = 0`。
        #
        # 口径（唯一实现在 `app/core/watchlist_groups.py`，这里只负责建表 + 回填）：
        #   ① 建表 `watchlist_groups(name PK, kind, rule_id, created_at)`；
        #   ② 插入默认分组 `我的自选`（kind='default'，**不可删、不可改名**）；
        #   ③ 把 `watchlist` 里出现过的 `group_name` 全部回填成注册表行：
        #      出现过 `source_rule_id` → kind='rule'（恰好一个规则时记下 rule_id，
        #      多个规则时 rule_id 留 NULL，不猜），否则 kind='manual'。
        #
        # 幂等：建表用 `IF NOT EXISTS`、回填/默认组用 `INSERT OR IGNORE`，
        # 所以即使把 v21 记账行删掉重跑也不会报错、不会重复插。
        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 21"
        ).fetchone()
        if row is None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS watchlist_groups (
                    name       TEXT PRIMARY KEY,
                    kind       TEXT NOT NULL,
                    rule_id    INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO watchlist_groups (name, kind, rule_id, created_at)
                SELECT ?, 'default', NULL, CURRENT_TIMESTAMP
                """,
                (DEFAULT_GROUP_NAME,),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO watchlist_groups (name, kind, rule_id, created_at)
                SELECT w.group_name,
                       CASE WHEN COUNT(DISTINCT w.source_rule_id) > 0
                            THEN 'rule' ELSE 'manual' END,
                       CASE WHEN COUNT(DISTINCT w.source_rule_id) = 1
                            THEN MIN(w.source_rule_id) ELSE NULL END,
                       CURRENT_TIMESTAMP
                  FROM watchlist w
                 WHERE w.group_name IS NOT NULL AND TRIM(w.group_name) <> ''
                 GROUP BY w.group_name
                """
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (
                    21,
                    "watchlist_groups: 自选分组注册表（默认组「我的自选」+ 现有分组回填，"
                    "空分组合法存在）",
                ),
            )
            logger.info("SQLite schema v21 已应用")

        # v22: 自选写操作审计日志（2026-11-24 用户投诉：「我从 ROCE 这个筛选分组里面
        # 移动过去的……你难道查不出这个日志来吗？」）。
        #
        # 根因：自选的所有写端点（add / move / remove / 建组 / 改名 / 删组）此前**零留痕**，
        # 事后只能靠「A 组少 7 行 + B 组多 7 行 + 时间戳接近」去猜用户做了什么，还猜错过
        # （把 UTC 当本地时间，误判成"卡了 8 小时"）。`job_logs` 是自动更新任务的日志，
        # 与用户操作无关，不能混用。
        #
        # 口径（唯一实现在 `app/core/watchlist_ops.py`）：
        #   · 一条用户操作 = 一行；`stock_codes` 是 JSON 数组，分组级操作为 NULL；
        #   · `detail_json` 存结果摘要（copied / moved / rows / not_found / blacklisted / …）；
        #   · `created_at` 用 `CURRENT_TIMESTAMP`（**UTC**），读端点同时给 UTC 与 UTC+8。
        # 存 SQLite 而不是 DuckDB：用户态数据一律 SQLite，且 DuckDB 在自动更新期间
        # 持排他锁写不进去 —— 审计恰恰不能挑时间。
        #
        # 幂等：`IF NOT EXISTS` + 迁移记账行，重复 init（或把 v22 记账行删掉重跑）
        # 都不报错、不重复建。DDL 常量从 `watchlist_ops` 导入，避免两份 DDL 漂移。
        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 22"
        ).fetchone()
        if row is None:
            conn.execute(OPS_CREATE_TABLE_SQL)
            conn.execute(OPS_CREATE_INDEX_SQL)
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (
                    22,
                    "watchlist_ops: 自选写操作审计日志（op/stock_codes/from_group/to_group/"
                    "detail_json/actor/created_at；一条用户操作一行，失败不留痕）",
                ),
            )
            logger.info("SQLite schema v22 已应用")

        # v23: 浮动黑名单（2026-11-22，用户裁定：规则驱动、每次更新比较、有进有出）。
        # 与彻底拉黑（stock_blacklist）分工：那个是人手工点、身份型事实；
        # 这个由规则库派生、特征型。实现在 app/core/floating_blacklist.py。
        row = conn.execute(
            "SELECT version FROM schema_migrations WHERE version = 23"
        ).fetchone()
        if row is None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS blacklist_rules (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    rule_key        TEXT UNIQUE,
                    name            TEXT NOT NULL,
                    note            TEXT,
                    enabled         INTEGER NOT NULL DEFAULT 1,
                    conditions_json TEXT NOT NULL,
                    pool_json       TEXT NOT NULL DEFAULT '{}',
                    origin          TEXT NOT NULL DEFAULT 'manual',
                    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS blacklist_floating (
                    rule_id       INTEGER NOT NULL,
                    stock_code    TEXT NOT NULL,
                    first_seen_at TIMESTAMP NOT NULL,
                    last_seen_at  TIMESTAMP NOT NULL,
                    PRIMARY KEY (rule_id, stock_code)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS blacklist_floating_events (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_at     TIMESTAMP NOT NULL,
                    rule_id    INTEGER NOT NULL,
                    stock_code TEXT NOT NULL,
                    event      TEXT NOT NULL,
                    UNIQUE (run_at, rule_id, stock_code, event)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS blacklist_floating_runs (
                    run_at          TIMESTAMP PRIMARY KEY,
                    rules_evaluated INTEGER NOT NULL DEFAULT 0,
                    entered         INTEGER NOT NULL DEFAULT 0,
                    exited          INTEGER NOT NULL DEFAULT 0,
                    status          TEXT NOT NULL DEFAULT 'ok',
                    detail_json     TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, description) VALUES (?, ?)",
                (
                    23,
                    "blacklist_rules/floating/events/runs: rule-driven floating blacklist",
                ),
            )
            logger.info("SQLite schema v23 已应用")


def init_all_schema(
    duckdb_store: DuckDBStore | None = None,
    sqlite_store: SQLiteStore | None = None,
    *,
    paths: DatabasePathSet | None = None,
    skip_if_current: bool = False,
) -> None:
    """Initialize both schemas through an explicit validated boundary.

    If no arguments are provided, this function will attempt to create
    paths from environment variables (VD_ENV, VD_DUCKDB_PATH, VD_SQLITE_PATH).
    This is a convenience for CLI commands that run after _ensure_formal_env_vars().

    skip_if_current (依据 S3 方案 C): 当两个库的 schema_migrations 已到
    最新版本时跳过全部 DDL——正式库上这段幂等 DDL 实测约 5s（10GB DuckDB
    上逐条 CREATE/ALTER 检查目录），是启动 8~12s 的主要成分。跳过后的启动
    路径约 3~4s。迁移版本必须随每次 schema 变更递增（DUCKDB_SCHEMA_VERSION /
    SQLITE_SCHEMA_VERSION），否则此快速路径会错误跳过待应用迁移。
    """
    if paths is None and duckdb_store is None and sqlite_store is None:
        from app.core.storage.path_policy import resolve_and_validate_paths
        paths = resolve_and_validate_paths()
    if paths is None and (duckdb_store is None or sqlite_store is None):
        raise PathIsolationError("init_all_schema requires both stores or validated paths")
    if paths is not None:
        validated = paths.validate()
        duckdb_store = duckdb_store or DuckDBStore(paths=validated)
        sqlite_store = sqlite_store or SQLiteStore(paths=validated)
        if duckdb_store.db_path != validated.duckdb_path:
            raise PathIsolationError("DuckDB store does not match injected paths")
        if sqlite_store.db_path != validated.sqlite_path:
            raise PathIsolationError("SQLite store does not match injected paths")

    assert duckdb_store is not None and sqlite_store is not None

    if skip_if_current and _schemas_at_current_version(duckdb_store, sqlite_store):
        logger.info("数据库 schema 已是最新版本，跳过初始化（快速启动）")
        return

    init_duckdb_schema(duckdb_store)
    init_sqlite_schema(sqlite_store)

    logger.info("所有数据库 schema 初始化完成")


def _schemas_at_current_version(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> bool:
    """Cheap version probe for the fast-start path; any failure falls back
    to the full idempotent init.

    DuckDB 侧要求 ``MAX(version) == DUCKDB_SCHEMA_VERSION`` **且 v50 清理证书存在**：
    v50 是条件记账，缺 50 时即使 51 已在也必须回落到完整 init 重新清理/补齐，
    否则 ``test_schema_secondary_index_removal.py`` 的「失败即重试」会被快速启动锁死。
    """
    try:
        rows = sqlite_store.query("SELECT MAX(version) AS v FROM schema_migrations")
        sqlite_version = rows[0].get("v") if rows else None
        if sqlite_version != SQLITE_SCHEMA_VERSION:
            return False
        rows = duckdb_store.read_query("SELECT MAX(version) AS v FROM schema_migrations")
        duckdb_version = rows[0].get("v") if rows else None
        if duckdb_version != DUCKDB_SCHEMA_VERSION:
            return False
        # v50 是「二级索引已清干净」的条件记账（见 _record_v50_drop_migration）：
        # 缺 50 即使 MAX 已是 51（如从 v49 备份恢复/只删了 50），也必须回落到完整
        # init 重新清理并补齐 50，不能因为 MAX == DUCKDB_SCHEMA_VERSION 就跳过。
        conditional = duckdb_store.read_query(
            "SELECT 1 FROM schema_migrations WHERE version = 50"
        )
        return bool(conditional)
    except Exception:
        return False
