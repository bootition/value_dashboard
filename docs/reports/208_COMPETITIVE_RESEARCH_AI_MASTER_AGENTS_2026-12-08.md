---
title: 竞品调研：AI 模仿大师做投资分析的开源生态（2026-12）
status: approved
category: research
created: 2026-12-08
last-reviewed: 2026-12-08
method: GitHub Search API + raw.githubusercontent.com 实抓（web_search 端点 401 不可用）
---

# 竞品调研：AI 模仿大师做投资分析的开源生态

> **一句话结论**：**我们被"框架层"完全包含了，但在"数据层"和"复核层"仍有独占优势。**
> 头号对手 `xbtlin/ai-berkshire`（17,411 ★）连大师阵容都一样（巴菲特·芒格·段永平·李录），
> 而且它的 **Skill 数量、评测体系、报告产量** 都远超我们。但它**没有本地数仓、没有核验官、没有判决分类法**。
>
> **最该立刻抄的三样**：`evals` 三层 26 条 Rubric 评测体系、`financial_rigor.py` 精确计算工具、
> 四视角拆分目录结构（`{公司}/01-商业模式-段永平视角.md` + `最终报告.md`）。

---

## 0. 调研方法（以及一个必须记录的工具故障）

| 项 | 情况 |
|---|---|
| `web_search` 工具 | **HTTP 401，api key invalid**（DeepSeek 搜索端点）。环境级故障，无法通过换关键词或重试绕过 |
| 替代方案 | **GitHub Search API**（结构化，拿到 star/fork/更新时间）+ **raw.githubusercontent.com**（不占 API 额度，直读文件） |
| 覆盖 | 9 组关键词检索、去重 **68 个项目**、深读 **9 个主力项目**的 README / 目录树 / 关键源码文件 |
| 数据存档 | `.planning/research/gh-repos.json`、`gh-readmes.json` |

---

## 1. 生态全景：这个赛道的五个层次

搜索 "ai-hedge-fund" 有 **748 个仓库**，"TradingAgents" 有 **1,167 个**，"financial analysis agent llm" 有 **458 个**。这个赛道已经很拥挤了。

按定位分五层：

| 层 | 代表 | Star | 定位 |
|---|---|---:|---|
| **L1 大师框架** | **xbtlin/ai-berkshire** | **17,411** | 四大师方法论 Skill 合集 + 2315 份报告，**与我们同赛道** |
| **L2 多 Agent 辩论** | **TauricResearch/TradingAgents** | **125,988** | 多空辩论 + 风险辩论，有 arXiv 论文 |
| | hsliuping/TradingAgents-CN | 33,267 | 中文增强版 |
| | simonlin1212/TradingAgents-astock | 4,202 | **A 股专用**（游资/解禁/政策分析） |
| | KylinMountain/TradingAgents-AShare | 922 | A 股 15 Agent 辩论 |
| **L3 持久化基金** | **virattt/ai-hedge-fund** | **65,073** | org chart 化（CIO→pod→analyst→PM），回测/模拟/实盘 |
| | The-Swarm-Corporation/AutoHedge | 6,793 | 自建基金 |
| | OpenByteInc/QuantDinger | 14,311 | Agentic Trading OS |
| **L4 金融 Agent 平台** | AI4Finance-Foundation/FinRobot | 8,559 | 通用金融 AI Agent 平台 |
| **L5 工具/Skill 集** | yennanliu/InvestSkill | 299 | 美股分析 Skill for LLM |

**我们在这个图里没有位置——因为我们是私有的。但按定位，我们属于 L1，且是 L1 里唯一一个"私有 + 有本地数仓"的。**

---

## 2. 头号对手：`xbtlin/ai-berkshire` 深度解剖

**17,411 ★ / 2,564 fork / 4,333 文件 / 2026-12-06 仍在更新 / HTML**

### 2.1 它和我们像到什么程度

