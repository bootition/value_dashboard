---
title: 第二轮穷尽收口：份额来源穷尽 / 官方 v5 / 退市原文与模型 / Web 接库 / 10 年早期 / 审计
status: approved
category: reports
created: 2026-12-29
last-reviewed: 2026-12-29
related: reports/214、reports/217、reports/219
---

# 第二轮穷尽收口：份额来源穷尽 / 官方 v5 / 退市原文与模型 / Web 接库 / 10 年早期 / 审计

> 本报告承接 `reports/217`（第一轮）与用户 2026-12-29 晚间追加要求「没完成的继续做完；全行业份额要彻底找免费来源（包括爱好者/小团队/社区分享）；只有确实拿不到/不可行才证据化放弃；截止前再派独立 agent 审计」。`reports/217` 仍为第一轮有效记录；`reports/216` 已因 217 取代而 `superseded`。

## 0. 结论先说

- **全行业真实份额：在“不登录/不付费、不绕过验证码/WAF、匿名可公开访问”原则下，已核查官方 36（含付费/封锁/未取得）+ 爱好者/社区/平台 51（社区侧 24 条失败/受限未验证；13 条免费但非行业口径）个来源，仍 blocked/not_covered。** 不是只查年鉴：下载 4 组免费爱好者数据均为**省级年度面板**或**上市公司×月**，无行业维度/行业合计，且覆盖到不了 2024；贴近需求的第三产业年鉴/工业年鉴/规上工业月度/行业 HHI 全是**付费/积分/登录回复/公众号私域**（未取得、未验证），且仍只覆盖规上工业（3/19 L1）或服务业企业法人部分年份。免费官方新增：2023 五经普年鉴 16 张 XLS 可解析，覆盖 **15/19 L1 的 2023 企业法人营收**（K 仅部分；A/E/S 无），但仅普查年、仅企业法人/调查单位口径、非全行业全部经营主体。**结论（带范围限定）：在已核匿名免费公开范围内，没有 2018–2024 年度、19 个 CSRC L1、真正全行业营收分母；不给假份额、不插值、不把部分口径当全行业；不证明受限/私域/未索引分享不存在。**
- **官方 2024 非金融：v5 补齐 6 行漏值并全量扫描；已按 candidate-only 更新候选表。** 6 行原 PDF + 2025 年报表 2024 比较列独立核真；v5 提议 29,994 行、非空 **21,642**/空 8,352、`rmr` 2,552 行/1,717 只、certified=0；全量 values-above 扫 24,995 BS 行，未发现 6 行外额外漏取；`values_above_label_layout` 扩为 7 只×6=42 字段行。v5 复核 **PASS（仅非认证候选）**；已 `--replace` 导入 `backtest.official_financial_candidate`（备份放在 **C:\VD-backup-accept** sha `b24c4ec3…`、29.42GiB；289.2s；main 89 对象指纹不变；`official_financial` 未创建；verify-only 22/22）；**C2 原型全量 4,999 只通过但未签（002538 冲突待裁）；C3 全量、C1 独立逐值、C4 认证未完成，仍不称 certified/PIT。**
- **退市：147 只全部拿到原文；allowlist 扩为 160 只/304 条，但结论仍是 UNPROVABLE。** 147/147 PDF 原文核验：146 只=无现金补偿 + 600978 `other`（部分要约 1.15 元/股、6% 总股本、预受按比例约 18.78%，不是全额结算价）；加上旧轮 14 只，167 只/317 条=no_cash **160/304** + swap 1/1 + cash_offer 5/8 + other 1/4，title-only 0、unknown 0；页数修正为 428/39/153。2016/2018 非退市 55 条/48 只公告证据 41/41 事件 + 10/10 price-tail 补齐，但 **resolved=0**，旧 run 仍 UNPROVABLE。显式 opt-in 敏感性模型（MODELLED、非 settled、不写 DB/引擎）：主 allowlist 末价后 B 仍 **133** 条不可证实（2016–2019 >1%）；offer 假定 5 条→128（2016–2018 >1%）；剔 600240→136。`no_walk_forward_split` 永久 PARTIAL；不称已结清、不重跑主 run。
- **Web 接正式库只读 + 浏览器 E2E：PASS。** 新增 `VD_INDUSTRY_RESEARCH_SOURCE=auto|db|artifact`：DB 优先、缺失回退、坏内容 422（auto 不静默回退）、只读短连接；DB-only 从 `backtest.industry_panel_history` 重建 3,325 格并过同一 validate/query；测试 **57 passed**（33 artifact+24 DB）；独立实跑 E2E **54/54** 检查、6 API 200、0 pageerror、8 截图；正式库只读前后 size/mtime 不变、无 WAL。未改 frontend/DB/importer；未跑完整 create_app（已披露）。
- **10 年早期 cohort（2013–2016）已完成并复核 PASS。** 新定义 4 个回顾性 cohort（旧单 cohort 2016 定义未改）：run `bt-300b266d78f18b83`，`PARTIAL`，**A399/B8083/U117/E1912**；四窗全 PARTIAL、A 密度/中位均胜 4/4；2016 与旧 10y 逐 code 0 差异（交叉核对，非独立样本）；**2013–2016 全部早于冻结规则选定日 2021-12-31 → 回顾性 in-sample、非 OOS/非 alpha**；2017–2020 10y exit 2027–2030 仍不可得；无成本、4 窗重叠非 iid、B 不可证实率高（2015 B 10.08%/140 只退市全未结算；2016 B 8.31%/173 只仅 8 settled）。
- **FY2015–FY2023 官方年报底账 9/9 年完成（candidate）**：33,093 报告/32,851 成功/242 失败；198,558 行、非空 117,621（59.24%）、空 80,937；下载 131.512GiB、实际约 2h35min（30 并发）、D 最低 9.143GiB；2020 分母 3,841（002042 无有效原报标题缺 1，不编数）；2022 all_ok=false 仅 301359；rmr 26,047 行/15,547 只（47%）未人工审；跨年 3,496 差（3.3%）/25 缩放/109 单位假设、早期 fork 年份残余风险；C1/C2/C3/C4 未做、未入 DB、非认证；不得称正确/认证。见 §9。
- **联合筛选：不做结果拟合；旧负结果维持。** 任何来源可辩护的 ROIC≥0.08/0.10/0.15 × VOL≤0.15 各年交集为空；2018–2024 行业 ROIC5 最大 0.0753；2016/2017 ROIC 5y 100% 不可评且 VOL 通过 0；不是概念互斥而是阈值/口径/数据缺口。formation 后移不保证 A>0；早期债务不能补成 PIT；不调阈值、不重跑。若未来按原文完整四维另立新定义（10y 利润增长区间/5y 累计 FCF/HHI/CR/leader=1.0/capex&OCF 等）须事前预注册+独立复核，属另立项。
- **独立审计：** 首轮 `auditor-final` 给 `reports/217` 主体 **PASS**，两处文档 must-fix 已修：MF-1（22 行修正非空保留 flags/rmr、无 quarantine；173 NULL 带 quarantine/values-above/split 类 flag；190 quarantine 全 NULL；195 全 rmr）已改入 217/KB；MF-2 `reports/216` 已标 `superseded`（superseded-by 217）、其 STATUS 行逐字归档到 `reports/219`、STATUS 不再引用 216。最终审计见 §8（`FINAL_AUDIT.md` 与历史年报完成后的 Addendum）。

