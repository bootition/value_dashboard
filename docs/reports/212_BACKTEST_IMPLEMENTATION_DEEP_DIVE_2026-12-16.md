---
title: 回测数据地基与行业量化实施规格（第二轮深挖）
status: approved
category: reports
created: 2026-12-16
last-reviewed: 2026-12-16
related: reports/211、reports/209、reports/210
---

# 回测数据地基与行业量化实施规格（第二轮深挖）

## 0. 本轮新增了什么

`reports/211` 的总体裁决仍成立：**不能把当前 latest_restated 数据直接当作可信历史回测输入。** 本轮由原始归档、行业公式两个子代理与主控独立探针进一步回答：

1. 哪些原始数据真的可以恢复，恢复到什么认证等级；
2. 写入口有哪些容易被漏掉的字段补丁；
3. 行业能否延伸过 2023、应怎样建体系而不是硬拼；
4. WACC、日频估值和公司行动中，哪些能复用，哪些会误导；
5. 怎样把 P0 变成可验证的小步实施，而不是一次性重写系统。

**结论仍是 NOT BACKTEST READY，但不是“什么都不能做”。** 三条使用路径必须分清：

| 路径 | 可以做什么 | 禁止宣称 |
|---|---|---|
| `L / latest_restated` | 当前行业横截面、最终重述基本面描述、外部估值观察 | 这是某历史日投资者可见的数据，或策略因此有效 |
| `F / forward PIT` | 从现在起保存版本，逐笔记录新公告、回修和真实可得时间 | 自动拥有完整多年历史 |
| `P / certified history` | 在通过身份、原始版本、公开时间、证券与行情门禁的限定范围内回测 | 全部 A 股所有年份已可回放，或没有覆盖缺口 |

本轮没有写正式数据库、没有改业务指标/筛选代码、没有跑无 PIT 的收益回测。

## 1. 证据地图与反向检查

机器证据均含生成器、时间和可复现查询，last-reviewed 均为 2026-12-16：

| 证据 | 回答的问题 |
|---|---|
| `docs/evidence/evidence-archive-recovery-recheck-2026-12-16.json` | 三表的外部原始响应实际非空个数、payload SHA256 是否一致、缺多少可重放 hash |
| `docs/evidence/evidence-archive-field-versions-2026-12-16.json` | 字段级同表同键是否有真实不同值；含能识别新旧值的合成反向用例 |
| `docs/evidence/evidence-csmar-version-source-2026-12-16.json` | CSMAR 利润表版本形状，延续首轮原件审查 |
| `docs/evidence/evidence-csmar-statement-version-shapes-2026-12-16.json` | 资产负债表、直接法现金流量表是否有重复版本，及多次披露日事实 |
| `docs/evidence/evidence-industry-taxonomy-2026-12-16.json` | Indcd/Indcd1 逐年覆盖、代码映射与来源（定期报告/IPO） |
| `docs/evidence/evidence-csrc-date-observations-2026-12-16.json` | CNINFO 行业观察是否真能表达多次历史变更 |
| `docs/evidence/evidence-backtest-payload-contract-2026-12-16.json` | 最新财务 raw_data 实际是规范化数值还是完整公告元数据 |
| `docs/evidence/evidence-indicator-fact-recheck-2026-12-16.json` | 对子代理引用的 ext、ROCE、beta、SWS、主营构成硬事实独立复算 |
| `docs/evidence/evidence-wacc-rate-candidates-2026-12-16.json` | 利率曲线来源、曲线日期、期限与收益率候选 |
| `docs/evidence/evidence-corporate-action-readiness-2026-12-16.json` | 现金/送转/配股覆盖与单位比较，不把 NULL 和 0 混作有效覆盖 |

两个子代理分别完成原始恢复和行业公式审查。其他四个原任务及备用模型分别因配额/路由错误失败，没有空回执充当实证；相应未完成部分由主控读取代码和原始材料补做，历史退市补数及全盘执行仍未实施。

## 2. 财务恢复：不是“完全没有”，而是认证不足

### 2.1 原始响应确实能恢复一部分

归档代理先发现外置 Parquet，主控再按 `data_type` 过滤 hash，分别复算三表，结论见 `evidence-archive-recovery-recheck-2026-12-16.json#archive_recovery.*`：

- 三表各有一批非空原始响应，实际 SHA256 与登记 hash 一致，主库常见的空 payload 是外置元数据表形态，不代表外部原文全部丢失。
- 每表仍有大量未取得可重放 hash，且主要新内容有终止时段。抓取批次多不等于原始首次披露覆盖。
- 取到的一条真实响应保持其 adapter、精确抓取时间和 payload 字节数，足够作为隔离解析验收的固定输入；未把大 BLOB 带回 Python。
- 当前字段级审计尚未证实一次同表、同股票、同字段、同报告期的新旧不同值，见 `evidence-archive-field-versions-2026-12-16.json`。这不是“没有发生过回修”，而是当前审计覆盖不能证明旧值恢复。