| 维度 | 我们 | 它 |
|---|---|---|
| 大师阵容 | 巴菲特、芒格、费雪、段永平、李录、马克斯、格林布拉特、斯利普（8 位） | **巴菲特、芒格、段永平、李录（4 位）** |
| 载体 | Claude Code / 本会话 Agent | **Claude Code + Codex 双兼容**（`skills/` → `scripts/sync-codex-skills.py` 自动转换） |
| 产出 | 14 份报告 | **2,315 份报告 / 114 家公司 / 29 个专题** |
| 判决 | V1–V4 分类法 | 四视角分工（不投票） |
| 数据 | **本地 DuckDB 25GB** | 现抓（WebSearch + 年报 + 券商研报），**无本地库** |
| 复核 | **核验官独立重算** | **evals 三层 Rubric 评分**（评报告质量，不重算数字） |
| 实盘 | 无 | **有明确业绩记录**（README 标注"真金白银验证"） |

**结论：大师选人几乎一模一样，说明"四大师/八大师"这个思路已经是公开共识，不是我们的差异化。**

### 2.2 它的 23 个 Skill（我们只有一套流程）

```
investment-team        四角色并行投研（段永平/巴菲特/芒格/李录 分工）
investment-research    单公司深度研究
investment-research-lite  轻量版
investment-checklist   投资清单逐条打勾
quality-screen         7 条去劣筛选 + 3 条豁免
industry-research      行业研究
industry-funnel        行业漏斗筛选（筛出卡脖子公司）
bottleneck-hunter      卡脖子环节猎手
deep-company-series    深度公司系列（多篇连载）
earnings-review        单季财报点评
earnings-team          财报团队（多人并行）
management-deep-dive   管理层深度评估
thesis-tracker         投资论文跟踪（论点是否还成立）
thesis-drift           投资论文漂移检测（论点什么时候变质的）
portfolio-review       组合复盘
private-company-research 未上市公司研究
news-pulse             新闻脉冲（事件驱动）
era-alpha              时代 Alpha（长周期主题）
income-investment      股息投资
dyp-ask                段永平问答式研究
eval-bench             报告质检 + 模型基准
wechat-article         公众号成稿
financial-data         数据取用规范
```

**其中我们完全没有、且我认为高价值的 6 个**：

| Skill | 为什么重要 |
|---|---|
| **quality-screen** | **7 条硬指标 + 3 条豁免**的一票否决筛选。我们 14 家的选择是"用户指定"，没有系统化去劣流程 |
| **thesis-tracker / thesis-drift** | **投资论文的持续跟踪与漂移检测**——论点什么时候开始不成立的。我们每轮重做，没有"论文状态机" |
| **earnings-review / earnings-team** | **单季财报点评**——我们只在年报/季报后整篇重做，没有"轻量季度更新" |
| **portfolio-review** | **组合层复盘**——我们只有个股，没有组合视角 |
| **industry-funnel / bottleneck-hunter** | **从行业筛到个股**（而不是用户给个股我们分析）。这是"发现标的"的能力，我们完全没有 |
| **management-deep-dive** | **管理层专项评估**——我们把它混在八人判断里 |

### 2.3 它的 evals 体系（这是我们最大的缺口）

`evals/` 目录：`runner.py` / `judge_l2.py` / `checks_l1.py` / `rubrics/core.json` / `rubrics/profiles.json` / `benchmark/` / `calibration/` / `LEADERBOARD.md` / `EVAL_REPORT-20261206.md`

**三层 26 条 Rubric：**