## 1. 范围与原则

- 用户追加要求：把 `reports/217` §13 未做项继续做完，能拿的数据/能做的验证全做；全行业份额必须彻底找免费来源（含爱好者/社区/小平台）；只有确实拿不到或不可行才证据化放弃；截止前独立审计并说明如何继续。
- 原则不变：不登录、不付费、不绕过付费墙/WAF/授权；不编造/不插值/不冒充；每阶段独立复核/测试/ruff/RG/证据/文档；正式库写经导入器+强制备份+锁+verify；提交按显式路径并 push。

## 2. 全行业真实份额：官方 + 爱好者/社区穷尽搜寻

- **官方/权威类**（`ws-share-recon`，36 来源；`share_official/HANDOFF.md`）：仍无免费年度 19 L1 全行业营收。新增实测：五经普年鉴 2023 有 **16 张 XLS** 可解析（C4-02…C4-30 服务业、C1-A-03/07、C2-A-3/7、C3-04），覆盖 **15/19 L1 的 2023 企业法人/调查单位营收**（K 仅部分：物业/中介/租赁/其他，不含房地产开发经营；A/E/S 无），仍仅普查年、不含个体户/行政事业；`第三产业统计年鉴`含年度服务业企业法人营收但为付费书（2013 定价 320 元；无免费合法镜像）；年度免费官方只有规上工业（B/C/D、2018–2024、≥2000 万、JPG）、建筑业分地区、限额以上批零销售额、房地产开发主营收入、软件业务收入（门槛子集）、规模以上文化服务业等，均非 19 L1 全行业；国家数据 easyquery 403 WAF 未绕过。
- **爱好者/社区/平台类**（`share-hunter`，51 来源/24 失败/19 L1 覆盖矩阵；`share_hunter/HANDOFF.md`）：360 搜索 44 组、GitHub 30 组、Kaggle 28 组、HF 21、Zenodo 12、Dataverse 14、Mendeley 8、IA 4、Gitee 5、grep.app、Figshare、OSF 等；下载 4 组免费数据均**非行业口径**：
  * `lixinhua2333/china-statistical-yearbook-1949-2020`（MIT，12,950,536 B/解压 15,189,374 B）：3,311 行×1,057 列，1949–2020，年度×省份/城市，工业状况只有**分省份**主营业务收入，无行业维度、无 19 L1、无 2021–2024；
  * `xinyilea/mathematical-modeling-data`（MIT，8,293,402 B）：1,811×1,057，1996–2020 省份面板，无行业；
  * `nvmioi/industry-control-vars`（MIT）：17 列上市公司×月，含单公司营业总收入/行业，非行业合计；
  * `willianoliveiragibin/china-statistical-database` 实为南非 STATSSA/IMF 数据（错标，排除）；`lonlonago` 两仓库仅 README/图片，Stripe $89 付费发全量；其他检索结果为电力/QA/区域/论文等不相关。
  * 贴近需求的社区线索（第三产业年鉴、工业年鉴、规上月度、行业 HHI/CR）全部付费/积分/登录回复/公众号私域，且仅规上工业或服务业企业法人部分年份（最新免费到 2021，付费到 2023/2024 版数据 2023）；**2025 版=数据 2024 未见免费镜像**。
- **覆盖结论（带范围限定）**：在匿名免费公开、不登录/付费、不绕过授权原则下，官方与社区/爱好者两条线合计，19/19 行 L1 的「免费全行业 2018–2024」均为「否」；`whole_industry_market_share` 保持 **not_covered/blocked**。不做部分口径变体、不插值外推；2023 普查 XLS 只作一次性外部核验证据（不进指标目录/DB 面板）；现有 CR3/CR5/HHI 仍为上市公司披露营收代理并披露非全行业。24 条失败是社区侧 `failed_attempts`（403/429/521/405/验证码/gated/auth/引擎限制/未下载等）；付费/金币/会员/关注公众号/私域线索另列 sources（未登录/未付费未验证）；本报告不声称“受限/私域绝对不存在”，只声称在该原则和已核来源内未找到合格数据。**复核：`review-share-exhaustive` PASS（must-fix 0；独立核 36/51/24、raw 108+365、4 组下载、2023 16 XLS 15/19 L1 合计、19/19 矩阵；nits 已吸收：36+51 非全免费、24 失败不含付费/私域、gis5g 年份不精确引用）。**
- 证据：`docs/evidence/evidence-phase2-share-exhaustive-2026-12-29.json`；`share_official/HANDOFF.md`、`sources.json`、`coverage_matrix_19L1.{json,csv}`、`raw/`；`share_hunter/HANDOFF.md`、`sources.json`、`raw/`（365 文件/99MiB）；旧 `share/RECON.md`。

