---
title: 金融工具与开源生态调研（第二轮·跨领域）：从"缺工具"到"缺字段"
status: approved
category: research
created: 2026-12-10
last-reviewed: 2026-12-10
method: 6 个并行 Agent 分工调研 + 主控 PyPI/awesome-list 交叉验证
related: reports/208（AI 模仿大师赛道调研，本次不覆盖它）
---

# 金融工具与开源生态调研（第二轮·跨领域）

> **一句话结论**：**我们的问题不是"缺工具"，是"缺字段、缺口径守卫、缺门禁"。**
> 6 个 Agent 独立调研后收敛到同一个判断：**没有任何一个开源库能替我们解决核心问题**，
> 因为核心问题是「我们的库里根本没有永续债、受限现金、可转债、附注明细这些字段」——
> 这是数据采集缺口，不是算法缺口。
>
> **但有 7 件事值得抄，其中 3 件是"零依赖、今晚就能做"。**

---

## 0. 最该先做的三件事

| # | 做什么 | 补哪个洞 | 成本 | 证据强度 |
|---|---|---|---|---|
| **1** | **给 5 张表加"停更门禁"，接进 `vd.bat`，失败非零退出** | **⑥ `hk_price_daily` 停更 3 周无人知** | **20 行 + 半天** | 唯一一个**已经真实造成损失**的洞 |
| **2** | **升级 akshare → 用 `stock_fhps_detail_em` 重建分红、`stock_share_change_cninfo` 重建股本** | **① `dps` 只有最后一次分红** | **零新依赖（函数已在现装 1.18.81 里）** | r1 读了源码确认返回列就是"按报告期逐期" |
| **3** | **自写 `valuation_guard.py`（口径断言层）** | **⑨ 口径错配**（神华少数股东、北京银行永续债） | **半天** | r2 **本机实测复现了神华那个错**：simple EV 11,535.8 → strict EV 12,505.0，差 **8.40%，MATCH: True** |

---

## 1. 调研方法

| 项 | 情况 |
|---|---|
| **`web_search` 工具** | **HTTP 401（api key invalid）**，环境级故障。**6 个 Agent 全部未使用它** |
| 替代证据渠道 | GitHub Search API（10 次/分钟，**core API 全天 0/60**）、`raw.githubusercontent.com`（不占额度）、**PyPI JSON API（无限额）**、`codeload` tarball、arXiv API、各站 HTML |
| 分工 | 6 个 Agent 各查一块，全部要求「**每条结论必须附实际请求到的证据**」 |
| 交叉验证 | 主控独立跑了 59 个 PyPI 包探测 + `awesome-quant`（31,182★）分类地图 |
| 产物 | 6 份分报告共 **250KB**，位于 `.planning/research/broad/` |

**一个方法论收获**：r3 发现 **`pushed_at` 会骗人**。`backtrader` 的 `pushed_at` 是 2024-08-19，但默认分支最后提交是 **2023-04-19**；`pyfolio` 的 `pushed_at` 是 2023-12-23，默认分支最后提交是 **2020-07-15**（旁支提交刷新了时间戳）。**正确指标是「默认分支最后提交」+「PyPI 最后发版」两条一起看。**

---

## 2. 一个必须先知道的数字：10Y 国债已经变了

**r6 实测（2026-12-10，中债）：**

| 时点 | 10Y 国债 | 变化 |
|---|---:|---|
| 2026-11-02 | 1.6343% | — |
| **2026-11-26（我们报告用的）** | **1.5914%** | — |
| **2026-12-10（最新）** | **1.5245%** | **−7bp vs 我们用的** |

**影响**：我们 13 家里凡是用了「股息率 − 10Y 国债」算利差的（神华 229bp、宁沪、大秦、晨光…），**这些数字全部需要重算**。方向上股息利差**变宽了**（无风险利率降了），对高股息标的略有利。

**同时暴露**：我们的库里有 `fetch_bond_yield_curve.py`（614 行）和 `fetch_credit_spread_aa.py`，**但没跑、没进日常更新**——和 `hk_price_daily` 是同一个病：**不是没有采集能力，是采集完没人管它有没有停。**

---

## 3. 六块发现

### 3.1 数据源与数据工程（r1）

**Top 5：**

| # | 接入项 | 补哪个洞 | 成本 |
|---|---|---|---|
| 1 | 升级 akshare 1.20.76 + `stock_fhps_detail_em` / `stock_dividend_cninfo` / `stock_share_change_cninfo` | ① dps 只有最后一次分红 + 股本历史 | **极低（零新依赖）** |
| 2 | 5 张表加停更门禁，进 `vd.bat` | ⑥ 港股停更 3 周 | 低 |
| 3 | 抄 CNEquity 契约：`adj_factors` 独立表 + `daily_bars` 只存不复权 | ② 负价 + ③ 重复行 | 中 |
| 4 | 自建 `reconcile_rules` 表 + SQL runner（勾稽校验） | 勾稽空白 | 中 |
| 5 | 交易所 XBRL + Arelle | ⑤ 银行资本充足率 | 高 |