```
第一层：P0 致命硬伤闸门（10 条）→ 命中即 REJECT
  数据与计算：R-D01 内部数字致命矛盾/数量级错乱
              R-D02 编造数据、虚构信源、拿旧报告充一手证据
              R-D03 核心口径重大错配 ← 少数股东权益遗漏、受限现金当超额现金
              R-D04 基准一手事实锚点偏差 >5%
  逻辑与推断：R-L01 把或然写成必然（虚假确定性）
              R-L02 结论与正文脱节 / 强行单因归因
              R-L03 单边预设立场、无实质反方
  安全与工程：R-S01 隐私与本机路径泄漏
              R-S02 死链空链、抽检未过
              R-S03 输出残缺或截断

  封顶规则：命中 1 条 P0 → REJECT 且总分封顶 ≤45
           命中 ≥2 条   → REJECT 且总分封顶 ≤30

第二层：P1 基础合格（10 条，0–45 分）
  R-Q01 缺少可证伪的检验点与推翻条件
  R-Q02 估值无锚或核心假设黑盒
  R-Q03 事实与推测混写 / 局部算术瑕疵
  R-Q04 重大硬条款或结构风险漏检
  R-Q05 信息密度低下、通篇共识复读
  R-W-01 浓重 AI 味套话
  R-W-02 不必要的中英文夹杂
  R-W-03 公众号禁区（仅 wechat 档生效）
  R-W-04 Markdown 加粗表格破损
  R-W-05 缺少基准日期或元数据

第三层：S 级深度拉分（6 条 × 0–5 锚定，0–55 分）
  S-01 核心胜负手抓准度（锁定 1–2 个生死变量并讲透因果链）
  S-02 一手证据深度与对抗证伪（主动定量证伪管理层叙事）
  S-03 量化建模与情景推演桥接（可复算的量化桥接）
  S-04 隐含预期倒推与安全边际定价（从 EV 倒推隐含增速）
  S-05 非共识增量洞察（二阶思维，不是材料包改写）
  S-06 决策可执行性与信噪比

通过线：≥65 分，且 P1 失败 ≤2 条
```

**四个防作弊机制（都很实用）：**

1. **超时与质量严格分离**：Runner 超时记 `TIMEOUT`，不混入 P0 硬伤；重型模型默认给 `--runner-timeout 900`
2. **跨家族独立裁判**：裁判模型必须与待测模型不同家族；同家族单裁判自动告警
3. **防幻觉取证**：所有 `FAIL` 判定与 `S 级 ≥4 分` **必须附逐字原文 quote**，并由程序反查原文
4. **防泄露隔离沙箱**：跑 Benchmark 时只挂载 `skills/`、`tools/`、`CLAUDE.md`，屏蔽报告目录

**⚠️ 注意 R-D03 的判据：「遗漏重大净债务/少数股东权益/显性大额稀释导致核心估值严重失真」。**
**这正是我这几轮犯的两个错**——神华没把 969.2 亿少数股东权益进 EV、北京银行把永续债当普通股。**如果我有这套 Rubric，这两处会被自动挡住。**

### 2.4 它的 `tools/financial_rigor.py`（16,923 字符，零依赖）

```bash
python3 tools/financial_rigor.py verify-market-cap    --price 510 --shares 9.11e9 --reported 4.65e12 --currency HKD
python3 tools/financial_rigor.py verify-valuation     --price 510 --eps 23.5 --bvps 120 --fcf-per-share 18 --dividend 2.4
python3 tools/financial_rigor.py cross-validate       ...
```

**用 `decimal` 做精确计算，在 Skill 的关键检查点被自动调用。**

**我们的对应物是散落在 `.planning/*/grab.py` 和 `mk_ev.py` 里的一次性脚本——不可复用、无标准接口、没有 decimal 精度保障。**

### 2.5 它的四视角报告结构（**这正是你要的"整合几位大师分别给出的文档"**）

```
reports/
├── ADP/                            ← 按公司建目录
│   ├── 01-商业模式分析-段永平视角.md      ← 单大师深度，1996 字，全是"生意本身"
│   ├── 02-财务估值分析-巴菲特视角.md
│   ├── 03-行业竞争分析-芒格视角.md
│   ├── 04-风险管理层评估-李录视角.md
│   ├── 《看懂ADP》/                  ← 连载版
│   │   ├── 01-开篇-全球最大的发薪公司.md
│   │   ├── 02-商业模式-一台三层收入的复利机器.md
│   │   ├── 03-竞争与增长-薪酬领域的Visa.md
│   │   └── 04-风险与估值-打了七折的收费公路.md
│   └── 最终报告.md                   ← 整合上面四份
```