## 3. 官方 2024 非金融账本：v5 补值 + 全量扫描 + candidate 入库 + C2 原型

- **6 行 flagged False NULL 已修复并核真**（复核者 `reviewer-official` 独立核 6/6 + 重下 603062/600081 PDF sha 匹配）：603062 short_loan 149,740,023.73 / noncurrent_liab_1year 795,847.86 / noncurrent_lease_liability 1,234,148.02；605058 short_loan 167,780,476.23；603895 noncurrent_liab_1year 82,989,761.43；600081 noncurrent_liab_1year 9,347,075.41。2024 原报 MD&A/BS/附注 + 2025 年报表 2024 比较列同值（页 126/127/127/89/91/88）；603788 lease、600497 bond 仍正确 NULL；6 行均保留 `rmr=true`。
- **v5 提议**（`ledger_2024_nonfin_v5_proposed.parquet`；sha `30e3e568…754a`；29,994 行×61 列；非空 21,642/空 8,352；rmr 2,552 行/1,717 只；certified=0；同失败 21 只）：相对 v4 值差异 **6 NULL→非空、0 非空→NULL、0 非空值变化**；flag-only 13 行；另有 5 行 evidence-only（引句追加注号续行、值/旗标不变；共 24 行 all_changed）；`values_above_label_layout` 7 只×6=42 行；trial1 曾误丢 000898/600688、误取 600497，已收窄+反向测试修复并披露。
- **values-above 全量扫描**：4,999 份/24,995 BS 行（非抽样）；候选 A=1（600497 长期借款误候选，guard 拒）、B=1（603335 仅注号 45）、C=0、D=1,947；未发现 6 行之外额外 values-above 漏取；不称全市场 False NULL=0。
- **复核与入库**：`review-official-v5` **PASS（仅 non-certified candidate）**（无阻塞值数据 must-fix；nit：5 evidence-only 行未单列；C2 002538 待裁；C1/C3/C4 未做）。Lead 按 `--replace` 导入 v5：备份 `C:\VD-backup-accept\valuedashboard.PRE-OFFICIAL-CANDIDATE-20261229-153443.duckdb` 31,592,820,736 B（29.42GiB）sha `b24c4ec3df907a310b6c410c225fbe681183ee736ba583925e5bcc12bf7d6f63`（D 余量不足 29.42GiB，故 C；D 原 3 备份未删）；总计 289.2s；只 drop own 两表；wrote 29,994 candidate rows；in-txn/post verify PASS；main 前后 89 对象指纹 `e83b41fd…` 均不变；`official_financial` 未创建；verify-only **22/22 PASS**；导入后 `import_backtest_db --verify-only` PASS（11 表 23,304,194 行，main 89 不变）。DB 实际：candidate 29,994 行、非空 21,642、rmr 2,552、certified 0、available_at 全 NULL、backtest 16 对象、official_financial 不存在。**仍是 candidate-only，不称 certified/PIT/完整。**
- **C2**：全量原型 4,999/4,999 与 FRD 4,998/4,999 一致；日历 8,794 天；非交易日公告 1,204 只；002538 FRD 2025-04-30 早于 CNINFO 2025-05-21（原型保守取 available 2025-05-22，待裁决）；300208 公告 21:42:33→2025-05-06 00:00；`time_verified=false`、未导 DB/未签。
- **C3**：未完成；抽样 11 只 25 个比较值 equals v4、6 个补值匹配、35 not_evaluated；全量需要 2025 年报 4,920/4,999（79 缺/19 重复代码；4,939 行 12.27GiB）+ header-aware comparator + 2024 修订 183 行/114 只 + 2025–26 重述标题 977 行/370 只 triage；需流式分批+独立 reviewer（约 1.5–3h 级，本时槽未做）。C1 独立逐值：协议下限约 1,296 个非空格（v4 复核 54 低于下限；全量 60–180 人时）未签；C4 不可执行（C1/C2/C3 均未签、无 official 表/loader、candidate 不被 C4 读）。
- 证据：`docs/evidence/evidence-official-v5-candidate-2026-12-29.json`；`official-next/HANDOFF.md`、`v5_summary.json`、`v5_vs_v4_diff.json`、`values_above_scan.json`、`c2_available_at_prototype.*`、`c3_feasibility.json`、`c1_c4_feasibility.json`、`review-official-v5.md`；`official-v5-import/import-v5.json`、`verify-v5.json`、`import-backtest-verify-after-v5.json`；C 备份。

## 4. 退市缺口：147 只原文核验 + allowlist 模型（结论仍 UNPROVABLE）

