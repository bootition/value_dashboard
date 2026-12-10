---
title: GitHub 金融/财务工具目录（按能力组织，项目为主语）
status: approved
category: research
created: 2026-12-10
last-reviewed: 2026-12-10
method: 6 个 Agent 分块检索 + 主控 PyPI/raw 实抓验证
scope: 收录 100+ 个可用的开源项目，按"你能用它做什么"分组
companion: reports/209（同一批材料的缺口分析视角，本报告不覆盖它）
---

# GitHub 金融/财务工具目录

> **本报告的写法**：每一节回答一个「**你能用它做什么**」，条目以**项目为主语**——
> 它是干什么的、成熟度如何、怎么用、有什么坑。
> 不写"它能补我们哪个洞"（那是 `reports/209` 的事）。
>
> 证据：`star` 与 `最近发版` 均为 2026-12-09/10 实抓（PyPI JSON + GitHub Search API + `raw.githubusercontent.com`）。
> **`web_search` 工具 HTTP 401 不可用，全部结论不依赖它。**

---

## 1. 拿中国市场的行情与财务数据

| 项目 | 它是干什么的 | 成熟度 | 怎么用 | 坑 |
|---|---|---|---|---|
| **akshare** | Python 中国金融数据接口库，**1,137 个函数**覆盖 A股/港股/期货/债券/基金/宏观 | **1.20.76 / 2026-12-09，近 180 天 112 个发版**，MIT | `pip install akshare`，`ak.bond_china_yield(...)` | 名字相似但用途完全不同的函数很多（如 `bank_fjcf_table_detail` 实际是**银保监行政处罚表**）；`push2.eastmoney.com` 整族已不可用 |
| **baostock** | A股历史行情 + 财务，匿名登录即用 | 0.9.4 / 2026-09-21，**实测数据到 2026-12-10 当天**，免费 | `lg=bs.login()` 无需注册 | 无宏观、无商品、无港股 |
| **efinance** | 基于东财的行情/基金/期货 | 0.5.9 / 2026-07-17 | `ef.stock.get_quote_history(...)` | 依赖东财接口，跟随 push2 站族一起废的风险 |
| **adata** | A股/ETF/债券/K线 | 2.9.5 / 2025-12-26 | — | 半年未更新 |
| **qstock** | 量化 + 股票分析 | 1.3.8 / 2025-03-16，仅 7 个 release | — | 维护弱 |
| **mootdx** | 通达信数据读取 | 0.11.7 / **2024-05-04** | — | 近 2 年未动 |
| **Tushare** | A股数据 | **仓库 2020-03-04 停更**（`pushed_at` 2024 是假象） | — | **付费墙**：`dividend`/`income`/`balancesheet` 需 2000 积分，`hk_daily` 1000 元/年 |

**结论**：`akshare` 是唯一主源，`baostock` 是最可靠的免费备份。**Tushare 不要碰。**

### 1.1 中国市场宏观/商品/债券（都在 akshare 里，但要知道哪些能用）

| 你要什么 | 函数 | 实测 |
|---|---|---|
| 国债收益率曲线（8 期限） | `bond_china_yield(start,end)` | ✅ 返回 3月/6月/1年/3年/5年/7年/10年/30年 |
| 全曲线（0.083Y~46Y + 即期/远期） | `bond_china_close_return("国债","1",...)` | ✅ 50×5 |
| 中美利差 | `bond_zh_us_rate(start)` | ✅ 含 2/5/10/30Y 与期限利差 |
| 期货主力（铜/金/焦煤/焦炭/螺纹） | `futures_main_sina("CU0"/"AU0"/"JM0"/"J0"/"RB0")` | ✅ 日频 |
| **LME 铜（美元/吨）** | `futures_foreign_hist("CAD")` | ✅ 2,537 行 |
| 上海金 | `spot_hist_sge("Au99.99")` | ✅ 2,421 行 |
| 现货价 + 基差（55 品种） | `futures_spot_price_previous("20261209")` | ✅ 含现货价与主力基差 |
| LPR / 存准率 / SHIBOR | `macro_china_lpr` / `macro_china_reserve_requirement_ratio` / `macro_china_shibor_all` | ✅ |
| M0/M1/M2、PMI、社融 | `macro_china_money_supply` / `macro_china_pmi` / `macro_china_new_financial_credit` | ✅ |
| 汇率（含对美元） | `currency_boc_safe()` | ✅ 8,105 行，1994→今，26 列 |
| 限售解禁 | `stock_restricted_release_summary_em/_detail_em/_queue_em` | ✅ detail 含"解禁前 20 日涨跌幅" |
| 两融 / 龙虎榜 / 大宗 / 质押 / 股东户数 | `stock_margin_*` / `stock_lhb_detail_em` / `stock_dzjy_mrmx` / `stock_gpzy_pledge_ratio_em` / `stock_zh_a_gdhs` | ✅ |