**必须区分以下三件事：** `fetch_time`、`report_date`、`available_at`。老响应对应过去报告期，不等于过去当时公开；不同 hash 是不同内容，也不自动是不同公告版本。

### 2.2 三份原始报表都不能独力重建逐次版本

主控把首轮利润表核查扩至资产负债表和直接法现金流量表。三张 CSMAR 原表在合并报表范围内，同一股票—报告期都没有重复行/多数值状态，见：

- `evidence-csmar-version-source-2026-12-16.json#csmar_income.version_shape`；
- `evidence-csmar-statement-version-shapes-2026-12-16.json#csmar.balance_sheet.version_shape`、`#csmar.cash_flow.version_shape`。

但相同的原表确实含多次更正披露日，且现有解析只保留最早日期（`industry_history.py:303-394`）。因此：

- `DeclareDate` 可以生成更正事件候选；
- 现有行只能视为唯一/最终已知的旧快照，不能反标首次版；
- 每个声明日的前值和后值必须由逐版本源、原始公告/PDF 或已经验证的原始响应补证；
- 多张原始报表已核，不等于已验证 CSMAR 所有辅助表均有相同结构。

### 2.3 公告证据有已有资产，但没有闭环

`announcement_registry` 只在对应财务持久化成功后入册（`update.py:2910-2924`），而 `cninfo_adapter.py:430-460` 能从公告时间戳得到 UTC 时间，并依北京自然日归日。它很适合作近期时间证据，却不是全历史公告流水。

归档代理还发现：多数近期“更正”登记没有本地同名 PDF；唯一已核的贵州茅台 PDF 的 manifest 路径失效，但热、冷两处实文件均通过 SHA256。后一个事实只证明**单文件完整性与可重定位**，不能证明全量 PDF 覆盖或一次新旧更正已还原。

已有 `app/core/pdf/correction.py` 可以记录公告 ID、PDF hash、页码、报告期和字段前后值，应作为人工认证的输入接口，而不是再建第二个手工覆盖协议。

## 3. P0 的正式存储合同：四层而不是一个 JSON

### 3.1 四层对象

| 对象 | 关键事实 | 为什么不可省 |
|---|---|---|
| `source_evidence` | 原始 payload 位置、实际字节长度、真实 hash、来源、adapter/parser 版本、验证状态 | 证明字节可重放；32 位字段级 MD5 不能冒充原始响应 SHA256 |
| `source_observation` | 每次 batch/source/data_type/hash 与精确 fetch_time | 同一份内容出现两次仍有两个摄取事实，但不是两个新版本 |
| `financial_statement_version` | 证券、报表、字段/字段组、报告期、版本顺序、patch、投影、公开与摄取时间、证据链 | 支持 PIT 查询、稀疏更新和有目的的置空 |
| `financial_revision_event` | 公告 ID、确认时间、前后版本、变动字段、原因、PDF/页码 | 把公告更正与单纯抓取差异、清洗修正分开 |

外部每一份 Parquet 的文件 hash、payload 级 hash、解析后的 audit 值，是三个不同验证层，不能混称“全都已校验”。

### 3.2 写入必须覆盖稀疏字段，不只三个高层函数

已定位的写面包括：

- `init.py::_upsert_financial_row` 的股票—报告期 UPSERT/COALESCE；
- `update.py::_write_sina_financial_table` 的 TEMP TABLE 非空字段 UPDATE/INSERT（`:3471-3559`）；
- `supplement.py::_persist` 直接向 balance_sheet 写监管指标（`:2567-2611`）；
- `financial_guards` 和补充科目链中的字段值改写或有意置空；
- CSMAR、backfill、日常更新和维护脚本的其他 DML。

因此不能只在这层外再写一个“保存三表当前行”的影子任务。正确顺序为：**源证据保存 → 同键标准化差异生成 → 新 patch/版本追加 → 当前投影重建 → 指标失效队列与质量门禁**。

就算最终决定采用“版本行+变更 JSON patch”而非逐字段长表，也必须保留：

- 原始稀疏输入和校验后字段集合；
- 更新后的可重放投影或稳定合成规则；
- `missing / zero / explicit_null / not_applicable` 的区别；
- 有意清洗动作和原因（例如保险股科目守卫），不能把 NULL 一律解释为未披露。

`cash_flow_activity`、`cash_flow_indirect`、`balance_sheet_ext` 同样是一期一行，监管补采还写主表。相关业务输入必须纳入 `field_group` 版本边界，而不是把异质表拼成伪资产负债表。

### 3.3 三种认证，不应只有模糊的 pit_certified

| 等级 | 条件 | 允许做什么 |
|---|---|---|
| `byte_replayable` | payload 非空且实际 hash 匹配 | 以固定 adapter/parser 版本重放测试 |
| `observation_replayable` | 隔离重放与 source_audit、数值单位、报表范围和字段集合对账通过 | 保存历史摄取观测，仍是 `legacy_unknown_vintage` |
| `pit_certified` | 独立公开时间、身份与版本次序、本期覆盖与证券/行情门禁通过 | 进入限定历史回测 |