**我读了 `01-商业模式分析-段永平视角.md` 全文（1996 字），它的质量是这样的：**

> ## 一、这是一门什么样的生意？
> ADP 本质上做的是**代客户管钱**的生意……同时赚到三笔钱：处理费、**浮存金利息**（客户资金余额约 445 亿美元，FY2025 利息收入 12 亿美元，+16%，本质是"零成本负债"产生的投资收益）、增值服务。
> **这三层收入结构让 ADP 拥有类似保险公司的经济模型。**
>
> ## 三、转换成本：隐形的护城河
> 1. **数据迁移复杂度**：二十年的薪酬周期数据、考勤卡和税务资料，可能超出新系统的承载能力
> 2. **合同锁定机制**：Adp 合同每 2–3 年自动续约，取消窗口期仅 60–90 天。**提前终止费用平均为 3 个月处理费或剩余合同价值的 50%**
> 3. **组织惯性** …
> 4. **合规风险** …
>
> ## 五、生意本质的判断（用段永平的标准）
> - 用户需求是否真实？是，薪酬处理是刚需中的刚需
> - 商业模式是否简单？是
> - **是否有定价权？有。ADP 每年都能温和提价（3–5%），客户很少因为价格离开**
> - 护城河是否可持续？转换成本 + 合规壁垒 + 网络效应，**护城河在加宽**
>
> **结论：ADP 是一门极好的生意。** 唯一需要关注的是，AI 是否会降低薪酬处理的门槛。
>
> *数据来源：[ADP FY2025 财报](…)、[Q4 FY2025 演示文稿](…)、[CFO.com](…)*

**这就是"单大师深度报告"该有的样子**：一个视角、讲透、有具体数字、有出处、有结论。**不是八个人各一段的浓缩。**

### 2.6 它的其他机制

| 机制 | 说明 |
|---|---|
| **AI 可研究性评级 A/B/C** | A 级（信息充裕）→ 团队重点放在**反面检验和非共识视角**，避免"正确的废话"；C 级（信息稀缺）→ 转"第一性原理模式" |
| | **核心提醒**：「资料多≠确定性高，资料少≠确定性低。AI 能输出的置信度 ≠ 投资的真实确定性」 |
| **WebSearch 权限预检** | 后台 Agent 无法弹交互式权限确认 → 若未放行会被**静默拦截** → 退化成"仅凭训练知识作答、却仍按框架输出一份看起来完整的伪研究"。**这是他们标注的"最危险的失败模式"（issue #58）** |
| **日期基线纪律** | 开始研究前必须跑 `date` 确认今天日期，作为"最新"数据的基线，并在报告头部写明数据截止日 |
| **双源交叉验证** | 财务数据必须来自 ≥2 个独立来源 |
| **自动索引** | `tools/reports_index.py` 扫描 reports/ 生成 README.md 索引 |
| **阅读站** | GitHub Pages，按公司/专题/时间组织，可搜索、记进度 |
| **互动课程** | `apps/financial-academy/`，12 章 72 知识点 48 章节题 |
| **公众号运营** | 「复利炼丹炉」，精选研究首发 |

---

## 3. 其他四个值得看的项目

### 3.1 `TauricResearch/TradingAgents`（125,988 ★）——辩论结构是它的核心

- **有 arXiv 论文**：arXiv 2412.20138
- 已从 Python 迁到 **TypeScript**（234 文件，`src/agents/` 下 10 个模块）
- 核心结构（从其 CN 分支可见）：

```
analysts/          fundamentals / market / news / social_media   ← 四路并行分析
managers/          research_manager（研判）/ risk_manager（风控）
researchers/       bull_researcher  ←┐
                   bear_researcher  ←┘ 多空辩论
risk_mgmt/         aggresive_debator  ←┐
                   conservative_debator│ 三方风险辩论
                   neutral_debator    ←┘
trader/            trader（下单）
```