- **147/147 拿到原始终止上市公告/决定 PDF**（575→修正为 428 页；补取 14 只 39 页；事件 41 份 153 页；页数方法改 form-feed 计数，与 pdfinfo 全量 202 份 0 差异；摘录页码不变）：147 只=146 只/275 条 `no_cash_compensation`（doc_checked_pdf）+ **600978 `other`**（部分要约：1.15 元/股、88,972,201 股=6% 总股本、预受 473,746,704 股按比例约 18.78%（推导，PDF 无字面）；非全额现金选择权/非结算价，移出 allowlist）。600240 拟部分要约 5% 已终止未实施（2019-11-15 告知函）→仍 no_cash，边界披露；其敏感性 159 只/301 条。
- **最终 167 只/317 条**：no_cash **160/304**（旧 14/29+新 146/275；B301/A3；allowlist=160/304）、swap 1/1（000780）、cash 5/8、other 1/4（600978）、unknown 0、title-only 0；600978 4 条 entries 归 other。
- **2016/2018 非退市未证实项（55 条/48 只）**：2016 27（partial 20+unresolved 7）、2018 28（partial 18+price_tail 10）；45 条 action entries/47 个事件出现/41 个唯一事件，**41/41** 公开公告匹配+PDF 原文（194→153 页）；5 份左侧 7 unresolved 为 event_date_without_price_bar（公告已匹配）；10 个 price_tail 10/10 有停牌/退市整理/终止公告、exit 日无真实交易价；**resolved=0**，全部仍 UNPROVABLE；**未改 engine/DB/主 run**。
- **allowlist opt-in 模型（MODELLED，非 settled）**：仅 160 只/304 条 no_cash，special 9 条（000780/600705/601028/600213/600677/600680）+ 600978 排除；`settled=false`、`terminal_info_filled=false`、`db_written=false`、无引擎/DB 写入；基线 A/B/U/E=848/13606/66/2487、B unprov 434/AB 439 不变。**M1 主 allowlist 末价：B unprov 133 条**（逐窗 30/26/30/32/15；1.3471/1.0820/1.0985/1.0168/0.4842%），A 2，AB 135（0.9340%）；B 跨窗中位 −8.12%/42.99%/15.35%；**M2 offer 假定 5 条（600677×4+600680×1）：B 128**（28/25/29/31/15；1.2573/1.0404/1.0619/0.9851/0.4842%），AB 130（0.8994%）；**M3 剔 600240（159/301）：B 136**（31/27/31/32/15；1.3920/1.1236/1.1351/1.0168/0.4842%），AB 138（0.9548%）。2016–2019（M1/M3）或 2016–2018（M2）仍 >1%；`no_walk_forward_split` 永久 PARTIAL。
- 反例：blanket 末价会误记 special：000780 +206.72%、601028 +94.74%、600213 −10.42%、600705 −1.40%；600978 非全额不建模；旧结论维持 UNPROVABLE、不填末价、不改引擎/主 longhold。复核：`review-delist-phase2` **PASS**（M1 页数修后）、`review-delist-allowlist` **PASS**（must-fix 0；2 nit：逐条缺 db_written 字段、assertions 部分为摘要）。
- 证据：`docs/evidence/evidence-phase2-delist-2026-12-29.json`；`delist-verify/HANDOFF.md`、`classification_phase2.{json,csv}`、`sources.json`、`nondelist_phase2.{json,csv}`、`ALLOWLIST_OPTIN_MODEL.md`、`allowlist_optin_model.json`、相关 reviews。

## 5. Web 接正式库只读 + 浏览器 E2E

- 代码：`app/web/api/industry_research.py`（+659/−22，878 行）；`tests/regression/test_industry_research_api.py`（+15）；新 `tests/regression/test_industry_research_db_api.py`（24 用例）。源模式 `VD_INDUSTRY_RESEARCH_SOURCE=auto|db|artifact`：auto 默认 DB 优先；DB 文件/表缺失或只读失败回退 artifact；**DB 内容/契约损坏直接 422、auto 不静默回退**；db-only 缺失 503/坏 422；artifact 旧行为；DB 路径 `VD_INDUSTRY_DB_PATH`→`app.state.duck.db_path`→祖先正式库；短只读连接/仅 SELECT/无缓存无写；DB 重建 3,325 cells 过同一 validate/_dispatch_query；DB-only 展示字段缺省由 `omitted_fields` 明示，本地 artifact sha 与 manifest 匹配才补展示、不匹配绝不复用；缺 key/value 列/坏 year_meta 键/坏 provenance→422；`_industry_screen` ImportError→503。
- 测试/验证：scoped_pytest 两文件 **57 passed**（33 artifact+24 DB，无 skip）；ruff 3 文件 pass；RG1–RG10 pass；真实正式库 DB-only/匹配 artifact 独立只读回归（size 31,592,820,736 B、mtime 不变、无 WAL）；复核 `review-web-db-phase2` 首轮 FAIL must-fix 1（manifest 缺 key/value→503/auto 静默回退；坏 year_meta→500）→修后 **PASS（must-fix 0）**。
- 浏览器 E2E（临时 8907，DB-only 强制、artifact 指向缺失；只挂 router+已构建 SPA，不启 create_app、未碰 8765、已关闭）：Playwright **54/54** 检查、6 API 全 200、0 pageerror、0 失败请求（2 条 console 404 为临时实例未挂 data-status 的预期降级）、8 张截图；bsk 读页面横幅/表/局限/摘要；真实交互年份下拉 7 项→2018、指标→PE 中位数（97.52x 等）、Top5、过滤教育→1 行再清空、局限 17 条/1 项、摘要 7 卡含 primary/longhold_5y reasons。
- 未做/已披露：未跑完整 create_app E2E；DB-only 展示字段缺省需 importer v2 才能全字段等价；页面不显示 data_source；未接写/鉴权。代码已提交 `53cceb0`。
- 证据：`docs/evidence/evidence-phase2-web-db-2026-12-29.json`；`web-next/HANDOFF.md`、`e2e/playwright_report.json`、`e2e_api_*.json`、`review-web-db-phase2.md`。

## 6. 10 年持有更早 cohort（2013–2016，回顾性探索）