**五个推翻假设的实测结论：**

1. **`bank_fjcf_table_detail` 是假线索** —— 名字像"银行附表→资本充足率"，实际是**银保监行政处罚表**
2. **akshare 1137 个函数里 `xbrl`=0、`附注`=0、`capital_adeq`=0** —— ⑤ 确实**没有**免费结构化 API
3. **sqlmesh / pandera 都没有内置时效检查** —— 真正原生只有 `dbt source freshness` 和 `dagster FreshnessPolicy`
4. **`baostock` 没死** —— 匿名登录实探，最新交易日 **2026-12-10（当天）**，免费
5. **③④ 是我们自己的 bug** —— `business_breakdown` 的 type=1/2/3 很可能就是"按产品/按地区/按行业"三个维度并进一张表却没进主键

**最该避免：`tushare`** —— 开源仓库 **2020-03-04 就停更**；`dividend`/`income`/`balancesheet` 全锁 **2000 积分**，`hk_daily` **1000 元/年**。它把我们最缺的东西全放在付费墙后，却占了社区教程的绝大多数。

**一个安慰**：HuggingFace 上**没有任何**清洗好的 A股财务面板（搜到的全是 L2 tick/分钟线）。**A股不存在 Compustat 的开源替代——我们那个 25GB 库本身就是稀缺品。**

### 3.2 估值建模与财务分析（r2）

**Top 5：**

| # | 对象 | 为什么 |
|---|---|---|
| 1 | **`financetoolkit` 2.4.4**（MIT，5,617★，PyPI 2026-12-09） | 一个包覆盖 **Beneish / Altman（4 变体）/ Piotroski / Benford / Sloan / RIM / 合理 PB / DDM / EVA / Greenwald EPV / 蒙特卡洛 DCF**。**实测离线可跑，不需要 FMP API key** |
| 2 | **自写口径校验层 `valuation_guard.py`** | 已知错误里**没有一个是"算错公式"，全是"口径错了没人拦"** |
| 3 | 抄 alicexl `ttm.py` 的 **4-2 累加法** | 唯一针对 A股**累计数**的正确 TTM；`rolling(4).sum()` 对 A股是**错的** |
| 4 | **`benford_py` 0.5.0**（BSD-3） | 14 个检验函数，补上异常检测空白 |
| 5 | **`SALib` 1.6.0**（MIT） | 三档买点要的是方差分解（Sobol），不是拍脑袋设情景 |

**六个坑的裁决：**

| 坑 | 能否靠库 | 说明 |
|---|---|---|
| 少数股东权益 | ✅ 能 | FinanceToolkit 的 `get_enterprise_value_breakdown()` 把 `minority_interest` 列为**必填参数** |
| **永续债/AT1** | ❌ **必须自己写** | 417 个 .py 里 `perpetual` 出现 194 次，**166 次是永续增长率**，无一处把永续债当权益 |
| **受限现金** | ❌ 必须自己写 | — |
| **可转债稀释** | ❌ 必须自己写 | `convertible` 指向的是**债券定价器**（Tsiveriotis-Fernandes 三叉树），不是股权稀释；`treasury_share` grep **0 命中** |
| **TTM** | ❌ 必须自己写 | FinanceToolkit 实读 `helpers.py:1307` = `rolling(trailing).sum()`，只对去累计单季成立 |
| 周期股正常化 | ⚠️ 半自写 | GitHub 搜 `cyclically adjusted earnings normalized earnings` → **total=0** |

**根因一句话**：这 4 个不是数学问题，是**我们库里根本没这些字段**（实测 `balance_sheet` 55 列全列 + `raw_data` JSON 探键：无 `perpetual`/`restricted`/`convertible` 任何字段）。

**同名陷阱清单（很实用，避免装错）：**

| 包名 | 实际是什么 |
|---|---|
| `pydcf` | wheel **3,715 字节、0 个 .py**，是"Davis Chandrasekhar Fermi"**天体物理** |
| `dcf` | `pricer.py`/`payoffs.py`/`products.py` —— **衍生品定价器** |
| `rim` | "RIM between three spatial objects" —— **水文模型** |
| `fundamentalanalysis` | wheel 里只有一个 `__init__.py`，全文是"depreciated and greatly upgraded in the Finance Toolkit package" |
| `fscore` | `class TaskQueue` —— **异步任务队列** |
| `valuation`/`financial-modeling`/`beneish`/`altman`/`piotroski`/`sloan` | PyPI **全部 404** |