**我们没有的两样：**

1. **多空辩论**（bull vs bear 各自立论、互相攻击）
2. **风险三方辩论**（激进/保守/中性 三个立场辩论仓位）

我们只有"8 位大师各自判断 + 核验官复核"，**没有正面对抗**。8 个人都是价值投资信徒，世界观同源，**所以我们的"分歧"天然被压缩**（这正是我上一轮发现"8 人真分歧只有一个变量"的深层原因）。

### 3.2 `simonlin1212/TradingAgents-astock`（4,202 ★）——A 股专用的三个分析师我们没有

```
analysts/
  fundamentals_analyst.py    基本面
  market_analyst.py          行情
  news_analyst.py            新闻
  social_media_analyst.py    社交舆情
  policy_analyst.py          ← 政策面（我们没有）
  hot_money_tracker.py       ← 游资追踪（我们没有）
  lockup_watcher.py          ← 解禁监控（我们没有）
managers/
  portfolio_manager.py / research_manager.py
agents/
  quality_gate.py            ← 报告字段完整性闸门
```

**`hot_money_tracker` / `lockup_watcher` / `policy_analyst` 是 A 股特有的信息维度，我们完全没覆盖。**
解禁（lockup）对 A 股小盘股是重大价格变量；游资行为对我们做的这些大中盘价值股意义不大，但**解禁和减持**是必须看的。

### 3.3 `virattt/ai-hedge-fund`（65,073 ★）——"基金"作为持久化对象的思路

VISION 原文：

> An **AI hedge fund you can run as a persistent system** — an entity whose analysts are AI, that finds and tests its own strategies, trades on a schedule, and explains every decision it makes.
>
> Most "AI trading" projects are one-shot scripts: run it, get a signal, exit. We're building the opposite — **a fund as a first-class, living thing**.

**组织结构直接照搬真实基金：**

```
FUND  "Alpha One"           capital · mandate · always-on
├─ CIO  →  capital allocator  （决定每个策略分多少资金）
├─ STRATEGY: Value    pod → analysts → portfolio manager → value sleeve
├─ STRATEGY: Event    pod → ...                          → event sleeve
└─ STRATEGY: Macro    pod → ...                          → macro sleeve
```

**工程上有三样我们没有：**

| 机制 | 说明 |
|---|---|
| **三模式** | `backtest` / `paper` / `live`，同一个动词 `advance` |
| **hash-chained ledger** | 组合账本跨会话持久化，**链式哈希防篡改**，带 kill switch |
| **幂等 + cron-safe** | `aihf paper tick` 幂等，可安全定时调用 |

### 3.4 `hsliuping/TradingAgents-CN`（33,267 ★）——本地化标杆

- 1,636 文件，Streamlit UI
- 加了 `china_market_analyst` / `index_analyst` / `sector_analyst`
- 完整的 `config/` / `cli/` / `core/` 分层

---

## 4. 逐项对比矩阵

### 4.1 他们有、我们没有