- 新定义 `app/resources/backtest/exploratory_quality_compounder_stock_longhold_10y_early_cohorts.json`：formation 2013–2016 四个 5 月首个交易日、holding 2500；rule/eligible/thresholds/execution(gross, 无成本)/benchmark 000300/market 与旧 10y 逐键相同，仅 name/formation/research 披露变化；default_price_window 2012-01-01..2030-10-09；旧定义 hash `5d5d4fbe…7305` 未改；新测试 3 条；新+旧定义测试 7 passed；ruff/RG pass。
- 全量正确口径（5,481 A 股 codes；22:58:48–23:32:23，33.6min，exit0）：run `bt-300b266d78f18b83`；文件 24,414,306 B，sha256 `293a3c1f82d5b39105e17272eb2c17f9907daad19f2950ffe953b403c5edc50f`；snapshot `1ea29c099cdb7df8dabad2da12ab333f5d071f807053628b41d4217c3b693156`；result `300b266d78f18b83a265ce5a1603ee8adf0955db539324c8109b0ce38227142e`；verdict **PARTIAL**（`no_walk_forward_split`、`return_unprovable_ratio_above_threshold`）；四窗全 PARTIAL；totals **A399/B8083/U117/E1912**（A+B=8,482 entries；PROVABLE 7,945 / UNPROVABLE 537 = A21+B516）；aggregate lift 1.408337、ab density ratio 1.437658、density_A 35.66%/B 24.84%、median_A +24.03%/B +1.71%、A 密度/中位胜 4/4。
- 逐窗：2013 A88/B1957/U18/E400（unprov AB 3.521%；A 密度 40.96%/median +77.54%；B 39.63%/+72.99%；B delisted 9 全未结算）；2014 A94/B1944/U4/E471（3.582%；A 34.09%/+39.83%；B 23.23%/+20.89%；B delisted 8 全未结算）；2015 A102/B1955/U93/E541（9.966%；A 37.23%/−7.17%；B 26.45%/−25.93%；B 10.077%、B delisted 140 全未结算）；2016 A115/B2227/U2/E500（7.985%；A 28.32%/+8.23%；B 16.50%/−17.47%；B 8.307%、173 只仅 8 settled）。**2015 A 绝对中位转负但不能写成 A 输 B（A 密度/中位仍高于 B）**；四窗全 PARTIAL；A/B 不可证实均 >1%。
- 口径/限制：rule 冻结 v1 selected_on=2021-12-31，所有 2013–2016 formation 早于它 → **回顾性 in-sample、非 OOS/非确认性/非 alpha**；`rule_selected_on=None`、`selection_verified=false`、`held_out=false`、四窗 sample_role 全 `not_split`；`walk_forward_report` OOS claimable=false；无成本 gross-only；4 窗重叠非 iid；2013/2014 A/B 接近（77.5 vs 73.0；39.8 vs 20.9），2015 绝对中位转负，不能合并/挑选宣称 alpha。2017–2020 的 10y exit 在 2027–2030 不可得，仍排除；2012 cohort 未纳入（另立项）。2016 与旧 10y 单 cohort 逐 code 0 差异（交叉核对、非独立样本；仅 snapshot 多载 2012–14 价格/行动/基准行；两 run securities 均 5,481，勿抄“5,483/多载2 codes”）。
- 诊断首跑：未传 `--stock-codes` 的 `bt-1f17465b101e5f4b`（A399/B8084/U210/E1913；6,289 证券含 B 股等；st/suspend_status_unavailable；2016 U=20 非旧 U2）保留为 `early_10y_allsecurities_DIAGNOSTIC.*`，不作结论。复核 `review-10y-early` **PASS（must-fix 0；nits 已在本节吸收）**。
- 证据：`docs/evidence/evidence-phase2-10y-early-2026-12-29.json`；`bt10y-early/HANDOFF.md`、`runs/early_10y.{json,summary.json,summary.txt}`、`review-10y-early.md`。

## 7. 联合筛选与早期债务：证据化不收口

- `ws-backtest-extra` 调查（`.planning/2026-12-29-phase2/joint-next/PLAN.md`）：旧 joint 八窗 A=0 事实核对一致（A0/B26614/U2/E4368；八窗 INSUFFICIENT_SAMPLE）；2018–2024 A artifact 各年 ROIC5 最大 0.0753<0.15、≥0.15 通过 0；VOL5≤0.15 仅 J 等；**ROIC≥0.08/0.10/0.15 × VOL≤0.15 各年交集均空**（2019 Q=0.15208 的 vol 为 None/leader 1/3；R=ROIC 0.102 但 vol≈0.966/None）；2016/2017 ROIC 5y 100% 不可评（FY2010–2017 无 usable 直接债务，仅 derived usable=false）且 VOL 通过 0（min 0.162/0.190）；2018 cohort ROIC 仅 C 1/18 可评，2019 起 17–18/19。
- **不是“ROIC 与低波动概念互斥”**：run 70 对/artifact 88 对弱负相关 −0.23；根因是阈值/指标量级错配 + 19 个粗 L1 + 早期数据缺口；旧“四维”实为 4 个 5y 近似，缺 CR/HHI、CapEx/OCF、估值/长期收益；VOL 用 5y std 非原文 10y 增长率区间；leader 0.66 非 1.0；FCF 单年非 5y 累计。
- 决策：任何来源可辩护阈值都不产生交集；要凑 A 只能把 ROIC 降到≤4.67% 或把 VOL 升到~1.0，属看结果调阈值，不做；**不调阈值、不盲目重跑**；formation 后移 2018–2023 不保证 A>0（2018 target 2017 仍 1/18 可评）；≥2019 虽可评但旧阈值仍 A=0。早期债务：backtest.financial 2010–2017 无 usable 直接 loan/bond；main.balance_sheet 2010–2017 有年值但无 available_at/公告/版本，不可盲接成 PIT；仅可作为非 PIT 研究 derived ledger 另立 ETL/对账/复核。**建议不补数、不重跑**；若按原文完整四维做新定义（另立项）须预注册+新指标/测试/独立复核，不能称已实现或 alpha。
- 结论：旧 joint 负结果收口；阈值修订/早期债务补充做不到“事前可辩护且 PIT”，证据化不做；原 `joint_screen` run 未改（bt-b2a58b8e…；A0/B26614/U2/E4368；PARTIAL/INSUFFICIENT_SAMPLE）；不重跑。
- 证据：`.planning/2026-12-29-phase2/joint-next/PLAN.md`、`_joint_analysis.out.txt`、`_counterfactual.out.txt`、`_early_quality.out.txt`、`_yearend_debt.out.txt`、`_debt_union.out.txt`；旧 `reports/217` §9、`evidence-backtest-extras-2026-12-29.json`。