**三个明确拿不到的**：

| 拿不到 | 实测证据 | 替代 |
|---|---|---|
| **北向资金日频** | HKEXnews 官方原文：*"Starting from 19 August 2024, Stock Connect Northbound Shareholding information will only be available on a quarterly basis"*；`stock_hsgt_hist_em` 最后非空 = 2024-08-16 | 用两融替代；**季末持股市值仍可用**（2026-09-30 = 25,779 亿） |
| **煤价/水泥绝对价格** | `futures_main_sina("ZC0")` → **0 行**；`futures_zh_daily_sina("ZC0")` 最后 K 线 **2022-12-30**；`futures_spot_price_previous` 55 品种里无煤无水泥 | 爬 `cctd.com.cn`、`dcement.com`（实测均 200）；日频景气用 `macro_china_energy_index` / `macro_china_construction_index` |
| **银行净息差** | akshare 全库 grep `净息差` = **0 命中** | 爬 `nfra.gov.cn` |

### 1.2 全球/美股数据

| 项目 | 用途 | 状态 |
|---|---|---|
| **OpenBB** | 统一金融数据平台（原 OpenBB Terminal） | `openbb` 5.0.0 / 2026-09-29，63 个 release |
| **yfinance** | Yahoo Finance 行情 | 1.8.0 / 2026-11-03 |
| **edgartools** | SEC EDGAR  filings + XBRL 财报 | **6.6.0 / 2026-12-10，459 个 release**（最活跃） |
| **sec-edgar-downloader** | 批量下载 SEC 文件 | 5.1.0 / 2026-02-02 |
| **arelle-release** | **XBRL 官方参考实现** | 2.48.1 / 2026-12-08，411 个 release，Apache-2.0 |
| **DBnomics** | 全球宏观数据库客户端 | `dbnomics` 1.2.7 / 2025-06-18；API 实测免 key |
| **pandas-datareader** | 各国宏观/行情 | 0.11.1 / 2026-06-24 |
| **FRED** | 美联储经济数据 | `fredapi` 0.5.2 / 2024-05-05；**必须注册免费 key**；"免 key 的 fredgraph.csv" 实测超时，别信 |

### 1.3 综合地图（先看这些再找具体工具）

| 项目 | 内容 |
|---|---|
| **wilsonfreitas/awesome-quant**（31,182★） | 量化金融最权威清单，19 个大类。**有专门的 `Historical & Archived Projects` 分区** |
| **leoncuhk/awesome-quant-ai**（691★） | 量化里的 AI 方向 |
| **cn-vhql/FactorHub**（438★） | **A股因子分析**开源平台 |
| **benchflow-ai/awesome-evals**（1,064★） | LLM 评测清单，含 judge 偏差、agent 专项、tracing 标准 |
| **JerryLiu369/awesome-quant-skills** | Agent skills / quant MCP servers |

---

## 2. 判断一家公司有没有财务问题（排雷）

**这是我认为对你最有用、而我们完全没做的一块。**