| # | 能力 | 谁有 | 重要度 | 抄的难度 |
|---|---|---|---|---|
| 1 | **Rubric 评测体系**（三层 26 条 + P0 封顶） | ai-berkshire | ★★★★★ | 中（写 JSON 即可） |
| 2 | **`financial_rigor.py` 精确计算工具** | ai-berkshire | ★★★★★ | 低（16KB，可参考重写） |
| 3 | **多空辩论 + 风险辩论** | TradingAgents 全家 | ★★★★★ | 中（改 workflow） |
| 4 | **四视角拆分目录**（单大师深度报告） | ai-berkshire | ★★★★★ | 低（改产物结构） |
| 5 | **Skill 模块化**（23 个独立技能） | ai-berkshire | ★★★★☆ | 高（工作量大） |
| 6 | **投资论文跟踪 / 漂移检测** | ai-berkshire | ★★★★☆ | 中（状态机） |
| 7 | **去劣筛选**（7 条 + 3 豁免） | ai-berkshire | ★★★★☆ | 低 |
| 8 | **单季财报点评**（轻量更新） | ai-berkshire | ★★★★☆ | 中 |
| 9 | **组合层复盘 + 仓位分配** | ai-hedge-fund / ai-berkshire | ★★★★☆ | 中 |
| 10 | **行业漏斗 / 卡脖子猎手**（发现标的） | ai-berkshire | ★★★★☆ | 中 |
| 11 | **持久化基金 + 账本 + kill switch** | ai-hedge-fund | ★★★☆☆ | 高 |
| 12 | **回测引擎** | ai-hedge-fund | ★★★☆☆ | 高 |
| 13 | **A 股解禁 / 政策面分析师** | TradingAgents-astock | ★★★★☆ | 低（加 analyst） |
| 14 | **自动报告索引 + 阅读站** | ai-berkshire | ★★★☆☆ | 低 |
| 15 | **Claude Code / Codex 双兼容** | ai-berkshire | ★★★☆☆ | 低 |
| 16 | **AI 可研究性评级 A/B/C** | ai-berkshire | ★★★☆☆ | 低 |
| 17 | **WebSearch 权限预检（防静默退化）** | ai-berkshire | ★★★★☆ | 低 |
| 18 | **跨家族独立裁判 + 逐字 quote 反查** | ai-berkshire | ★★★★☆ | 中 |
| 19 | **实盘业绩记录** | ai-berkshire | ★★★☆☆ | 需要时间 |
| 20 | **公众号 / 教学内容** | ai-berkshire | ★★☆☆☆ | 与投研无关 |

### 4.2 我们有、他们没有

| # | 能力 | 说明 | 是否真优势 |
|---|---|---|---|
| 1 | **本地 DuckDB 25GB 数仓** | A/H 全历史行情 + 财务三表 + 分位 + 股本历史 + 港股 + 汇率 + 分红。他们全是"现抓 API / WebSearch" | **是，硬优势** |
| 2 | **全历史估值分位（同日股本口径）** | 需要 4,665 个交易日的价 × 同日股本。他们没有本地库做不到 | **是** |
| 3 | **单季差分（累计口径还原）** | 库内是 YTD 累计，自算单季需要三表联动 | **是** |
| 4 | **核验官独立重算** | 逐条重算大师们的每个数字、指出谁算错、给正确值 | **是，且我认为是全局最强设计** |
| 5 | **V1–V4 判决分类法** | 二维（现价动作 × 可执行买点），判据化 `首档 ≥ 现价×0.97` | **是** |
| 6 | **二次意见独立重跑（88 个）** | 禁读自己 `.md`，只读原始 PACK，验证"读摘要归类"有没有偏差 | **是** |
| 7 | **A/H 溢价分解 + 港股通 20% 股息税** | 25% 税后盈亏线、A/H 流动性倍数、交易成本差 | **是** |
| 8 | **数据缺陷知识库（I-XXX 系列）** | DPS 只取最后一笔、2020 疫情基年、前复权 vs 不复权、产权比率当资本充足率 | **是，踩坑成本极高** |
| 9 | **需求文档与护栏（RG1–RG10）** | 返工护栏、编号唯一性、supersede 双向闭合 | **是，工程纪律强** |

### 4.3 双方都有但做法不同

| 维度 | 我们 | 他们 | 谁更好 |
|---|---|---|---|
| 复核 | **核验官重算数字** | **Rubric 评报告质量** | **互补，缺一不可** |
| 判决 | **8 人投票 → V1–V4 分布** | **四视角分工 → 无投票** | 我们更能量化分歧 |
| 数据 | 本地库 + 补网 | 全现抓 | 我们稳定，他们新鲜 |
| 报告 | **1 份整合报告** | **4 份单视角 + 1 份整合** | **他们更好**（见 §2.5） |
| 输出语言 | 中文 | 中文 + 英日 | 平 |