## 8. 独立审计第一轮发现与修正

- `auditor-final` 首轮审计（`.planning/2026-12-29-phase2/AUDIT.md`）：`reports/217` 已完成工作主体 **PASS（真实、可核对）**；must-fix 均属文档：MF-1 22 行修正非空/173 NULL 与 quarantine 的措辞；MF-2 `reports/216` 应 superseded。审计还验证 HEAD `be97733`/ls-remote、仓库干净起、DB 3,325 面板/29,994 v4 candidate/认证列全 0/扩展列全 NULL、4 run 身份与摘要、8 证据与 217 数字一致、ruff/RG；并给份额/官方/退市/Web/10y/joint 可行性与资源：2015–2023 33,094 份/117.197GiB、2023 全量流式约 0.5h、9 年 3.5–4.5h；D 17.87GiB/C 104.51GiB/备份 87.63GiB 不删；C2 0.5–1h、C3 1.5–3h、C4 需 C1–C3；D 不足 29.42GiB 备份可存 C；share 初步 Kaggle 等。
- MF-1 已修：`reports/217` §0/§6、`ops-knowledge-base.md` 改为 22 修正非空保留 flags/rmr 无 quarantine；173 NULL 带 quarantine/values-above/split flag+rmr；190 quarantine 全 NULL；195 rmr=true、unflagged=0；已知错型扫描限定，values_above 风险另列。
- MF-2 已修：`reports/216` front-matter `status: superseded` + `superseded-by: reports/217_FULL_COMPLETION_2026-12-29`（正文未改）；原 STATUS 216 行逐字归档 `reports/219_STATUS_HISTORY_ARCHIVE_2026-12-29_216.md`（historical）；`docs/STATUS` 当前表移除 216 行、214 行引用改 `reports/217`（RG8 通过）；`reports/217` §13 改「reports/214 仍 approved；reports/216 已 superseded」；RG1–RG10 通过。
- 其他审计 nit 处理：`evidence-industry-panel-25metrics-2026-12-29.json` 已改 `verification.backtest_extra_tests` 为 **174 passed**（复核者 174 in 50.50s；早前 172），并新增 `same_snapshot_member_changes`（2021–2024 同成员 19/19；2018–2020 不同成员 18/16/17）；10y 单 cohort 叙述由 §6 更新；147 分类由 §4 更新。
- **最终审计（`auditor-final`，事实快照截至 2026-12-29 23:56；历史年报完成后 Addendum）**：第二轮已完成实质质量 **PASS**；must-fix 4 项均已处理：MF-1 历史 HANDOFF 曾误写全 9 年完成/占位符→已改 IN_PROGRESS，9/9 finalize 后更新 COMPLETED 并重跑 `full_history_summary`/`history_evidence_index`/`cross_year_audit`（见 §9）；MF-2 份额措辞无限定→已加“匿名免费公开、官方 36（含付费/封锁/未取得）+社区 51（24 失败/受限未验证）、不证明私域/未索引不存在”；MF-3 份额缺独立 reviewer→`review-share-exhaustive` **PASS**（must-fix 0，nits 已吸收）；MF-4 收尾文档/提交/推送→本报告/STATUS/README/KB/证据与提交推送在 §13 完成。独立核：v5 parquet↔v4 值 diff 6/0/0、DB candidate 29,994/21,642/rmr2,552/certified0、C 备份 29.42GiB sha 匹配、main 89 不变；退市分类/PDF pages 428/39/153/模型逐窗 133/128/136；Web 测试 57+10y 7（合计 64 passed）、E2E 54/54；10y early run 身份/汇总；MF1/MF2 RG 通过。**历史最终状态经 Addendum 核**：9/9 年 candidate（33,093/32,851/242/198,558/117,621；2020 缺 1 只不编数；2022 1 项 auto issue）；无 C1/C3/C4、未入 DB；残余 fork 版本/25 缩放/3,496 差分/26,047 rmr/109 单位假设已披露；C1/C3/C4/C2 与早期 fork 年份抽样/重跑需另行工作流。详见 `.planning/2026-12-29-phase2/FINAL_AUDIT.md`（含 Addendum）与 `FINAL_AUDIT_facts.json`；**commit 可复核审计证据：`docs/evidence/evidence-phase2-audit-2026-12-29.json`**（审计结论/独立复核/最终测试/剩余项）。

## 9. 官方 2015–2023 历史年报底账（流式 pilot/扩展）