| 项目 | 它能算什么 | 状态 | 怎么用 |
|---|---|---|---|
| **financetoolkit** | **一个包覆盖全部**：Beneish M-Score、Altman Z（4 个变体）、Piotroski F-Score、Benford 定律、Sloan 应计、RIM、合理 PB、DDM、EVA、Greenwald EPV、蒙特卡洛 DCF | **2.4.4 / 2026-12-09**，5,617★，MIT，**实测离线可跑、不需要 FMP API key** | `from financetoolkit import Toolkit`，纯 `pd.Series` 接口 |
| **benford_py** | Benford 定律 14 种检验（数字分布异常 → 疑似人为编造） | 0.5.0 / BSD-3 | `benford.digits(...)` |
| **SALib** | **Sobol 方差分解**——量化"哪个假设最影响估值" | 1.6.0 / MIT | `sobol.analyze(problem, Y)` |

**四个评分的作用，一句话讲清：**

| 评分 | 回答什么问题 | 判据 |
|---|---|---|
| **Beneish M-Score** | **这家公司的利润是不是做出来的？** | 8 个变量（应收账款增速、毛利率恶化、资产质量、销售增长、折旧率、SG&A、杠杆、应计）。**M > −1.78 提示存在盈余操纵可能** |
| **Altman Z-Score** | **这家公司会不会破产？** | 制造业 5 变量；非制造业、新兴市场有独立变体。**Z < 1.81 为危险区** |
| **Piotroski F-Score** | **这家公司基本面在变好还是变坏？** | 9 项（盈利 4 + 财务 3 + 经营效率 2），0–9 分，**≥8 为优** |
| **Sloan Accruals** | **利润里有多少是"纸面富贵"？** | 应计利润占总资产比例，高应计 → 未来回报低 |

**⚠️ 同名陷阱（我实测过，装错会浪费半天）：**

| 包名 | 实际是什么 |
|---|---|
| `pydcf` | wheel 3,715 字节、**0 个 .py**，是"Davis Chandrasekhar Fermi"**天体物理** |
| `dcf` | `pricer.py`/`payoffs.py`/`products.py` —— **衍生品定价器** |
| `rim` | "RIM between three spatial objects" —— **水文模型** |
| `fscore` | `class TaskQueue` —— **异步任务队列** |
| `fundamentalanalysis` | wheel 里只有一个 `__init__.py`，全文是"depreciated and upgraded in the Finance Toolkit package" |
| `valuation` / `financial-modeling` / `beneish` / `altman` / `piotroski` / `sloan` | PyPI **全部 404** |

**结论：排雷这一块，`financetoolkit` 一个包就够了，不用再找别的。**

---

## 3. 做估值建模

| 项目 | 用途 | 状态 |
|---|---|---|
| **financetoolkit** | RIM（剩余收益）、DDM、EVA、Greenwald EPV、合理 PB、蒙特卡洛 DCF | 2.4.4 / 2026-12-09 |
| **SALib** | 敏感性分析（Sobol / Morris）——"三档买点哪个假设最关键" | 1.6.0 / MIT |
| `cvxpy` | 凸优化（估值约束、组合约束的底层） | 1.9.4 / 2026-11-28 |

**一个必须知道的局限**：`financetoolkit` 的 TTM 用 `rolling(4).sum()`（实读 `helpers.py:1307`），**只对"去累计的单季数据"成立**。A股财报是**累计口径**（Q1/Q3 是年初至今），直接用会错。

**A股累计数→单季的正确算法（4-2 累加法）**：
```
Q1单季 = Q1累计
Q2单季 = H1累计 − Q1累计
Q3单季 = 9M累计 − H1累计
Q4单季 = 全年 − 9M累计
TTM(t) = 本期累计 + 上年年报 − 上年同期累计
```

---

## 4. 回测你的买点阶梯