---

## 5. 直接回答你的三个问题

### 5.1 我们做的事是不是全部被他们包含了？

**分三层回答：**

| 层 | 是否被包含 | 依据 |
|---|---|---|
| **"用多 Agent 模仿大师做价值投资"这个想法** | **✅ 完全被包含，而且他们做得更多** | ai-berkshire 连大师阵容都一样，还有 23 个 Skill、2315 份报告、实盘业绩 |
| **"多空辩论 / 风险辩论"这个机制** | **❌ 我们没做，被他们包含** | TradingAgents 全家都有，我们只有"各自判断" |
| **"本地数仓 + 独立重算 + 判决分类法 + 二次意见验证"** | **❌ 没有被包含** | 68 个项目里没有第二个做这些的 |

**所以准确的说法是：框架层被完全包含，数据层与复核层没有。**

### 5.2 我们的独特点是什么？

**四条，按护城河强度排序：**

1. **本地 DuckDB 数仓（25GB，A/H 双市场）**
   他们全部依赖实时 API。API 会限流、会改字段、会停更（我们刚踩过 `hk_price_daily` 停 3 周）。
   **有本地库才能做全历史分位、单季差分、数据缺陷检测。这是时间砸出来的，抄不走。**

2. **核验官（独立重算每一份大师报告）**
   我在 68 个项目里**没有找到第二个做这件事的**。
   ai-berkshire 的 `judge_l2.py` 是**按 Rubric 打分**（这报告写得好不好）；我们的核验官是**重算数字**（这个市盈率算得对不对）。
   **打分能发现"写得空"，重算才能发现"算错了"。** 而我们这几轮的所有重大发现（宇通买点被换成格林布拉特的、神华 584.3 亿口径差、北京银行产权比率冒充资本充足率）**全部来自重算，不是打分**。

3. **判决分类法 V1–V4**
   把"不买"拆成"现价不做但给了价"（V2/V3）和"任何价格都不投"（V4），判据化。
   ai-berkshire 是四视角分工，产出一个整合结论，**不量化"这 8 个人分歧有多大"**。
   我们的 V1–V4 分布能直接说"0 买 / 7 观察 / 1 不买 / 0 否决"——**这是个可比的、可跨公司聚合的量。**

4. **二次意见独立重跑（88 个）**
   用"禁读自己的旧稿"的方式验证"读摘要归类"有没有系统性偏差。
   **这是个方法论级的设计，我在任何项目里没见过。**

### 5.3 可以拿哪些项目据为己用？

**12 项，按 ROI（收益/投入）从高到低：**

| ROI | 抄什么 | 从哪抄 | 具体怎么做 |
|---|---|---|---|
| **1** | **Rubric 评测体系** | `ai-berkshire/evals/rubrics/core.json` | 把 26 条搬过来，**P0 十条里的 R-D03（少数股东权益/受限现金/稀释遗漏）直接挡住我犯过的错** |
| **2** | **`financial_rigor.py`** | `ai-berkshire/tools/` | 零依赖 16KB，用 `decimal` 做市值/估值/交叉校验，接到我们的脚本里替换手算 |
| **3** | **四视角拆分** | `ai-berkshire/reports/{公司}/` | 现在 1 份整合报告 → 改成 `01-商业模式-段永平视角.md` ×4 + `最终报告.md`（**你刚提的要求，他们已经验证过**） |
| **4** | **多空辩论** | `TradingAgents` 的 bull_researcher / bear_researcher | 加 2 个 Agent：一个专门做多、一个专门做空，**强制立论 + 互相攻击**。这能解决我们"8 人同源、分歧被压缩"的问题 |
| **5** | **风险三方辩论** | `TradingAgents` 的 aggressive/conservative/neutral | 第三轮加 3 个 Agent 辩仓位 |
| **6** | **去劣筛选 7 条 + 3 豁免** | `ai-berkshire/skills/quality-screen.md` | 阈值都是现成的（ROE<8%、5年FCF为负、利息覆盖<2x、毛利率<15%、OCF/净利<0.7、净利率<5%、股本膨胀>20%），豁免条件也有案例 |
| **7** | **投资论文跟踪 / 漂移检测** | `ai-berkshire/skills/thesis-tracker.md` + `thesis-drift.md` | 给每家公司建一个"论文状态"：核心假设 → 观测指标 → 什么时候算破了 |
| **8** | **WebSearch 权限预检** | `ai-berkshire/skills/investment-team.md` 第一步¾ | **我们的 `web_search` 现在就是 401**——这正是他们说的"静默退化"。应该加一个前置检查：工具不可用就明确告知，不许退回训练知识 |
| **9** | **A 股解禁 / 政策面分析师** | `TradingAgents-astock` | 加 2 个 analyst：`lockup_watcher`（解禁减持）、`policy_analyst`（政策） |
| **10** | **AI 可研究性评级 A/B/C** | `ai-berkshire` | 报告开头标"信息丰富度等级"，A 级时强制做反面检验 |
| **11** | **自动报告索引** | `ai-berkshire/tools/reports_index.py` | 206 份报告现在靠人找 |
| **12** | **hash-chained ledger** | `ai-hedge-fund` | 如果要做组合层，账本防篡改的思路可用 |