### 3.3 回测与组合优化（r3）

**TL;DR：验证三档买点，最省力是 `bt 1.4.1` + `quantstats 0.0.86`，MVP 3–5 人日、200–300 行。**

**六条硬结论：**

1. **「反推最优首档折扣」没有现成工具** —— `vectorbt`/`backtesting.py` 只做通用参数搜索。r3 给了算法：**先做折扣事件研究（按 `P_t/F_t − 1` 分桶算未来收益与回撤），再网格反推**，不依赖路径，最稳。
2. **A股 2015 起可做；A+H 做不了** —— 本地 `hk_price_daily` 只 203 只、130 只从 2020 年开始；**神华 H（01088）从 2021-04-16 才有，且有 `0.011 HKD` 这类脏点**。
3. **12 家 × 35% 上限 = 满仓 420%** —— 不先定义归一化/现金上限，组合回测结果没有意义。
4. **只有 RQAlpha 内置完整 A股规则**（T+1、涨跌停、100 股整手、停牌、印花税、分红再投），但**非商业许可**，且 CN/HK 不能同一回测混跑。
5. **`vectorbt` 要 pandas ≥3.0.3，与我们 2.3.3 冲突**，只能放独立研究环境。且是 Fair Code（Apache 2.0 + Commons Clause，**非 OSI**）。
6. **不要为 12 只股票上 zipline / nautilus / vnpy / Qlib** —— 它们解决的是生产级多市场事件引擎/ML 平台。

**确认死亡**：`pyfolio` 最后 PyPI 0.9.2 / **2019-04-15**，默认分支最后提交 **2020-07-15**。用 `pyfolio-reloaded`（0.10.3 / 2026-12-02）替代。`backtrader` 最后发版 **2023-04-19**。

### 3.4 财报文档解析与 RAG（r4）

**这是本轮价值最高的一块——它直接填上了我们最大的缺口（附注级信息）。**

| 维度 | 选择 | 依据 |
|---|---|---|
| PDF 解析 | **MinerU 4.4.3**（85,026★，Apache-2.0） | **两个立场相反的 benchmark 都把它排表格第一**：OmniDocBench TableTEDS **93.42**（Marker 65.77）；Marker 自家 OmniParseBench Tables **92.1**（Marker vllm 78.3、Docling 72.0） |
| 公告抓取 | **自家 `cninfo_adapter.py`（已有 645 行）+ 补 HKEXnews 薄封装（~80 行）** | 生态里最大 cninfo 库只 **32★/2023**；PyPI `cninfo` 停在 **2017-07-03**；HKEX 库最大 **1★** |
| 条款抽取 | **LLM structured output（Pydantic）+ 原文 substring 回查** | 开源"抽条款"项目最大 **3★**（全是玩具）；`paddlenlp` 停更于 2024-06-20 |

**四个问题的可解性（都定位到了具体页码）：**

| 问题 | 结论 | 证据 |
|---|---|---|
| **中国国贸 土地使用权到期日** | **✅ 能，最省事** | 答案不在表里，是 **p.55 承诺事项的一段纯文字**："租赁期限自 1998-10-01 起至 **2038-08-29** 止" → **PyMuPDF + LLM，0.5 人日，零模型** |
| **宁沪高速 特许经营权** | **⚠️ 部分能** | 年报只给"公路经营权-运营 **25-35 年**"区间（p.178）+ 净值 **368.8 亿**（p.139）；**精确到期日不在年报**（"2032" 全篇 0 命中），要补招股书 |
| **北京银行 永续债余额与票息** | **✅ 能，价值最大** | **p.243 给出全部 4 期票面利率 4.35 / 3.84 / 2.27 / 2.10%**；**p.244 永续债账面价值 89,990 百万元 = 899.9 亿**；白拿 **核心一级 8.37%（p.31，东财没有）** |
| **神华 分部 EBIT / 2027 产量** | **❌ 一半不能** | "EBIT" 全篇 **0 命中**（披露的是"分部利润总额"，煤炭 46,597）；**2027 产量指引不存在**（p.46 只有 2026 目标 3.302 亿吨）；且"2027"在年报里指的是**董事任期**（p.57）→ 正解是抓收购公告 + 研报 |

**三个关键意外发现：**