| 项目 | 它能干什么 | 状态 | 许可 |
|---|---|---|---|
| **bt** | **组合级回测**：多资产共享现金、`CorporateActions` 支持不复权价 + 现金分红/拆并股、`integer_positions=True` | **1.4.1 / 2026-10-10**，MIT | ✅ 可商用 |
| **quantstats** | 绩效报表：最大回撤、Calmar、Sortino、回撤恢复时间 | 0.0.86 / 2026-09-27 | ✅ |
| **Riskfolio-Lib** | **组合优化里少数直接支持 Kelly 的**：`optimization(..., kelly="exact")`；支持每资产/分组仓位上限、turnover、tracking error、风险平价 | **7.4.1 / 2026-11-04**，BSD-3 | ✅ |
| **skfolio** | 组合优化 + 因子模型 + 风控，sklearn 风格 API | **1.15.10 / 2026-12-02，158 个 release** | ✅ |
| **PyPortfolioOpt** | 经典均值方差 / Black-Litterman / HRP | 1.6.0 / 2026-02-26 | ✅ |
| **RQAlpha** | **唯一内置完整 A股规则**：`stock_t1=True`、涨跌停、`round_lot`、停牌、印花税、`dividend_reinvestment` | 6.5.1 / 2026-12-10 | ⚠️ **非商业**（源码明确"商业用途/法人任何目的需米筐授权"，PyPI 标 Apache 是误导） |
| **zipline-reloaded** | Quantopian Zipline 的维护分支 | 3.2.1 / 2026-10-25 | ✅ |
| **nautilus_trader** | 生产级 Rust 事件驱动引擎 | 1.231.0 / 2026-11-30 | ✅ |
| **pyqlib**（微软 Qlib） | AI 量化研究平台 | 0.9.7 / 2025-08-15 | ✅ |
| **vectorbt** | 向量化回测，**参数扫描最快** | 1.2.2 / 2026-11-28 | ⚠️ **Fair Code**（Apache 2.0 + Commons Clause，非 OSI）；**要求 pandas ≥3.0.3**；无原生分红现金流 |

**给"12 只股票、三档买点"这件事的建议**：用 `bt` + `quantstats`，约 **200–300 行、3–5 人日**。不要上 zipline / nautilus / pyqlib —— 它们解决的是"生产级多市场事件引擎 / ML 平台"，不是"12 只价值股的买点归因"。

**⚠️ 回测前必须先解决一件事**：`price_daily_qfq` 有 **241,544 行负值**（占 1.37%）。任何"复权价 × 股数"的路径会得出负市值。**正确做法是只用不复权价 + 独立分红/送转表自算复权**（CNEquity 的 `adj_factors` + `daily_bars` 就是这么设计的）。

---

## 5. 从年报/公告里挖出接口拿不到的信息

**结论先说：这一块价值最大，而且不需要 OCR、不需要大模型微调。**

| 项目 | 它的定位 | 实测数据 |
|---|---|---|
| **MinerU**（85,026★） | 中文文档解析，**表格能力第一** | **两个立场相反的 benchmark 都把它排第一**：OmniDocBench TableTEDS **93.42**（Marker 65.77）；Marker 自家 OmniParseBench Tables **92.1**（Marker 78.3、Docling 72.0）。4.4.3 / 2026-12-10，Apache-2.0（商用门槛 MAU 1 亿 / 月收入 2000 万美元） |
| **pdfplumber** | 坐标级 PDF 文本/表格提取 | 0.11.11 / 2026-11-21。**但实测在三线表上失败**：北京银行年报 p.243 永续债表 → `tables=0, cells=0`（该页有 241 条竖边/675 条横边） |
| **PyMuPDF（fitz）** | 高性能 PDF 文本层提取 | 2.2 / 2026-11-25。**纯文字条款够用、零模型**：国贸年报 p.55 的"租赁期限自 1998-10-01 起至 2038-08-29 止"就是用它读出来的 |
| **marker-pdf** | 文档转 Markdown | 2.2.1 / 2026-11-27 |
| **docling**（IBM） | 文档统一表示 | 2.157.0 / 2026-12-08，249 个 release。**偏科**：拉丁文 born-digital 表 `tables_derived` 88.4（反超 Marker 88.2），但多语种只 63.2、Text 只 44.4 → **中文别用** |
| **camelot-py / tabula-py / unstructured** | 其他 PDF 表格方案 | 2.2.0 / 2.11.0 / 0.27.39 |
| **GLiNER**（4,354★） | 零样本实体抽取（100+ 语言） | 可做条款候选召回，**但中文金融条款精度未验证** |