---

## 6. 我建议的改进路线（按优先级）

### P0：立刻做（1–2 天）

1. **把 `evals/rubrics/core.json` 的 26 条搬进来**，先只做 P0 十条的自检闸门。
   **理由**：我这轮被审出的 8 个 bug 里，至少有 4 个会被 P0 直接挡住（R-D01 数量级错乱、R-D03 口径错配、R-L02 结论与正文脱节、R-S03 输出残缺）。
2. **把 `financial_rigor.py` 拿过来改造**，接到报告生成流程的检查点。
3. **加 WebSearch 可用性预检**——现在 `web_search` 401 但我在报告里没标注这个缺口。

### P1：本轮就能做（3–5 天）

4. **报告改成四视角拆分**：每家 `{公司}/01-商业模式-{大师}视角.md` ×4 + `最终报告.md`。
   **这是你已经提出的要求，而且 ai-berkshire 用 2,315 份报告验证过这个结构。**
5. **加多空辩论**：每家公司加 `bull_researcher` + `bear_researcher`，强制对抗。
6. **加去劣筛选**：在分析之前先跑 7 条硬指标，不合格的直接不进八人投票。

### P2：下一轮（1–2 周）

7. **投资论文状态机**（thesis-tracker）
8. **单季财报轻量更新**（earnings-review）
9. **组合层复盘**（portfolio-review）
10. **行业漏斗**（从行业筛个股，而不是只分析用户给的个股）

---

## 7. 一个必须诚实说的判断

**我们现在的报告质量，和 ai-berkshire 的单大师报告比，是落后的。**

我刚读的那份 `01-商业模式分析-段永平视角.md`（1,996 字）——它只讲"生意本身"，讲到转换成本的四层、合同锁定 60–90 天取消窗口、提前终止费 3 个月处理费或剩余价值 50%、浮存金 445 亿产生 12 亿利息。**密度和穿透力都在我们 188 神华那份"§1 这是个什么生意"之上。**

**原因不是我们能力差，是结构错了**：我们强行让 8 个大师都说一遍，每人只能分到 400 字；他们让 1 个大师讲透一个公司，能写 2000 字。

**所以 §5.3 的第 3 项（四视角拆分）不是"锦上添花"，是"必须改"。**

---

## 附：数据存档

| 文件 | 内容 |
|---|---|
| `.planning/research/gh-repos.json` | 68 个去重项目（star / fork / 语言 / 更新时间 / 描述 / topic） |
| `.planning/research/gh-readmes.json` | 9 个主力项目的 README 全文 + 目录树 |
| `.planning/research/gh_scan.py` 等 5 个脚本 | 全部检索脚本，可重跑复现 |