1. **不需要 OCR** —— 4 份 2025 年报全是 born-digital（11.3 / 35.2 / 24.6 / 30.2 万字，空页仅 9/0/3/0）
2. **`pdfplumber` 在目标表上实测 0 输出** —— 北京银行 p.243 永续债表 → `tables=0, cells=0`（该页明明有 241 竖边/675 横边）；神华 p.277 也是 0；宁沪 p.178 四列表被压成 2 列。**这是"必须上版面/VLM"的实测证据，不是理论担忧。**
3. **Docling 是"偏科"不是"差"** —— 拉丁文 born-digital 表 `tables_derived` **88.4** 反超 Marker fast 88.2，但多语种只 63.2、Text 只有 44.4 → **中文场景排除**

**r4 建议的路线**：先跑 **中国国贸**（半天、零依赖）把 `doc_clause` 表和"到期日 → 剩余年限"派生口径钉死，再上 MinerU 不返工。**北京银行排第二**（唯一"硬数字在表里 + 当前错 17% + 表恰好是 pdfplumber 会崩的那类"）。

### 3.5 Agent 框架与评测基建（r5）

**核心裁决：不值得换成正式框架。**

r5 实测我们的编排是薄壳（`wf_survey.js` 3.6KB，就是 `phase()` + 内联 prompt + `SCHEMA` + 落盘）。**5 个坑里 3 个（份数不齐 / 串稿 / 静默失败）靠约 150 行"不变量断言层"就能堵住**，换框架只解 1 个（并发槽）。

| # | 项目 | 命中坑 | 工时 |
|---|---|---|---|
| 1 | **自写 `invariants.py`**（`len(reports)==8`、`report.subject==task.subject`、非致命账本、`quote in source`） | 坑 3、4、2 | **0.5–1 天 / 0 依赖** |
| 2 | **Instructor 或 Pydantic AI** 校验层 | 坑 1（+2），Pydantic AI 另送 `max_concurrency` | 0.5 天 |
| 3 | **移植 ai-berkshire `evals/`**（26 条 rubric，MIT，零依赖） | 质量不可测 | 1–2 天 |
| 4 | **Inspect AI** 当评测运行器/CI | 方法论落地 | 1 天 |
| 5 | **Langfuse 自托管**（MIT core，Docker Compose） | 可观测性 | 1 天 |

**排除**：LangSmith（自托管原文 = "add-on to the **Enterprise** plan…contact sales for a license key"）、Braintrust（SaaS）、AutoGen（README 原文 "**now archived and no longer maintained by Microsoft**"，PyPI 近 180 天 0 发版）、`openai/evals`（最后 push 2026-04-14）。**Phoenix 是 Elastic-2.0**（非 OSI）。

**`evals/` 已经实现的三件事**（正是我们想要的）：
- **逐字引用反查**：`verify_quote()` 归一化后 substring，省略号分段按过半算；**并接成自纠错回路**——未通过让裁判重试，仍不过则自动降档
- **位置偏见**：`compare_reports_pairwise()` 并发跑 A/B 与 B/A 两轮，输出 `position_consistent`
- **裁判独立性**：3 组并行 + `--judge-panel` 跨家族 + 严格过半共识

**LLM-as-judge 的已知偏差**（r5 列了论文级证据）：position bias、verbosity bias、self-preference、**master-key token 可致 80% 假通过**、"可靠性≠有效性"、长文更不稳、多裁判不一定更好。

**一个很有用的行业分类**：MAST 论文 `2503.13657`（1,600+ 轨迹 / 7 框架）把 Agent 失败归纳为 **14 种模式聚成 3 类：系统设计 / Agent 间错位 / 任务验证**（κ=0.88）——**正是我们那 5 个坑的行业分类表。**

**本地反向证据**：我们的 `check_rework_guards.py` RG1–RG10 是**数据管线的 AST 静态检查，不覆盖 agent 工作流**（没有"8 份齐不齐"这类不变量）；`noqa: BLE001` 有 **261 处**、"非致命"有 **60 处**——**说明吞异常是被制度化的**，加 lint 规则治不了，必须靠"降级账本 + 关键路径禁止非致命"。

### 3.6 中国市场与宏观数据（r6）

**Top 5（按对估值的影响）：**