可以拆 `replay_status / timing_status / identity_status / coverage_status` 四维，再聚合成是否准入。当前已证明的是一批原始响应达到第一级，**尚未证明第三级**。

## 4. PIT 查询合同：时间、版本与同比

### 4.1 时间精度必须显式存在

- `verified_available_at`：经源公告或交易所证实的精确时刻；巨潮 UTC 先转换到北京时，再决定可交易时段。
- `published_on + time_precision=date_only`：只知道日期，不默认盘前可用。严格回测保守地在下一可交易时点使用，另可输出“宽松同日口径”作敏感性，不能混在主结果。
- `ingested_at`：系统真实抓取时间，仅用于审计、去重和分析新鲜度。
- `unknown_vintage`：没有足够公开时间证据的旧快照；不得为了通过回测把 `ingested_at` 填成 `available_at`。

近期公告适配器已有真实 datetime，是一个正面基础；财务 raw_data 的最新样本仅有规范化数值键而非公告完整元数据，见 `evidence-backtest-payload-contract-2026-12-16.json#income.payload_dates_sample`，所以仍需保留公告实体/源字节证据，不能只读最新 JSON。

### 4.2 单点取数与连续年窗口

PIT 取数先限定 `available_at <= cutoff` 和认证条件，再按**源定义版本次序**取最后一版；裸 `report_date` 排序、当前主键排序或最早披露时间，都不能单独充当版本选择。相同公告改写多年报时，各报告期分别建版本，但共享 `announcement_cohort_id`。

同比/TTM 至少保留两种口径：

1. `same_asof_comparable`：以当时可知最新可比口径的上年同期为基准；
2. `original_as_reported`：研究当年的原始披露数字。

它们不是同一个问题。只有在源文件确实保存可比期数值与关系时才链接公告族；否则应标 `comparison_basis_unknown`，不能拿今天的历史值自动填平。

五年或十年窗口先建应有年度清单，再判 `missing_periods`。不允许先去掉 NULL，再靠 `ROWS N PRECEDING` 把不连续年份拼成严格连续窗口。原始行保留，含年缺失用 `history_status` 和原因显示。

## 5. 行业时间轴：可延伸，但不能硬拼或倒推

### 5.1 Indcd1 是必须补入的新分类事实

`FI_T1[DES][dta].txt:5-9` 给出定期报告/IPO公告来源及两套分类描述；原始数据也证明协会字段在旧证监会字段止后仍有大量覆盖，详见 `evidence-industry-taxonomy-2026-12-16.json#industry_taxonomy.year_coverage`。

这意味着上一版“CSMAR 止于 2023”必须精确为“当前导入器只保留 Indcd，因而旧体系停在 2023Q1；原始附件还有可用的 Indcd1 协会分类历史”。

但重叠期代码不是恒等映射，包含代码变化与双向多映射，见 `#industry_taxonomy.mapping_cardinality` 和 `#mismatch_pairs_sample`。结论：

- 新增 `taxonomy='listed_company_association'` 的独立分类观察，不把它覆盖为 `csrc_2012`；
- 保存原代码、原名称和明确映射版本，不把名字相同直接当同一生意；
- 门类字母相同的聚合可作粗粒度敏感性分析，但不能自动宣称细类完全可比；
- `Source` 的定期报告/IPO应保留入公告证据，不以报告期末替代发布时间。

### 5.2 CNINFO 目前只给每股一条观察

CNINFO 源当前每股恰好一条观察，无多日期样本，见 `evidence-csrc-date-observations-2026-12-16.json#cninfo.observation_counts_by_stock`。不能把代码里的 `as_of_date` 注释当作已证明的完整变更事件。

建议行业版本对象最少为：

`instrument_id + taxonomy + taxonomy_version + level + code + observed_report_date + business_valid_from/to + available_at + source + evidence_id + ingestion_version`。

若只有报告期行业标签，它就是 `period_tag`，不能伪造业务变化日；若有官方变更公告，才建 `official_change_event`。财务披露支持的“何时可知”与公司实际经营变化的“何时生效”必须分开。

## 6. 指标落地：什么先算、什么不能冒名