**公告从哪抓**：

| 源 | 情况 |
|---|---|
| **巨潮资讯 cninfo** | 生态里没有靠谱的库（最大 32★/2023；PyPI `cninfo` 停在 **2017-07-03**）。**自己写**：`POST hisAnnouncement/query` 拿直链，实测一条请求拿到 4/4 年报 |
| **港交所 HKEXnews** | 生态里最大 1★。`titleSearchServlet.do` + stockId 前缀，需自写约 80 行 |
| **SEC EDGAR** | `edgartools` 6.6.0（459 个 release）足够 |

**一个务实的判断**：**"从合同/公告里自动抽条款"没有可用的开源项目**（搜到的最大 3★，全是玩具；`paddlenlp` 停更于 2024-06-20）。**正确做法是 LLM structured output（Pydantic）+ 原文 substring 回查**——让模型输出 JSON，再用代码验证那句话真的在原文里。

---

## 6. 编排多 Agent 工作流

| 项目 | 定位 | 状态 | 许可/本地 |
|---|---|---|---|
| **LangGraph** | 状态图 + `Send`/reducer/`RetryPolicy`/`SqliteSaver` | **1.3.1 / 2026-12-10，292 个 release** | MIT / 本地 |
| **CrewAI** | 角色扮演式多 Agent | 1.15.51 / 2026-12-10，540 个 release | MIT / 本地 |
| **DSPy** | "编程而非提示"——自动优化 prompt | 3.5.0 / 2026-11-10 | MIT / 本地 |
| **Pydantic AI** | Pydantic 风格 Agent，**自带 `max_concurrency` 与 `UsageLimits`** | **2.80.0 / 2026-12-09，374 个 release** | MIT / 本地 |
| **OpenAI Agents SDK** | OpenAI 官方 | 0.27.0 / 2026-12-09 | MIT / 本地 |
| **Instructor** | **结构化输出 + 校验 + 自动重试**（Pydantic） | 1.18.0 / 2026-11-26 | MIT / 本地 |
| **Outlines** | 受限解码（保证输出符合 schema） | 1.3.3 / 2026-08-06 | Apache / 本地 |
| **guardrails-ai** | 输出护栏 | 0.11.0 / 2026-08-14 | Apache / 本地 |
| **Prefect / Dagster / Temporal / Airflow** | 工作流编排（并发槽、断点续跑、调度） | 均活跃 | Prefect/Dagster Apache 可本地 |

**⚠️ 已死**：`autogen`（微软）README 原文 *"now archived and no longer maintained by Microsoft"*，PyPI 近 180 天 0 发版。

**关于"LLM 会不会返回坏结构"**：根因通常是 schema 太复杂。实测：**`enum` 约束 + 嵌套对象数组同时存在时，返回 `null` 的概率显著上升**；改成扁平 schema（无 enum、无嵌套数组）后同一任务 8/8 成功。`Instructor` / `Pydantic AI` 能把这种"静默 null"变成"带错误信息的重试"。

---

## 7. 评测你的报告质量