| # | 数据 | 为什么排这个位置 | 实测状态 |
|---|---|---|---|
| **1** | **国债收益率曲线（全期限）** | 股息利差、DCF 无风险利率——**13 家全部要重算**（见 §2，已差 7bp） | `bond_china_yield`（8 期限，**已有 614 行脚本**）、`bond_china_close_return`（**0.083Y~46Y 全曲线 + 即期/远期**）、`bond_zh_us_rate` 全通 |
| **2** | **商品日频（铜/金/焦煤/焦炭/螺纹 + LME 铜 + 上海金 + 现货基差）** | 神华、海螺、紫金的**营收预测分子** | `futures_main_sina("CU0"/"AU0"/"JM0"/"J0"/"RB0")`、`futures_foreign_hist("CAD")`（LME 铜）、`spot_hist_sge("Au99.99")`、`futures_spot_price_previous`（55 品种现货+基差）全通 |
| **3** | **LPR / 存款准备金率 / SHIBOR（+ 净息差爬虫）** | 北京银行的净息差、股息可持续性 | `macro_china_lpr`、`macro_china_reserve_requirement_ratio`、`macro_china_shibor_all` 全通；**净息差 akshare 无 → 爬 `nfra.gov.cn`** |
| **4** | **限售解禁日历** | A 股特有定价冲击，**数据自带解禁前后 20 日涨跌幅**，可直接做事件研究 | `stock_restricted_release_summary/detail/queue_em` 全通 |
| **5** | **两融（替代已断的北向）+ 龙虎榜/大宗/质押/股东户数** | 北向日频**永久性拿不到** | `stock_margin_sse/szse` 等全通 |

**三个"拿不到"（都做了端到端核实）：**

1. **北向资金 —— 2024-08-19 起永久改为季度披露。**
   抓 HKEXnews 页面原文：*"Starting from 19 August 2024, Stock Connect Northbound Shareholding information will only be available on a quarterly basis…"*
   数据侧逐条对上：`stock_hsgt_hist_em("北向资金")` 最后一条非空 = **2024-08-16**，第一条为空 = **2024-08-19**；4 个相关接口已整体下线。
   **⚠️ 不要把 0 当"零净买入"入库**，元数据里标 `northbound_daily = DISCONTINUED_2024_08_19`。**但季末持股市值仍可用**（2026-09-30 = 25,779 亿元）。

2. **煤价/水泥绝对价格 —— akshare 覆盖为零。**
   - 动力煤：`futures_main_sina("ZC0")` → **0 行**；`futures_zh_daily_sina("ZC0")` → 1760 行但**最后一根 K 线 2022-12-30**
   - `futures_spot_price_previous` 的 55 个品种里**没有动力煤、没有水泥**
   - `macro_china_construction_price_index`（建材价格）**止于 2024-11-26**
   - akshare 源码 `cons.py` 里还留着 `"水泥指数":"1003"`、`"煤炭指数":"1002"`，但 **`futures_xgx_index` 函数已被删除**
   - **替代**：日频景气用 `macro_china_energy_index` / `macro_china_construction_index`；**绝对价格必须爬 `cctd.com.cn` 和 `dcement.com`**（实测均 200），各 200~250 行
   - 顺带：**铜 TC/RC 加工费无任何免费源**

3. **银行净息差 / push2 站族 / 国家统计局**
   - **净息差在 akshare 全库 grep 0 命中** → 爬 `nfra.gov.cn`（实测 200）
   - **`push2.eastmoney.com` 整族不可用**（直连 `RemoteDisconnected`、代理 `ProxyError`）→ `stock_zh_a_st_em`、**`stock_hk_ggt_components_em`（港股通标的！）**、`stock_board_industry_*`、`index_zh_a_hist`、`stock_hk_spot_em` 全废；`push2his` / `datacenter-web` 正常
   - `macro_china_nbs_nation`：能读目录树但**取数返回空**

**港股通税务依据（r6 查到）**：**20% 红利税 = 财税〔2014〕81 号 + 财税〔2016〕127 号**。总额度 2016-08-16 已取消，现每日额度沪/深股通各 520 亿、港股通各 105 亿。**结算必须用「结算汇兑比率」（0.85274）而非「参考汇率」（0.8784，差 ~3%）。**

---

## 4. 交叉发现：六个 Agent 独立撞上的同一件事

| 判断 | 谁说的 | 具体 |
|---|---|---|
| **洞不在工具，在字段** | r1、r2、r4 | r2：「4 个坑不是数学问题，是我们库里根本没这些字段」；r1：「③④ 是自家 bug，没有开源项目能'接入'解决」；r4：「XBRL 里没有附注」 |
| **失败信号没人看** | r1、r6 | `hk_price_daily` 停更 3 周、`fetch_bond_yield_curve.py` 没跑、社融/CPI 接口静默止更 |
| **akshare 是唯一能用的主源，但要升级** | r1、r6 | 180 天内 112 次发版；我们装的是 1.18.81，最新 1.20.76 |
| **eastmoney push2 站族已废** | r1、r6 | r1 说 `bank_fjcf_table_detail` 假线索；r6 说 `stock_hk_ggt_components_em` 等全废 |
| **`pushed_at` 不可信** | r3（明确）、r1（tushare 假象） | tushare `pushed_at` 显示 2024 但 2020-03 就停更了 |
| **本地可跑的才是首选** | r5、r1 | r5 排除 LangSmith/Braintrust；r1 排除 soda-core（Elastic-2.0） |