| 文章主题 | 已有零件 | 本轮确定的约束 |
|---|---|---|
| ROIC 中位/达标比 | indicator_snapshot.roic、RoceBuilder、三表长期值 | 现有 ROIC 是营业利润/期末权益+债务；ROCE 是税前 EBIT/平均 CE（`roce.py:143-186`）。均非 NOPAT，不能冒充统一行业 ROIC。新年度历史公式+严格年窗口是新建域 |
| 利润稳定/现金转化 | ext 的 capex、OCF、FCF，年报利润 | 可作 L 输入；五年须同期版本，季累计值不能重复相加。OCF/净利润非正保留原量并标状态，不能绝对值化或 COALESCE 掉 |
| CR3/CR5/HHI | 年报收入、横截面排名、业务构成 | 只能叫上市公司营收集中度代理；`top_segment_share` 是企业自身业务占比，绝非 CR1。非上市公司和金融业务须另处理 |
| 龙头稳定性 | T3 的结果与当前元数据 | 需永久 `instrument_id/issuer_id`，把更名、重组、重新分类与真实出局区分；先由来期可见营收排名，不能取今天龙头反看 |
| PE/PB 历史分位 | index_valuation 的 SW 日频估值、index_summary 分位函数 | 外部序列可复用自己发布的口径，但 `pe_metric=sws_daily` 不自动证明 TTM；成分变动与负利润规则须验收。自建行业序列则必须 PIT+原始价市值 |
| 细分行业 | business_breakdown 历史行、东财解析 | 可作为候选，不能仅凭名称相似建立同一生意，整期覆盖 delete/insert 也不是 PIT。需版本化和映射证据 |
| WACC/资金成本比例 | stock_beta、国债与AA收益率曲线 | beta 只有短的历史切片，不足以构造十年逐公司 WACC；第一版先 `fixed_hurdle`，后续才增加显式资金成本模型 |

### 税前/税后必须对称

首选研究口径是 NOPAT/平均投入资本对税后 WACC。若沿用税前 EBIT/CE，只能和税前 hurdle 或税前资金成本比。有效税率异常、亏损年、资本结构缺项均需独立状态，不能默认套统一税率，也不能因为项目已有 ROCE 就跳过这项设计。

### AA 曲线是可用的代理，不是伪收益率

`fetch_credit_spread_aa.py:1-20,45-85` 明确提供市场隐含评级 AA/AA+ 指数的平均市值法到期收益率。`evidence-wacc-rate-candidates-2026-12-16.json` 复验了真实曲线日期和百分比数值；它**不是指数点位**。

但仍要注意：期限区间与国债的近似匹配、缺失期限、债务主体评级和真实借款利率不同。它适合行业/组合债务成本代理，不是企业专属 WACC 的即插即用答案。日期字段是 `curve_date`，既不能误写成 `trade_date`，也不能把历史最后一点当今日实时值。

## 7. 收益地基：最缺的已经不是“行情表”，而是事件账本

### 7.1 奖励与约束都更清楚了

原始 A 股日行情已有较长的历史序列，`share_capital_history` 也提供时点股数接口；但这不等于消除了幸存者偏差，非上市证券的财务/价格重叠仍极少，见首轮 `#universe.nonlisted_history_overlap`。

`evidence-corporate-action-readiness-2026-12-16.json` 进一步确定：

- `dividends.rights_issue` 全空，但 xdxr 实际有非零配股比例与配股价，不能只靠 dividends 表算全收益；
- `songzhuangu` 与 stock_dividend + transfer_share 的每股比例在多数对账行一致，但不是所有行闭合；
- `fenhong` 有每股现金与每十股现金的历史匹配，不能全列盲乘 1 或 10；
- 分红隔离仍涉及多只股票，环绕这些缺口不能把漏掉的分红默认为 0；
- `IS NOT NULL` 并不是公司行动有效覆盖的充分条件，很多事件位置存的是 0。

### 7.2 收益事实的最小结构

建议 `security_return_fact` 固化：永久 instrument_id、形成/结算时点、原始起止价格、增减股数、现金分红、配股认缴现金、其他公司行动、退市/合并结算、来源与版本、action_coverage、净值化收益与异常原因。

收益应由原始价和事件账本推导；qfq 可作交叉检查，绝不能成为唯一真值。事件需要 `event_id + instrument_id + type + ex/record/pay/status dates + source + source_unit + normalized_value + evidence_id`。配股既有现金流出也可能有权证出售，须先冻结投资者行为假设，不能在回测引擎里默认“没有配股表就略过”。

第一批研究可用等权股票队列而非复杂撮合：无成交价格尾段或不可判退市结算应标 `RETURN_UNPROVABLE`，不是填 0；产品必须同时披露 identity、financial、price、action 四种覆盖。

## 8. 分阶段施工顺序（按依赖而非先写界面）

### P0-0：契约与反向测试（先冻结）

- 明确 L/F/P 三条使用路径、公告可见与成交时点、同口径同比、窗口和退市结算；
- 把本文的覆盖证明、分层认证和字段 patch 写入数据合同；
- 合成“首次值→更正值”、同公告多年报、NULL 更新、跨表同字段测试；第二个用例必须让错误查询报警。

### P0-1：源证据与不可变版本写入

- 建新四层对象，统一 init/backfill/update/Sina 快写、补充监管、守卫置空与维护写面的捕获；
- 不覆盖当前三表投影；所有变更只追加 patch/version，再原子发布投影；
- `source_observation` 每次出现都留痕，hash 相同的重复抓取不造新版本；
- 审计失败的 payload、身份不全、无公开时间均标不可认证，而不是猜测补齐。