| 项目 | 用途 | 状态 | 本地/许可 |
|---|---|---|---|
| **Inspect AI**（UK AISI） | 评测框架：`--epochs`/`--epochs-reducer` 抗抖动、`grader=` 解耦裁判、`--no-score` 事后重打分、本地 log viewer | **0.3.297 / 2026-12-09** | MIT / 本地 |
| **DeepEval** | LLM 评测（含幻觉、相关性等指标） | 4.3.7 / 2026-12-01，536 个 release | Apache / 本地 |
| **Ragas** | RAG 专用评测 | 0.4.4 / 2026-11-14 | Apache / 本地 |
| **promptfoo** | 回归矩阵 + 红队 | PyPI wrapper 0.2.0（CLI 本身走 npm） | MIT / 本地 |
| **Langfuse** | 可观测性 + LLM-as-judge + datasets/experiments | **5.3.0 / 2026-12-02，563 个 release** | **MIT core** / Docker Compose 自托管 |
| **Phoenix**（Arize） | 可观测性 | 22.3.0 / 2026-12-09，720 个 release | ⚠️ **Elastic-2.0（非 OSI）** |
| **LangSmith** | 可观测性 + 评测 | 0.16.10 | ⚠️ 自托管原文 = *"add-on to the **Enterprise** plan…contact sales for a license key"* |
| **Braintrust** | 评测平台 | 0.56.0 | ⚠️ SaaS |
| **Helicone** | LLM 代理/观测 | — | 可自托管 |

**已知的 LLM-as-judge 偏差（有论文证据，值得知道）**：
- **position bias**（评委偏好第一个/最后一个）
- **verbosity bias**（偏好更长）
- **self-preference**（偏好同家族模型输出）
- **master-key token 可致 80% 假通过**
- "可靠性 ≠ 有效性"：用 exact-match agreement 会**系统性高估**判别力

**处方 8 条**：确定性检查优先 → 二分类优先 → FAIL 必带逐字引文 + 代码反查 → 位置交换双轮 → 跨家族多裁判 + 过半共识 → epochs 归约 → 零泄露校准集算 κ → 固定 grader 版本。

---

## 8. 监控数据有没有坏

| 项目 | 能干什么 | 状态 | 坑 |
|---|---|---|---|
| **dbt-core** | **唯一原生支持"数据新鲜度"**：`source freshness` 配 `warn_after`/`error_after` | 1.12.8 / 2026-12-03 | 要引入 dbt 体系 |
| **Dagster** | `FreshnessPolicy` 原生 | 活跃 | 要引入编排 |
| **great-expectations** | 数据质量断言 | 1.25.0 / 2026-11-12 | **不碰时效**（只查值域/分布） |
| **pandera** | DataFrame schema 校验 | 0.36.0 / 2026-11-10 | **完全不碰时效** |
| **soda-core** | 数据质量 | 4.34.0 / 2026-12-08 | ⚠️ **LICENSE 首行是 Elastic License 2.0**，PyPI 标 Proprietary；`soda-core-duckdb` 2025-09 已停更 |

**实测澄清**：`sqlmesh` **没有**内置 `assert_data_fresh`（内置清单只有 `forall`/`number_of_rows`/`accepted_range`/`z_score` 等）。

**最轻的做法**：自建一张 `data_freshness` 表，20 行 SQL + 一个 CLI，失败非零退出。不必上框架。

---

## 9. 解析财报的 RAG 与向量库

| 项目 | 定位 | 状态 |
|---|---|---|
| **LlamaIndex** | 文档 RAG 框架（含表格/金融 agent） | 0.14.26 / 2026-11-13，506 个 release |
| **LangChain** | 通用 LLM 应用框架 | 1.5.3 / 2026-12-09，533 个 release |
| **Haystack** | 生产级 RAG | 3.5.0 / 2026-12-10 |
| **LanceDB** | 嵌入式向量 + 全文 + 混合检索 | 0.42.1 / 2026-11-30。**源码确认支持 `tokenizer_name="jieba/default"` 中文分词**（`_MODEL_BACKED_TOKENIZER_PREFIXES = ("jieba", "lindera")`） |
| **Qdrant** | 向量库（可本地） | 1.20.0 / 2026-10-22 |
| **ChromaDB** | 轻量向量库 | 1.5.9 / **2026-05-05（7 个月未更新）** |
| **Milvus** | 大规模向量库 | 3.0.4 / 2026-11-30 |
| **RAGFlow** | 带表格理解的 RAG 平台 | ⚠️ PyPI 上的 `ragflow` 0.0.1 是 **2023 年的占位包**，真项目在 GitHub，不在 PyPI |