---

## 5. 需要我裁决的三个矛盾

### 5.1 矛盾一：XBRL 到底该做还是该砍？

- **r1 说**：交易所 XBRL + Arelle 是免费路径里**唯一**能拿到附注级数据的
- **r4 说**：**XBRL 这条线应砍掉** —— A股 CAS taxonomy 解析器 GitHub 搜索 `total_count=0`，且**附注（土地使用权到期日/永续债票息/分部明细）本来就不在 XBRL 里**

**裁决：r4 对，砍 XBRL 主攻 PDF。** 理由：
1. XBRL 装的是**主表**（三大报表科目），而我们要的四样东西（土地使用权到期日、永续债条款、分部 EBIT、产量指引）**全是附注/管理层讨论**，XBRL 里没有
2. r4 已经在 PDF 里**实际找到了答案**（国贸 p.55、北京银行 p.243/244），成本 0.5–2 人日
3. r1 自己也把 XBRL 排在**第 5 位、成本"高"、且"未做 spike 前不能承诺 100% 可得"**

**保留的唯一例外**：银行**资本充足率**（若将来要全行业覆盖）。但那也可以先从 PDF 拿——r4 已经在北京银行 p.31 白拿到了 **8.37%**。

### 5.2 矛盾二：`docling` 到底行不行？

r4 自己的两个数据打架：拉丁文 born-digital 表 `tables_derived` **88.4（反超 Marker）**，但多语种只 63.2、Text 只有 44.4。
**裁决：中文场景用 MinerU，docling 只在纯英文/拉丁文财报（如我们做 ADP 那类美股）时考虑。**

### 5.3 矛盾三：我们之前反推的北京银行永续债，和年报真值差多少？

| 来源 | 永续债金额 | 可靠性 |
|---|---:|---|
| 我之前的"三路反推" | **878.31 亿**（CSMAR `A003112000`） | 反推，误差 17% |
| **r4 从 2025 年报 p.244 直接读** | **899.9 亿**（89,990 百万元） | **年报原文，硬数字** |
| 差 | **2.5%** | — |

**裁决：以 899.9 亿为准。** 同时 r4 拿到 **核心一级 8.37%（p.31）**，与我之前估的 8.59% 差 22bp——**这两个数都比我之前的反推更硬，`reports/204` 里相关段落应据此更新。**

---

## 6. 死项目清单（避免重复踩）

| 项目 | 最后活跃 | 结论 |
|---|---|---|
| `pyfolio` | PyPI 2019-04-15 / 默认分支 2020-07-15 | **死**，用 `pyfolio-reloaded` |
| `empyrical` | PyPI 2020-10-13 | **死** |
| `backtrader` | PyPI **2023-04-19** | **死**（`pushed_at` 2024-08 是假象） |
| `tushare` | 仓库 **2020-03-04** 停更 | **死 + 付费墙** |
| `fundamentalanalysis` | 2023-09-20 | **死**，官方指向 FinanceToolkit |
| `pytdx` | 2019 | **死**（`awesome-quant` 已列入 Archived） |
| `pyalgotrade` | — | **死**（Archived） |
| `autogen`（微软） | 2025-09-30，README 明写 **archived** | **死** |
| `pydcf` / `dcf` / `rim` / `fscore` / `valuation` / `beneish` / `altman` / `piotroski` / `sloan` | — | **名字骗人 / 不存在**（见 §3.2） |
| `soda-core` | 2025-09（duckdb 适配器） | **Elastic-2.0，不能打包分发** |
| `chromadb` | PyPI 2026-05-05（7 个月） | 放缓，可考虑 `lancedb`（2026-11-30，且原生支持 jieba 中文分词） |

---

## 7. 我们环境的现状（实测）

| 项 | 我们的 | 最新 | 差距 |
|---|---|---|---|
| Python 包总数 | **100 个** | — | 精简 |
| `akshare` | **1.18.81** | **1.20.76**（2026-12-09） | **落后 2 个次版本，180 天内差 112 个发版** |
| `scipy` | **未安装** | 1.16+ | 缺（组合优化/统计检验都要它） |
| `statsmodels` | **未安装** | 0.15.0 | 缺 |
| `langgraph` / `instructor` | **未安装** | 1.3.1 / 1.18.0 | 缺 |
| `pandas` | 2.3.3 | 3.1.2 | **落后一个大版本**（`vectorbt` 1.2.2 要求 ≥3.0.3，冲突） |
| `pdfplumber` | 0.11.11 | 0.11.11 | ✅ 已最新 |
| `duckdb` | 1.5.5 | 1.5.5 | ✅ 已最新 |
| `pydantic` | 2.13.4 | 2.14.4 | 略旧 |