- **FY2015–FY2023 官方年报底账：9/9 年已流式抽成 candidate 账本（作者侧自动校验；未 C1/C3/C4、未入 DB、非认证）。** 分年/流式：逐份 CNINFO PDF 下载→pdftotext→v4-fork 抽取→校验→写 cache/ledger→立即删 PDF/txt，只留少量证据样例；6 条年份 lane×5 workers 并行，实际墙钟约 **2h35min**（22:05→00:40；累计 lane 流时间含重试~6.5–7h；各年 wall 之和 4.88h）；下载/重试累计 **131.512GiB**，D 盘最低 **9.143GiB**（未触 4GiB floor）、峰值临时 92.14MB、峰值 RSS 335MB、本目录 1.867GB（cache ~308MB/evidence ~395MB）；无 429/555（约 5 次连接中断重试后成功）。
- **9 年合计**：reports **33,093**（2020 分母 3,841：002042 在 staging 只有“更新公告”、无有效原报标题→no_valid_title 缺 1，不编数；其余年=canonical）；抽成 32,851 / 失败 **242（0.73%）**；账本 **198,558 行**；非空 **117,621** / 空 80,937；填充率 **59.24%**。逐年（reports/ok/fail；rows/nonnull；fill）：2015 2,531/2,513/18；15,186/7,768；51.15%｜2016 2,810/2,778/32；16,860/8,404；49.85%｜2017 3,053/3,023/30；18,318/9,106；49.71%｜2018 3,231/3,203/28；19,386/9,834；50.73%｜2019 3,447/3,424/23；20,682/10,673；51.61%｜2020 3,841/3,815/26；23,046/11,841；51.38%｜2021 4,417/4,385/32；26,502/18,185；68.62%｜2022 4,796/4,773/23；28,776/20,441；71.03%｜2023 4,967/4,937/30；29,802/21,369；71.70%。
- **final 合并/修复**：`full2023_final`=主 4,966 + fix 4 只（000938/600500/605090/605123；21,369 非空）；`full2021_final`=主 4,417 + fix 2 只（300357/600320：调整表/负值误取修复，18,185 非空）；`full2017_final`=主 3,053 + fix 1 只（300585：封面年 2017 vs 页眉 2016 模板）；2022 `final_sanity all_ok=false` 仅 301359 capex null-claim（`rmr=true`/`auto_consistency_ok=false`，保留在 auto_verify_issues）；其余 8 年 all_ok=true；失败分类：bs+cf not found 132、bs-only-capex 56、cf-only 30、全页无文本 19、bs-only-no-value 5。extractor_history.py 在 planning（fork of v4 sha93c866aa…；v4 19/19 回归通过），未改 tracked/旧 official-fin/DB。
- **质量限制（不得略）**：`requires_manual_review` **26,047 行/15,547 只（47% 报告）**未人工审；nonnull 117,621 仅作者侧自动一致性，**不等于语义正确**（v3→v4 195 错值教训）；失败 242 未 OCR/替代源。跨年 sanity（`cross_year_audit.json`，非 C3）：可比 105,763 项→102,267 相等、**3,496 差异（3.3%）**、其中 **1,935 项 >5%**；**25 项明确 ×1000/×1e6 缩放**（2018 002594 short/long/bond/due ×1000、2019 002594 反向、2017 600115 ×1e6 等）；`元(assumed; 无明确单位词)` 非空 **109 行**；256 只股票 ≥3 big diff；其余为重述/列口径/调整表/抽取差异候选，未逐只判定；未据此改值（除外 300357/600320/300585/2023 4 只经重跑修复）。
- **残余版本风险**：full2018/full2022 跑于较早 fork；full2019/2020/2016/2015 含 CN/负号/封面补丁但不含 BS 首次执行调整表评分补丁；2017/2021/2023 已用后补丁修复/合并。若 2018–2020/2015/2016/2022 存在同型（300357/600320）首次执行调整表报告，可能有未发现的同类错值；建议先用最新 fork 抽样 100–200 只或重跑相关年份（重下载约 84GiB，并行 2.5–3h），并做 C1 抽检（优先 2023–2020；必查 301359、300357/600320/300585、002594/600115、109 单位假设行、3,496 差分、26,047 rmr、242 失败）。**C1 独立逐值、C2 available_at、C3 比较列/重述、C4 认证均未做；未写 DB；任何数字不得称正确/认证/完整。**
- 证据：`docs/evidence/evidence-official-history-2015-2023-2026-12-29.json`（full_history_summary 嵌入）；`official-history/HANDOFF.md`（00:45 COMPLETED 9/9 + 上述限制）、`PILOT_REPORT.md`、`full_history_summary.json`、`history_evidence_index.json`、`cross_year_audit.json`、`runs/full20*/{summary,ledger.parquet,ledger.jsonl,final_sanity,failures,failure_classification}.json`；复核仅作者侧 + 审计 Addendum（见 §8），无独立 C1/C3。

## 10. 测试、门禁与数据库验证（收尾）

- 本轮新增/修改代码测试：Web 两文件 **57 passed**（33 artifact+24 DB）；10y early 测试 3 条（与旧定义测试共 7 passed）；ruff 改动 .py 通过；RG1–RG10 通过（`check_rework_guards.py` exit 0；含 216 superseded/STATUS 归档/216 引用清理后的最终状态）；`session_preflight`（收尾前）见最终记录。
- 正式库 verify：`import_official_financial.py --verify-only` v5 **22/22 PASS**；`import_backtest_db.py --verify-only` **PASS**（11 表 23,304,194 行；main 89 不变）；导入报告 main before/after 指纹 `e83b41fd…` 相同；`official_financial` 未创建；v5 candidate 29,994 行、非空 21,642、rmr 2,552、certified 0、available_at 0。
- 备份：D 保留 `PRE-BACKTEST`（28.79GiB）、`PRE-INDUSTRY-PANEL`（29.42GiB）、`PRE-OFFICIAL-CANDIDATE-20261229-081015`（29.42GiB）；本次 v5 备份 `C:\VD-backup-accept\valuedashboard.PRE-OFFICIAL-CANDIDATE-20261229-153443.duckdb`（29.42GiB，sha `b24c4ec3…`）；不删任何备份。
- 最终（2026-12-30 00:48–00:50 收尾复跑）：industry 3 文件 **101 passed**；importers **34 passed**（面板 18+官方 16）；Web 两文件 **57 passed**（33 artifact+24 DB；1 个 Starlette/httpx 弃用 warning）；`test_backtest_*.py` **17 文件 177 passed**（含新 10y early 3 条）；合计 **369 passed**；改动 `.py` ruff **All checks passed**；`import_official_financial --verify-only` v5 **22/22 PASS**、`import_backtest_db --verify-only` **PASS**（11 表 23,304,194 行、main 89 不变）；收尾文档落盘后 RG1–RG10 通过、`session_preflight.py` PASS、工作区干净（见 §13/提交门禁）；DB 无其他写入。

## 11. 未做 / 下一步（如实登记）