**中文场景建议**：`LanceDB`（原生 jieba）> `Qdrant` > `ChromaDB`（放缓）。

---

## 10. 已死 / 别用（避免浪费时间）

| 项目 | 最后活跃 | 说明 |
|---|---|---|
| `pyfolio` | PyPI **2019-04-15** / 默认分支 **2020-07-15** | 用 `pyfolio-reloaded` 0.10.3（2026-12-02） |
| `empyrical` | PyPI **2020-10-13** | 已死 |
| `backtrader` | PyPI **2023-04-19** | `pushed_at` 2024-08 是假象 |
| `tushare` | 仓库 **2020-03-04** | 死 + 付费墙 |
| `fundamentalanalysis` | 2023-09-20 | 死，官方指向 FinanceToolkit |
| `pytdx` | 2019 | `awesome-quant` 已列 Archived |
| `pyalgotrade` | — | `awesome-quant` 已列 Archived |
| `autogen` | 2025-09-30 | 微软**已归档** |
| `soda-core` | — | Elastic-2.0，不能打包分发 |
| `mootdx` / `adata` / `qstock` | 2024-05 / 2025-12 / 2025-03 | 维护弱或停滞 |

**一个方法论**：**`pushed_at` 会骗人**。`backtrader` 的 `pushed_at` 是 2024-08 但默认分支最后提交 2023-04；`tushare` 显示 2024 但 2020-03 就停了。**正确指标 = 默认分支最后提交 + PyPI 最后发版，两条一起看。**

---

## 11. 速查：你想干什么 → 用哪个

| 我想… | 用这个 | 一句话 |
|---|---|---|
| 排雷（谁在造假/要破产） | **financetoolkit** | Beneish M + Altman Z + Piotroski F，一个包全有，离线可跑 |
| 看哪个假设最影响估值 | **SALib** | Sobol 方差分解 |
| 从年报挖土地年限/永续债条款 | **PyMuPDF**（纯文字）→ **MinerU**（表格） | 实测不需要 OCR |
| 抓 A股/港股/宏观/商品 | **akshare** + **baostock** 备份 | akshare 是唯一主源 |
| 抓美股财报 | **edgartools** | 459 个 release，最活跃 |
| 回测买点阶梯 | **bt** + **quantstats** | 200–300 行 |
| 组合优化 / Kelly | **Riskfolio-Lib** / **skfolio** | Riskfolio 直接支持 `kelly="exact"` |
| 结构化输出不崩 | **Instructor** / **Pydantic AI** | 把"静默 null"变成"带错误的重试" |
| 评测报告质量 | **Inspect AI** + **Langfuse** | 都可本地、MIT |
| 监控数据停更 | **dbt source freshness** 或自写 20 行 | GE/pandera 都不管时效 |
| 找更多工具 | **awesome-quant**（31,182★） | 19 个大类，含 Archived 分区 |
| 中文长篇文档 RAG | **LanceDB**（jieba）+ **LlamaIndex** | LanceDB 原生支持中文分词 |

---

## 12. 边界声明

1. **`web_search` 工具 HTTP 401 不可用**。本报告全部结论来自 GitHub Search API（10 次/分钟）、`raw.githubusercontent.com`、PyPI JSON API、`codeload` tarball、arXiv API。**覆盖边界是"有公开仓库或 PyPI 包"的项目**——博客、商业产品文档、微信公众号里的方案不在范围内。
2. **MinerU / Marker / Docling 均未本地实跑**（依据是官方 benchmark 表）。上手前建议用一份中文三线表年报做 A/B。
3. **XBRL 对 A股附注的覆盖为零**：附注（土地到期日、永续债条款、分部明细）本来就不在 XBRL 里，只有主表科目。**要附注只能读 PDF。**
4. 分块调研原文（78–250KB/份，共 268KB）在 `.planning/research/broad/`，含每个项目的原始探测脚本与 JSON 证据。