---

## 8. 按「补哪个洞」重排的行动清单

把 6 份报告的推荐**按我们的实际缺陷重新组织**（而不是按工具类别）：

| 洞 | 现状 | 最省力的补法 | 成本 | 来源 |
|---|---|---|---|---|
| **⑥ 数据停更无人知** | `hk_price_daily` 停 3 周；`fetch_bond_yield_curve.py` 从没进日常 | **自建 20 行 `data_freshness` 表 + 进 `vd.bat` + 失败非零退出** | **半天** | r1、r6 |
| **① dps 只有最后一次分红** | 神华股息率被低估 51% | **升级 akshare + `stock_fhps_detail_em` + `stock_dividend_cninfo`** | **零依赖** | r1 |
| **⑨ 口径错配** | 神华少数股东漏 8.40%；北京银行永续债当普通股 | **自写 `valuation_guard.py`**（EV 含少数股东/永续债扣减/受限现金/TTM 断言） | **半天** | r2 |
| **⑦ 附注级信息全缺** | 国贸/宁沪土地年限、北京银行永续债、神华分部 EBIT 全缺 | **PyMuPDF 先跑国贸（半天）→ MinerU 补表格** | 0.5–2 人日/家 | r4 |
| **⑧ 宏观/商品全缺** | 10Y 国债过期 7bp；煤价/水泥价零覆盖 | **接 `bond_china_yield`（已有脚本）+ `futures_main_sina` 商品 + 爬 cctd/dcement** | 3 天 | r6 |
| **② `price_daily_qfq` 负价** | 复权价当主表 | **抄 CNEquity 契约：`adj_factors` 独立表 + `daily_bars` 只存不复权** | 中 | r1 |
| **③ `business_breakdown` 重复** | type=1/2/3 未进主键 | **加复合主键**（很可能是自家 bug，改 schema 即可） | **低** | r1 |
| **④ `report_type` 全 NULL** | 靠 `month(report_date)=12` 猜年报 | 抓取时解析报告类型 | 中 | r1 |
| **⑤ 银行资本充足率** | 字段拿不到（我们曾用产权比率冒充） | **PDF p.31 直接读（北京银行已验）**，不必上 XBRL | 低 | r4（否决 r1） |
| **⑩ Agent 不变量缺失** | 份数不齐/串稿/静默失败 | **自写 `invariants.py`（150 行）** | **0.5–1 天** | r5 |
| **⑪ 报告质量不可测** | 我们靠人审 | **移植 ai-berkshire `evals/`（MIT 零依赖）** | 1–2 天 | r5 |
| **⑫ 三档买点没回测过** | 从没验证 | **`bt` + `quantstats`，先做 A 股** | 3–5 人日 | r3 |

**排序逻辑**：先做「已经造成真实损失」和「零依赖」的，再做「需要新依赖/新工程」的。

---

## 9. 三个本报告无法回答的问题

诚实标注边界：

1. **MinerU / Marker / Docling 都没有本地实跑**（r4 明确说"未本地实跑"）。表格能力依据是官方 benchmark，不是我们自己的样本。**上之前必须用北京银行 p.243 那张表做一次 A/B。**
2. **交易所 XBRL 对银行资本充足率的实际打标覆盖率未知**（r1 说需要 spike）。
3. **港股通 20% 红利税的法规原件 URL 没拿到** —— r6 说文号可靠（财税〔2014〕81 号 + 财税〔2016〕127 号），但 `chinatax.gov.cn` 各路径 404/超时 + 所有搜索引擎验证码。**需要你在正常网络下补一次。**

另外一个**跨报告都提到的限制**：`web_search` 401 意味着**我们无法确认"是否存在但没被 GitHub/PyPI 收录的方案"**（比如某些博客文章、商业产品文档、微信公众号）。本调研的覆盖边界是**有公开代码仓库或 PyPI 包的项目**。

---

## 10. 附录：证据路径

| 文件 | 内容 |
|---|---|
| `.planning/research/broad/1-data.md`（33KB） | 数据源与数据工程，334 行 |
| `.planning/research/broad/2-valuation.md`（38KB） | 估值建模与财务分析，511 行 |
| `.planning/research/broad/3-backtest.md`（46KB） | 回测与组合优化 |
| `.planning/research/broad/4-docrag.md`（46KB） | 财报解析与 RAG，431 行 |
| `.planning/research/broad/5-agentinfra.md`（53KB） | Agent 框架与评测，447 行 |
| `.planning/research/broad/6-china-macro.md`（43KB） | 中国市场与宏观，369 行 |
| `.planning/research/broad/_probe/` | 6 个 Agent 的原始探针脚本与 JSON 证据 |
| `.planning/research/pypi.json` | 主控独立探测的 59 个 PyPI 包（版本 + 最近发版日期） |
| `.planning/research/map.json` | awesome-quant 等 10 组检索的 59 个项目 |
| `docs/reports/208_*.md` | **上一轮** AI 模仿大师赛道调研（本次未覆盖） |