### P0-2：隔离环境重放可恢复响应

- 先在私有临时库重放已经通过 hash 的单响应，固定 parser 与原字段映射；
- 按批次处理已证可重放响应，与 `source_audit` 对账，差异进隔离；
- 逐公共公告/PDF补公开时间，完成后才升级历史认证；
- 新旧 `source_audit_archive` 明细、Parquet 文件 hash 与 payload hash 分别验收，不能用其中一项代替全部。

### P0-3：证券、行业与收益时间轴

- 补非上市证券的历史行情、上市/退市日期、ST/停牌历史和永久 instrument_id；
- 引入 Indcd1 协会分类及明确映射；不把 CNINFO 单点观察冒充变更史；
- 统一现金/送转/配股与退市结算，局部可构造 `security_return_fact`；
- 建独立基准与 `instrument_type/exchange/currency`，不让股票和指数裸代码碰撞。

### P1：行业基本面与结果验证

- 先完成 L 模式少数行业维度，再对限定认证历史做 T1、T2、T5、T6；
- 严格年度窗口、金融行业特殊口径、样本覆盖与异常状态随面板输出；
- 然后做上市公司 CR/HHI 代理、座次稳定性和外部 SWS 估值分位；
- 最后才是 A/B 池、rolling、时间外与消融。`ROIC > 公司专属 WACC` 先做定义/历史研究，不给固定 hurdle 偷换名字。
- “未来好企业”的判定独立于入选指标；输出 Lift、回报中位数、正收益比例、腰斩与退市等事后结果，不能拿相同 ROIC 等条件反向证明筛选有效。

### P2：产品与组合执行

- 将当前 snapshot、历史认证快照和外部观察序列分开显示；
- 再加仓位、现金、T+1、费用、滑点、涨跌停、停牌、整手与组合回测页面；
- 不具备某项认证时就在入口明确拒绝其范围，而不是展示绿色“回测通过”。

## 9. 必须通过的反例，而非只测 happy path

1. 同报告期原始值在更正日前可见，更正值只在更正后可见；
2. 一份公告修改多个报告期，各期均正确且 revision 不串到另一报表；
3. 同 hash 重复抓取有两个 observation，但不重复制造业务版本；
4. 稀疏字段补采只改变目标字段，不影响已有原始字段或把 NULL 当 0；
5. 清洗守卫显式置空可解释、可追溯，不与源缺失混淆；
6. 公告时刻在收盘后或深夜时，下一可交易时点才能下单；date-only 不伪称盘前；
7. 旧抓取的 `fetch_time` 没有被伪造成公开时间，未认证期间直接拒绝；
8. 缺一个年份就没有“严格连续 N 年”；缺字段也不因先过滤 NULL 获得满分窗口；
9. 税前/税后、平均/期末资本、归母/合并分子分母不被交换；
10. 行业代码变更和跨 taxonomy 能按当时版本分组，不出现一家公司重复计数；
11. 送转股数、现金分红、配股认缴现金和退市结算逐笔对账，历史单位不匹配能报警；
12. 指数与股票裸代码相同仍能分离，另一币种板块不混入人民币收益；
13. 一个后来退市者确实进入形成日组合并触发结算，缺失价格不会被默认为零收益；
14. 合成不同值一定被版本检测查询捕获；不把当前 source_audit 没有差异解释成历史从未更正。

### 上线停止条件

只要出现下列任一项，相关回测就不能标记为可信：无版本证据、无公开时间、SOURCE 与 VALUE 身份不一致、原字段被覆盖但版本未追加、退市/行情/公司行动覆盖不合格、指标公式版本无法重跑该次 hash。

## 10. 对 reports/211 与知识库的精确修正

- 不再把“没有完整 PIT”简化为“整个系统没有任何可恢复数据”；外置原始响应和 PDF 证据都真实存在，但覆盖/时点/解析不足。
- 不再把 CSMAR 的后续行业数据说成全部断绝；当前导入选错只取 Indcd，是漏掉了 Indcd1 丰富的协会分类。
- 版本仓不仅需要整表版本，还要字段 patch、投影、清洗语义与完整的摄取观测；否则未来仍可能绕过它。
- 不应把 stock_beta 或债券别名直接当 WACC，也不能反过来把一切来自指数的序列当作点位。AA 系列既是收益率代理，又不是公司真实借款成本。
- 上一版“先 P0 再做面板”的核心顺序不变：**先把时间、身份与版本做对，再拿筛选结果去向未来收益要证据。**

---

# 附录：AlphaPilot 与外部工具调查（2026-12-16）

## 11. 调查范围与域名纠正

用户给出的原地址 `https://alphapliot.tech/data` 在当前环境 DNS 解析失败，`www.alphapliot.tech/data` 同样失败。纠正拼写后，**`https://alphapilot.tech/data` 可访问**，页面标题和服务均为 AlphaPilot 数据平台。本报告只把这个纠正后的域名作为候选目标，不能回溯宣称原拼写可访问。