- 份额：保持 blocked/not_covered；如未来付费/授权可考虑第三产业年鉴等，但为付费且仅服务业子集；2023 普查 XLS 仅一次性证据；不做部分口径变体/插值。网络检索受平台 401/403/429/JS 等因素限制；已核查官方 36（含付费/封锁/未取得）+ 社区 51（24 失败/受限未验证；13 免费但非行业口径），365 文件留痕；在匿名免费公开、未绕过授权原则与已核来源内未找到合格数据；不证明受限/私域/未索引分享不存在。
- 官方 2024：C2 002538 冲突待裁、time_verified 未签；C3 全量（12.27GiB、header-aware comparator、修订/重述 triage、独立 review）未做；C1 独立逐值（约 1,296 非空格下限、60–180 人时）未签；C4 不可执行/`official_financial` 未建；5 evidence-only 行/两 nit 已披露；candidate 仍非认证。
- 官方 2015–2023：见 §9；9/9 年已抽成 **candidate**（33,093 报告/32,851 成功/242 失败；198,558 行；117,621 非空；59.24%）；**C1/C3/C2/C4、DB 入库未做**；早期 fork 年份残余风险与跨年 3,496 差分/25 缩放/26,047 rmr/109 单位假设未审；下一步见 HANDOFF §5 与 evidence（先用最新 fork 抽样/重跑 ~84GiB、C1 优先 2023–2020、C3 另立项）。
- 退市：160/304 仍 no cash price；2016/2018 55 条 resolved=0；600978 部分要约未建模/600240 边界；allowlist 模型仅 modelled；未改 engine/主 run；`no_walk_forward_split` 永久 PARTIAL。
- 联合筛选：source-aligned 完整四维新定义/10y 利润区间/5y 累计 FCF/HHI/CR/leader=1.0/估值/长期收益等属另立项，本轮未做；阈值不调；早期债务非 PIT 补数未做。
- 10 年：2017–2020 到期 2027–2030 不可得；2012 cohort 未纳入；新增 2013–2016 为回顾性非 OOS；无成本。
- Web：未跑完整 create_app E2E；DB-only 展示字段缺省；页面不显 data_source；无登录/写。
- 其他：交易成本模型最低佣金/冲击/红利税等未建模（仍披露）；10y 无成本；审计最终版见 §8/收尾。

## 12. 复现与证据索引

- 份额：`ws-share-recon` 36 来源、`share-hunter` 51 来源/365 raw；`docs/evidence/evidence-phase2-share-exhaustive-2026-12-29.json`；`share_official/HANDOFF.md`、`share_hunter/HANDOFF.md`。
- 官方 v5：`official-next/build_v5_deliverables.py`、`run_v5.py`、`v5_summary.json`、`v5_vs_v4_diff.json`、`values_above_scan.json`、`c2_prototype.py`、`c3_feasibility.py`；导入 `scripts/import_official_financial.py --ledger ...v5_proposed.parquet --replace --backup-dir C:\VD-backup-accept`；verify `--verify-only`；`docs/evidence/evidence-official-v5-candidate-2026-12-29.json`。
- 退市：`delist-verify/` 的 `HANDOFF.md`、`classification_phase2.*`、`sources.json`、`nondelist_phase2.*`、`allowlist_optin_model.*`；证据 `evidence-phase2-delist-2026-12-29.json`。
- Web：`app/web/api/industry_research.py`、两测试文件；`scripts/scoped_pytest.py`；`web-next/e2e_server.py`/`e2e`；证据 `evidence-phase2-web-db-2026-12-29.json`；复核 `review-web-db-phase2.md`。
- 10y early：`app/resources/backtest/exploratory_quality_compounder_stock_longhold_10y_early_cohorts.json`、测试 `tests/regression/test_backtest_10y_early_cohorts.py`、`app.cli.main backtest run --source db --definition ... --stock-codes ...`；证据 `evidence-phase2-10y-early-2026-12-29.json`；复核 `review-10y-early.md`。
- 审计/历史：`AUDIT.md`、`FINAL_AUDIT.md`、`official-history/PILOT_REPORT.md`/`full_history_summary.json`、`docs/evidence/evidence-official-history-2015-2023-2026-12-29.json`、`docs/evidence/evidence-phase2-audit-2026-12-29.json`；见 §8/§9。
- 文档：`reports/218`（本报告）、`reports/217`（第一轮）、`reports/216`（superseded）、`reports/219`（STATUS 历史归档）。

## 13. 提交与推送（收尾）

- 第二轮代码提交（基于 `be97733`）：**`53cceb0`** `feat(web): 行业研究 API 支持正式库只读数据源（auto/db/artifact）+ DB 回归测试`（3 文件）；**`907559a`** `feat(backtest): 10 年持有更早 cohort 定义（2013-2016，回顾性探索）+ 测试`（2 文件）。
- 收尾提交（本次）：`docs/reports/218_FULL_COMPLETION_PHASE2_2026-12-29.md`；`docs/evidence/` 新 `evidence-phase2-{share-exhaustive,delist,web-db,10y-early}-2026-12-29.json`、`evidence-official-v5-candidate-2026-12-29.json`、`evidence-official-history-2015-2023-2026-12-29.json`、`evidence-phase2-audit-2026-12-29.json`（审计证据）；`docs/reports/216` superseded、`docs/reports/217` MF-1/MF-2 修正、`docs/reports/219_STATUS_HISTORY_ARCHIVE_2026-12-29_216.md`（historical）；`docs/STATUS.md` 第二轮行；`docs/runbooks/ops-knowledge-base.md` §70（及旧行第二轮注）；`app/resources/backtest/README.md` 第二轮块；`docs/evidence/evidence-industry-panel-25metrics-2026-12-29.json` 174/成员差异修正。按显式路径 `git add`/`git commit -- <paths>`；本报告/提交 hash 以 `git log` 为准（不 `git add -A`）。
- 推送：`git fetch origin` → `git push origin audit-backtest-data-readiness` → `git ls-remote origin refs/heads/audit-backtest-data-readiness` 应等于本地 HEAD；此前远程 `be977337…`，本轮 `53cceb0`/`907559a` + 收尾 docs 提交一并推送；若网络失败须在交付如实告知并保持本地已提交状态。提交后 `git status --short` 清零、`session_preflight` PASS、RG 通过。