---

## 11. 补录：r3 回执中的实测数据（主控已逐条复验）

> r3 的完整结论在 `broad/3-backtest.md`。以下四条是它回执里给出、且**我已在本地库逐条验证**的硬数据，其中第一条是原报告漏掉的**重大缺陷**。

### 11.1 ⚠️ 我们没有沪深300 —— 任何回测都无法与市场比较

| 代码 | 名称 | `price_daily_raw` 行数 |
|---|---|---:|
| **000300** | **沪深300** | **0** |
| **399300** | 沪深300（深证口径） | **0** |
| **510300** | 华泰柏瑞沪深300ETF | **0** |
| **510500** | 南方中证500ETF | **0** |
| 000905 | 中证500 | 6,697（1999-04-29 ~ 2026-12-10） |
| 000001 | 上证指数 | 8,710（1991-04-03 ~ 2026-12-10） |

**这意味着**：r3 设计的"三档 vs 一次买满"MVP，**能算绝对收益，但算不出超额收益/信息比率/相对回撤**——因为没有基准。`index_valuation` 表只有 PE/PB/股息率，**不能替代总收益指数**。

**补法（成本低）**：`akshare` 有 `index_zh_a_hist("000300")`，但 **`push2.eastmoney.com` 整族已废**（见 §3.6）。可用替代：`stock_zh_index_daily("sh000300")`（新浪源）或 `index_zh_a_hist` 走 `push2his`（r6 确认 `push2his` 正常）。**约 30 行，半小时。**

### 11.2 `price_daily_qfq` 的负价规模

**241,544 行负价 / 17,643,218 总行 = 1.37%**

对回测的实际影响：**任何按「复权价 × 股数」算市值的路径，在这 1.37% 的行上会得出负市值。** 这印证了 r1 的判断（把复权价当主表是根因），也说明回测必须用 `price_daily_raw` + 独立分红/送转表自己算复权。

### 11.3 神华 H（01088）前 8 个交易日数据损坏

| 项 | 值 |
|---|---|
| 数据起点 | **2021-04-16** |
| 总行数 | 1,383（至 2026-12-08） |
| **异常值** | 2021-04-16 **0.071**、04-22 **0.031**、04-23 **0.011**、04-29 **0.051**、05-06 0.451、05-07 0.671、05-13 0.711、05-14 0.691 |

**神华 H 当年实际价格 15–20 HKD 量级，`0.011` 是不可能的。** 这是 `hkfqkline` 前复权在序列起点处的复权因子爆炸，**不是真实价格**。

**结论**：`hk_price_daily` 是**前复权**序列（与 `price_daily_raw` 不复权不一致），且**序列头部不可用**。任何用 H 股做的 A/H 溢价时间序列分析，必须：
1. 剔除前 N 个交易日（建议 **≥ 20 个**，本例到 2021-05-14 才正常）
2. 或改用腾讯 `qt.gtimg.cn` 的**不复权**快照重建

### 11.4 回测侧两条补充

- **`Riskfolio-Lib 7.4.1` 是少数直接支持 Kelly 的库**：`optimization(..., kelly="exact")`，且支持**每资产/分组仓位上限、turnover、tracking error、风险平价/风险预算**。我们报告里出现过"凯利赔率横评"但无代码——这个库能补上。代价：依赖重，`vectorbt>=0.28` 会拉 pandas 3，**必须独立研究环境**。
- **`RQAlpha 6.5.1` 的许可要当心**：PyPI 标 Apache-2.0，但**源码明确写着"商业用途/法人任何目的使用需米筐授权"**。它是唯一内置完整 A股规则（`stock_t1=True`、涨跌停、`round_lot`、停牌、印花税、`dividend_reinvestment`）的引擎，**但只能用于内部研究、不能随产品分发**。

### 11.5 一句话

**r3 的裁决是：值得做，但先做「A股 2015–2026、12 只、三档 vs 首档一次买满」的 3–5 人日 MVP；A+H 联合回测被港股数据卡住（神华 H 只到 2021-04 且头部损坏）；"反推最优首档折扣"必须自己写 PIT 估值 + 网格，完整可信版约 1.5–2 周。**

**它没有直接给年化收益数字，理由我认同**：PIT 公允价序列和 12 家公司名单尚未冻结，硬跑会制造伪精确。