调查材料来自公开网页、官方文档与隔离浏览器中的公开 DOM 读取；未注册账号、未读取任何本地 token、未调用付费 API、未下载整个数据集，也未在生产库中安装或写入任何工具。

主要来源：

- [AlphaPilot 数据页](https://alphapilot.tech/zh-CN/data)
- [Agent 设置](https://alphapilot.tech/zh-CN/agent-setup)
- [文档](https://alphapilot.tech/zh-CN/docs)及[定价](https://alphapilot.tech/zh-CN/pricing)
- [Terms of Use](https://alphapilot.tech/zh-CN/terms)
- [公开 GitHub 仓库 API](https://api.github.com/repos/AlphaPilotHQ/AlphaPilotHQ)
- Tushare 官方：[`income`](https://tushare.pro/document/2?doc_id=33)、[`balancesheet`](https://tushare.pro/document/2?doc_id=36)、[`fina_indicator`](https://tushare.pro/document/2?doc_id=79)、[`suspend_d`](https://tushare.pro/document/2?doc_id=214)、[`stk_limit`](https://tushare.pro/document/2?doc_id=183)、[`index_member_all`](https://tushare.pro/document/2?doc_id=335)、[`disclosure_date`](https://tushare.pro/document/2?doc_id=162)

机器证据：`docs/evidence/evidence-alphapliot-tool-review-2026-12-16.json`（生成器、URL、验证状态及 last-reviewed 2026-12-16）。

## 12. AlphaPilot 对项目的真实帮助

### 12.1 它的价值不在 AI 对话，而首先在数据字段

公开 `/data` 页面中与 reports/211/212 缺口直接相关的能力包括：

| 能力声明 | 对本项目的潜在价值 | 当前证据边界 |
|---|---|---|
| 沪深主板、科创板、创业板**含退市股**的行情 | 可以补充历史证券池，直接针对幸存者偏差 | 还没有检查北交所、全市场身份、行情完整性、总回报和导出格式 |
| 定期报告科目值，含更正与追溯调整，字段含 `start/end/value/announcement/announced` | 与 append-only 财务版本和公告事件高度吻合 | 页面样本没有证明同一报告期必然返回多次原始值/更正值；必须选实际更正案例验证 |
| 财报预约、改期、实际披露日 | 补最新期公开时间，以及 disclosure calendar 的变更审计 | 预约日不等于数据已公开，字段具体定义与时间精度需实测 |
| 分红、每股金额、公告/支付日期、送转比例及公告 ID | 可辅助统一公司行动与每股口径 | 配股认缴现金、税费、退市结算、份额变动仍需独立模型 |
| 沪深300等指数收盘和 `start/end` 成分区间 | 可提供基准与历史成员候选 | 是价格指数/观察序列，不是含股息全收益基准，亦非已知时刻的成分公告表 |
| 美国 SEC 报表的 `accn/available/form` | 若能做样本外研究，比美国 final-only 表更有版本研究潜质 | 不直接解决 A 股；上游 FMP/其他第三方条款仍须逐项核查 |
| 美国国债和宏观序列 | 跨市场研究的候选补充 | 对当前 A 股主干缺口帮助不在第一优先级 |

### 12.2 最值得关注的是披露值与公告标识

A 股报表展示的原子字段为：

`symbol + item + start + end + value + announcement + announced`

这正好可以映射到项目建议的 `instrument_id + field_name + period + value + announcement_id + available_at`，并可能同现有公告/PDF 证据链连接。

但是页面写“含更正与追溯调整”并不自动等价于：

1. 同一报告期返回首次值和每次更正值；
2. 同一公告类型再次修改时也会保留多行；
3. `announced` 表示真实发表日而不是系统更新时间；
4. 允许本地长期保存和批量重建数据库。

所以它是**高价值候选数据源**，不是已经验收的 PIT 解决方案。

### 12.3 不应把它当完成品采购

`fundamentals/1d/cn` 这类标称日频财务/TTM序列，需要另行证明其按公开日而非报告期拼接；`metrics_ttm/cn` 展示的是最新值，不能反推历史。

它做回测、策略和 AI 对话的主产品，与项目的本地 DuckDB 体系不同。我们没有必要为了这些字段就换成它的策略平台、学习其交易激励或采购完全不相关的实盘能力。

## 13. 接入、成本与许可的关键限制

### 13.1 “免费”要拆成三个问题

[定价页](https://alphapilot.tech/zh-CN/pricing)写“行情数据免费、所有数据集都可免费下载”，[Agent 设置](https://alphapilot.tech/zh-CN/agent-setup)则引导用户复制接入提示，并由浏览器完成登录。公开文档还区分了 AI 对话和沙箱时间的费用，使用自有 Agent 仍可能消耗沙箱积分。

因此：

- 数据费、AI费用、沙箱费要分开，不写“完全免费”；
- 当前没有验证匿名 Python API 或无需登录的全量导出；
- 没有任何真实现有账号下的本地导出/调用样本，因此不能把“免费下载”写成“项目已经可接入”。

### 13.2 许可比接口覆盖更决定能否落地

[Terms of Use](https://alphapilot.tech/zh-CN/terms)（Last Updated 2026-03-14）给出个人或内部业务用途的有限许可，同时限制未经许可的复制、改编、出售、再分发，以及未经书面同意的自动脚本/爬虫采集；第三方数据还受其各自条款约束。

这不等于官方 Agent 不能使用，也不等于整个网站不允许下载。**正确理解是：应通过官方接入完成授权，并把数据保存和衍生使用权限写进验收，而不是直接爬全站。**

在正式导入前需要明确：

1. 官方工具允许的完整数据导出范围与限频；
2. 本地长期存储、备份及历史版本复制是否被允许；
3. 用这些数据计算衍生指标、保存回测结果及在界面展示的范围；
4. 能否在本项目内继续更新/分发，以及上游 FMP/其他原始提供者的限制；
5. 数据来源、精度、修订语义和供应商对 `available_at` 的定义。

公开 GitHub API 显示有同名公开仓库与 main 分支，但 `license` 元数据为空。README 原始抓取还出现 ECONNRESET，本轮没有取得可用 README 来证明许可或 SDK。**不能把仓库公开自动等同于开源授权，也不能把 raw README 失败写成 README 不存在。**

### 13.3 对 AlphaPilot 的最终裁决

**值得授权后小样本验证，但当前不能直接作为生产数据源。**

它最值得验证的是 `逐披露值+公告标识`、`退市行情`、`披露日历`、`指数成分区间`，而不是用其 AI 分数替代我们自己的企业质量模型。

## 14. 其他工具/数据源的候选矩阵

| 候选 | 对项目最有价值的部分 | 主要成本/限制 | 本轮建议 |
|---|---|---|---|
| **Tushare income / balancesheet** | `ann_date/f_ann_date/report_type/comp_type`；type 5 明示保留调整前原数据 | 至少2000积分，季度全市场VIP接口需5000积分；公开文档未承诺所有票期都有多次版本 | **最高优先级的财务版本验证候选**，有正规权限后做实票对照，不绕过积分墙 |
| **Tushare fina_indicator** | 可补充披露日已知的派生指标 | 没有 `f_ann_date/report_type`；`update_flag` 无版本次序说明，示例重复行非版本证据 | 不拿它独立解决回修，只能绑定认证三表、公式与单位 |
| **Tushare suspend_d / stk_limit** | 连续停牌/复牌日期与日内时段；逐日涨跌停价 | 权限/更新延迟需要内化，不等于真实队列可成交；不提供完整撮合 | 与 raw 价和日历共同作交易可行性事实候选 |
| **Tushare index_member_all / disclosure_date** | 申万纳入/剔除日期、实际披露日与修正记录 | 分类版本/发布时点、历史覆盖仍需验收；预计披露不能冒充公开 | **可补行业与公告时间轴**，优先做小样验证 |
| **Tushare stock_basic / adj_factor / index_daily** | 当前退市状态与日期、复权因子、指数价格序列 | 状态列表不是历史ST区间；复权因子可被重算；指数价格不等于全收益 | 分域补充并留存摄取版本，不能替代行动与退市结算 |
| **BaoStock** | 项目已有适配器/回退链；公开 PyPI K线字段示例可用于核查 | 可读官网字段表未拿到，outDate、tradeStatus、历史版本均没有本轮实证 | 保留行情对账备选；**不列为已验证的财务 PIT 源** |
| **DuckDB ASOF JOIN + Parquet + source_audit** | 已有本地能力即可承担时点取数、冷证据与回放 | 只有事实含公开时刻、身份与版本时才有效，不会自动新增数据 | **最优先利用既有原生零件，不先加新框架** |
| **MinerU / PyMuPDF 等 PDF 工具** | 无逐版本API时，可从原公告/更正公告结构化证据 | 表格识别不等于字段真值；GPU、许可、人工定位及币种/单位审查成本高 | 只在公告/PDF 以更值不可得时作候选修复路径，保存页码与人工对账 |
| **bt / RQAlpha 等回测框架** | 组合执行/交易规则的已知候选，已有 `reports/209/210` 基础调研 | 不解决原始财务版本、许可、退市结算与时间围栏；RQAlpha另有许可约束 | 数据门槛后再评估，不让框架反向定义数据库事实 |

### 官方证据中最明确的财务版本信号

Tushare `income` 清楚区分了最新合并报表与**“数据发生变更，将原数据进行保留，即调整前的原数据”**。这比仅写“有公告日”更有价值。

其 `report_type=4` 是当期报表中上年同期调整值，不应当与原始值混为一谈；`update_flag` 只是更新标识，不能直接作为版本排序键。同理，母公司/单季/合并类型也属于报表范围，不能只靠股票＋报告期合并来配对。

### 交易和行业输入不能直接混成版本序列

- `suspend_d` 能描述连续停牌期与部分时段，对回测很有价值，但拿不到队列也不能算出真实可成交额。
- `limit_list_d` 偏涨跌停/炸板事件统计且明确不含 ST 统计；选上限/下限价格时要与 `stk_limit` 区分。
- `index_weight` 是月末权重，不是日度公布历史；其可见时间和样本池语义要另行审计。
- `index_member_all` 的纳入/剔除日期对行业更直接，但不能自动覆盖报告期可知时间或不同分类体系之间的映射。

## 15. 建议的两个小规模试样（本轮未执行）

### 15.1 AlphaPilot：在正规账号授权下验证“按公告取数”

前置：用户已经明确决定使用其官方 Agent 流程并允许相应数据使用；本调查不代为创建账号或购买积分。

1. 选择本地 CSMAR 中已观察到 `IfCorrect` 和多次更正披露日的股票—报告期，而不是造一个虚构案例。
2. 对小范围标的和报告期请求 `item + start/end + value + announcement + announced`，记录原始响应、参数、hash、摄取时间及调用权限。
3. 检查同一期间是否返回多份不同公告的值，而不仅是多期最新值；与公告 ID、披露时间、PDF/原报告校对。
4. 检查日序列计算是否由当时已公告版本生成；若只有最终重述值，则只能作 latest_restated 源。
5. 先证明一个“前值→后值”真实变化，才可以试跑局部 A/B，不可直接整库导入。

**失败条件**：没有原始披露字串、公告时间无法证明、以更新时间替代公开时间、值之间只有 TTM 加工差、导出权限不明，均停止接入 PIT 域。

### 15.2 Tushare：验证类型 5 是否真能返回原始调整前数字

前置：已有匹配该接口的正规积分；公开文档中的 2000/5000 积分仅是调用权限，不是本项目已拥有权限。

1. 选取有实际更正迹象的合并报表期间，调用 `income/balancesheet`，分别观察最新合并、调整合并、调整前合并（1/4/5）的真实返回。
2. 保存 `ann_date/f_ann_date/report_type/comp_type/end_date` 与每行内容 hash，检查同口径新旧数值与实际公告日期是否相符。
3. 继续检验同类型再次更正是否仍有多行，不以 `update_flag` 猜版本顺序，不以同报告期不同报表类型误当更新。
4. 结合原报告/更正公告，验证前后值、币种、范围与可比口径。每次导出都落 source_evidence，不能直接覆盖当前三表。
5. 如果正规样本不返回对应的类型 5，或只有一份终值，那么该候选降级为需另找厂商/原始公告补足，而不是继续全市场采购。

### 15.3 两个试样共同的落库验收

- **成功身份**：真正的首次值→更正值，且每个期间的 announcement/实际公告时间、报表范围和前后数值均可解释。
- **重复内容**：只增加 source_observation，不制造新的业务版本。
- **未认证数据**：只标 legacy/unknown vintage 或研究观察，不进入历史信号。
- **测试摩擦**：单记录与单批小样本先通过，再逐渐增加候选票期，失败需准确披露权限、覆盖和 API 返回的差距。

## 16. 行动优先级与不先做的事

### 推荐优先级

1. **继续 P0 数据合同/版本仓**：外部接口无论如何都必须保留证据、身份与公开时刻，别改回单期覆盖。
2. **有正规账号就优先做真实小样本**：Alpha 与 Tushare 分别验证，而不是只比较网页上的功能数量。
3. **同步补证券、停复牌、行业与指数输入**：分域为证券全集/交易限制/index members/价格指标接入，不混成“已经能全面回测”。
4. **复用当前 DuckDB、source_audit 和 Parquet 体系**：小步接入新 source_evidence；先试再扩，不先换框架。
5. **最后才由认证历史生成行业面板与A/B结果**：工具永远服从数据合同，不能用漂亮的回测页替代它。

### 明确不要做

- 不在未获授权时爬取或批量下载 AlphaPilot 数据，不把它公开页面中的“免费”当无限许可。
- 不注册或使用未知积分/私钥，不把价格/AI套餐当成数据真实性和本地导出权的证明。
- 不因 Tushare 有报表类型和公告日就跳过真实更正样本，不对 `update_flag` 或日频字段自行编造时序含义。
- 不填预测披露日为 actual，不将行情收盘价写成全收益，不因 adj_factor 就可略过主动公司行动。
- 不因新数据源强大就覆盖旧财务、跳过原始证据和单写者/隔离维护/新增字段注册规则。

### 一句话结论

**AlphaPilot 确实可能帮助我们补齐最关键的数据，尤其是公告财务值、披露时间、退市和指数成分；但它的正式接入仍需要账户、许可与真实版本验证。Tushare 是更明确的版本源候选。两者都应当补充当前 P0 工程，而不是用新的AI平台或回测框架替代数据治理。**
