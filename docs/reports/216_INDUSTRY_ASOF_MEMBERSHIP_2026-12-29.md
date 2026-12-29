---
title: 行业历史面板升级为逐期 as-of 动态行业成员近似（mode A）
status: superseded
category: reports
created: 2026-12-29
last-reviewed: 2026-12-29
related: reports/214、reports/211、reports/212
superseded-by: reports/217_FULL_COMPLETION_2026-12-29
---

# 行业历史面板升级为逐期 as-of 动态行业成员近似（mode A）

## 0. 结论先说（给用户的人话）

- **行业历史面板不再拿「最新行业标签」倒推历史**：`scripts/industry_screen.py` 默认口径从 L
  `latest-restated`（每只股票用全库最新标签回填所有年份）改为 **A `as-of` 逐期动态成员**——每年 5 月 6 日
  只看当时已公开（`available_at <= as_of 15:00`）的行业标签。这是用户原始参考文档「量化回测五大暗坑」第 4 条
  （行业分类动态历史变迁 / 未来函数）的直接落地；不需要抓新数据，只用正式库 `backtest.industry` 已有的
  逐期季度标签。
- **同时把 as-of 时点严格用到财务/股本/估值**：L 模式此前读的是「最新重述值 + 最新股本」（无 cutoff）；
  A 只读 `available_at <= as_of` 的原始/首次/显式更正值，`not_mapped` 派生账本也被 cutoff 过滤；PE/PB
  的股本与历史年点同样按各自 cutoff 取。
- **真实重算（正式库只读，2018–2024 七个目标年）**：A artifact 覆盖 **1,949/2,128 ok（91.59%）**，旧 L
  为 1,958/2,128（92.01%）——只少 **9 格**（集中在 2018–2019）。**338 只次**行业归属发生变化
  （2018 目标年 161 只、2019 年 120 只、2020 年 57 只；2021–2024 为 0）；**904 个指标格**数值/空值变化，
  其中 322 格发生在成员未变的 2021–2024，来源是 as-of cutoff（财务/股本）而非成员变化。
- **仍然不是官方认证 PIT、不可回测、不构成 alpha**：行业标签全 `certified=False / pit_verified=False`，
  `available_at` 为法定披露截止/年报可见代理（CSMAR Indcd 季末标签，可能滞后/回填）；数仍只用于行业层面
  研究/筛选。**旧 L artifact 保留为历史对照，不再作默认面板**（`--membership latest` 或 `--artifact` 旧路径
  仍可读）。`reports/214` 的 D1–D4（正式库 `backtest` schema、`--source db` 回测、guard 重跑、5 年持有、
  结论「无 alpha」）不变；本报告只更新其 §6 行业历史面板（D5）的标签/时点口径。

## 1. 需求与依据

- 用户参考文档 `额外资料/‎Google Gemini.md`「2. 行业分类的『动态历史变迁』」：行业分类会随时间变化，
  「回测必须使用对应历史时点的行业分类，不能直接拿当前行业标签回填」——这是「极其隐蔽的未来函数」。
- 交接文档 `HANDOFF_NEXT_SESSION.md` Step B：行业面板/筛选是回测闭环后的下一步；`reports/214` §10 把
  「逐期 as-of 动态行业成员」列为行业未做项之一。
- 接手时状态：`reports/214`（2026-12-18）交付了「研究用近似」行业面板（L latest-restated），文档自认
  「非逐期 as-of 历史成员」。本轮把它升级为 as-of 近似（仍非认证 PIT），不推翻其余交付。
- 数据事实（只读探针）：`backtest.industry` 有 302,936 行逐期季度标签（`report_date`=季末；`available_at`=
  法定截止/年报可见代理；`certified` 全 False、`pit_verified` 全 0）；csrc_2012 每股有 1–5 个不同 L1
  （604 只 2 档、111 只 3 档、15 只 4 档、2 只 5 档）→ 逐期标签确实能反映行业变动；无需新抓数据。
- 为什么没有选「退市强制按最后一交易日收盘结算」：上一轮独立调研 `delist-settlement-research-flash.md`
  写明 16 条无现金补偿只证实「无补偿」、不证实残值，**不得填 0 或末价**；强用末价等于把缺失当可信，
  违背用户「缺失不能冒充可信」。保留 UNPROVABLE 并在 `reports/214` §5 披露；本轮不动 longhold。

## 2. 口径与实现

- **模式**：`app/core/backtest/industry_panel.py::compute_industry_panel` 新增 mode `A`（与 P、L 分离，不改
  P/L 既有行为）。
  - 行业成员：`data.industry_as_of(code, cutoff=as_of 当日 15:00, taxonomy, level, certified_only=False,
    allow_latest=False)` → 取 `available_at <= cutoff` 的最新可得标签；`effective_from/to` 沿用现有逻辑。
  - 财务：`l_descriptive` original-first（同 L 的清洗谓词）+ **cutoff 仍生效**。为拿到 separate
    `not_mapped` 派生账本（`interest_bearing_debt`/`capex`，否则 ROIC/capex/fcf 结构性全 null），
    `build_stock_metrics`/历史 `annual_period_financial_at` 以 `allow_latest=True` 调用，但
    `annual_period_financial_at` 对所有 obs（含 derived 行）仍过滤 `available_at <= cutoff`；**不是**
    latest-restated。`industry_as_of`/`total_shares_at` 保持 `allow_latest=False`。
  - 估值：PE/PB 用 as-of 价格日收盘 × as-of 总股本 / 目标年归母净利润/归母权益；历史 5 个年末点各用
    `年末 15:00 cutoff`（同 P 的时点做法，A 也这样做；L 此前用无 cutoff 最新值）。
  - 显式 `panel.cutoff` 晚于 as_of 15:00 → 拒绝（A 守卫）。
- **引擎审计/判定**：`run_backtest` 对 `industry_panel` 的 mode A 返回 `verdict=PARTIAL`，
  `reason_codes=["asof_uncertified_approximation","backtest_eligible=false"]`；audit `pit_only=false`、
  `latest_restated_used=false`、`backtest_eligible=false`；payload `mode="A"`、`cutoff`、`backtest_eligible=false`；
  warnings 含 `asof_uncertified_view`、`backtest_eligible=false`、
  `industry_labels_uncertified_asof_available_at_proxy`，以及
  `asof_uncertified_uses_not_mapped_derived_inputs:capex,interest_bearing_debt;NON_PIT;NOT_backtest_eligible`。
- **CLI/artifact**：`--build --membership {asof,latest}`（默认 asof）；A 默认输出
  `.planning/2026-12-28-backtest-next/industry/industry_history_asof.json`（schema 仍 `industry_history_v1`、
  `artifact_id=industry_history_2018_2024_A_asof_uncertified_approx_db`）；`--membership latest` 仍写旧 L
  路径。查询默认读 A 新路径；旧 L 可用 `--artifact <旧路径>` 读。artifact 校验接受 L/A，拒绝 A 宣称
  `backtest_eligible=True`/`pit_certified=True`/缺 banner/scope-year-row mode 矛盾。A 的 `not_covered` 去掉
  `dynamic_asof_industry_membership`（由未认证近似覆盖），其余未覆盖项与局限保留并新增 A 专属局限。
- **清理**：`tests/regression/test_backtest_pit_panel.py` 原有一个 pre-existing 红灯（guard 补丁加了
  `cninfo_report_period_mismatch` 后，revision fixture 缺 `mismatch=False` 被隔离）已修；属既有测试夹具
  问题，与 A 无关（修后该文件 20 passed）。

## 3. 结果（A artifact，正式库只读重算）

运行：`--build --membership asof --source db --write-csv`，2026-12-29 00:24–00:41（load 715.3s、总
1,041.5s；数据快照 hash `f5d164c15d9d691c42e543c70dc2857a2ae4974af945881146af9d1f712fa2d8`；artifact
1,405,360 B；run JSON 7 份在 `industry/runs/panel_A_<as_of>_<tax>_A.json`）。每年 verdict 均 `PARTIAL`
（`asof_uncertified_approximation`、`backtest_eligible=false`），非 CERTIFIED/非 alpha。

| 目标年 | as_of | taxonomy | 上市池 | 未知/未映射 | A 映射成员 | A ok/304 | L ok/304 | 归属变化只 | 指标格变化 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 2018 | 2019-05-06 | csrc_2012 | 3,626 | 0 | 3,626 | 282 | 288 | 161 | 215 |
| 2019 | 2020-05-06 | csrc_2012 | 3,848 | 0 | 3,848 | 282 | 285 | 120 | 192 |
| 2020 | 2021-05-06 | csrc_2012 | 4,349 | 42 | 4,307 | 276 | 276 | 57 | 175 |
| 2021 | 2022-05-06 | csrc_2012 | 4,810 | 80 | 4,730 | 277 | 277 | 0 | 124 |
| 2022 | 2023-05-06 | csrc_2012 | 5,173 | 184 | 4,989 | 273 | 273 | 0 | 94 |
| 2023 | 2024-05-06 | csrc_2012 | 5,367 | 241 | 5,126 | 279 | 279 | 0 | 75 |
| 2024 | 2025-05-06 | capco_association | 5,414 | 241 | 5,173 | 280 | 280 | 0 | 29 |
| **合计** | | | | | | **1,949** | **1,958** | **338 只次** | **904** |

- 19 个 L1 行业 × 7 年 = 133 行 × 16 指标 = 2,128 格；A ok 1,949（91.59%）vs L 1,958（92.01%）；
  null 全带原因、不填 0。A 的 179 null 中 `roic_nopat_median` 11（`no_effective_roic_nopat`）等，覆盖不足
  仍如实披露。
- 逐期标签实际选中分布（`label_profile`，全部年份 `certified_true_count=0`、`pit_verified_true_count=0`、
  `available_at_max <= as_of`，即无未来标签）：2018→以 2019-03-31 为主（3,622/3,626，available 2019-04-30）；
  2019→2020-03-31（3,845/3,848）；2020→2021-03-31（4,305/4,307）；2021→2022-03-31（4,727/4,730）；
  2022→2023-03-31（4,986/4,989）；2023→2023-03-31（5,047/5,126，另 79 只为 2022-12-31）；2024→
  2025-03-31（5,165/5,173，另 8 只为 2024-09-30）。对比 L 的 2018 年：**3,522/3,626 只用的是 2023-03-31
  标签**（即「最新回填」未来函数），A 改后主要用 2019-03-31。
- **行业归属变化示例**（A vs L，同名同 code 不同）：300313 租赁和商务服务业→农、林、牧、渔业；300344
  制造业→信息传输、软件和信息技术服务业；300125 科学研究和技术服务业→制造业；300192 制造业→教育；
  300416 制造业→科学研究和技术服务业；300475 制造业→批发和零售业；300592 文化、体育和娱乐业→批发和零售业；
  000666 制造业→金融业。338 只次中 2018 161、2019 120、2020 57；2021–2024 的 A 标签与 L 最新标签相同（0 变化）。
- 指标 ok 数 A vs L：ROIC(NOPAT) 中位 122/122；5 年 113/114；经营口径 5 年 121/122；hurdle 占比 122/122；
  利润波动 90/91；亏损年数 133/133；CR3 125/126；CR5 122/124；HHI 131/132；龙头稳定 124/126；
  CapEx/OCF 126/126；FCF/净利 108/108；PE 127/127；PB 131/131；PE 分位 126/126；PB 分位 128/128。
  降的都是成员/覆盖微调，没有指标公式变化（仍复用 `compute_industry_panel` 16 指标，未另写公式）。

## 4. 与旧 L 的差异及归因（怎么读这张 diff）

- `diff_L_vs_A.json`：904 个变化格 = 2018–2019 的 407 格（成员变化 281 只次 + cutoff 财务/股本）+ 2020 175
  格（成员 57 只次 + cutoff）+ 2021–2024 的 322 格（**成员 0 变化，纯 cutoff**）。方向（对 roic_nopat_median/
  pe_median/pb_median/roic_hurdle_share 可比格）：2018 up17/down45、2019 up11/down36、2020 up8/down33、
  2021 up4/down30、2022 up4/down29、2023 up4/down22、2024 up1/down0。
- **归因边界**：A 的构建用 CLI 默认 `date_from=2014-04-02`（2,703 交易日；prices 10,089,684；actions 36,081；
  benchmark 2,702）；旧 L artifact 当时因内存把 `date_from` 收窄到 `2014-12-24`（2,523 交易日；prices
  9,671,461；actions 34,183；benchmark 2,522）→ **两次 snapshot_hash 不同**（A `f5d164c1…`；L `48ab64bf…`），
  `financial_observations`(4,482,060)/`industry_observations`(302,936)/`share_observations`(221,141)/
  `annual_metric_supplement`(1,524) 相同。多出的 2014 上半年价格行不落在 2018–2024 任何「年末点 / as_of
  当日」上（2014-12-31 与之后日期两版都有）；且 2021–2024 成员 0 变化仍有 322 格差异，只能来自 cutoff。
  因此可把差异主归因于 (i) 2018–2020 逐期成员变化 338 只次 + (ii) A 的 as-of cutoff 财务/股本/估值
  （L 为无 cutoff 最新值）。但**不能把 A 与 L 当作同一 snapshot 的严格对照实验**；要同 snapshot 对照需用
  `--date-from 2014-12-24` 重跑一次（约 17min；本轮未做，如实披露）。
- 影响方向不构成 alpha 或「新旧谁更好」的结论：A 只是把历史时点对齐；部分指标上调/下调皆有（多数下调 但
  也有上调），各年差异有合理来源（行业成员换组、as-of 财务/股本）。本报告不作数据挖掘式择优。

## 5. 局限与未覆盖（必须随结果一起读）

- **仍非官方认证 PIT**：所有行业标签 `certified=False`、`pit_verified=False`；`available_at` 为法定披露截止日/
  年报可见代理（CSMAR Indcd 季末标签，可能滞后、被后续期回填订正或与当时实际分类不一致）；未逐份官方认证，
  不称「可信 PIT 行业面板/行业 ROIC 认证」。`research_approximate`、`official_certified=false`、`pit_claimed=false`、
  `backtest_eligible=false`、`alpha_claimed=false`、`investment_advice=false`。
- **A 是未认证近似**：verdict 恒 PARTIAL + `asof_uncertified_approximation/backtest_eligible=false`；只能用于
  行业层面研究/筛选，不得进回测、不得作 alpha/投资建议。
- **财务派生输入非 PIT**：ROIC/capex/fcf 可能用到 `not_mapped` 派生账本（interest_bearing_debt/capex）；A 允许
  读取且 derived 行同样过滤 `available_at<=cutoff`（见 `non_pit_latest_only_derived_inputs`/ledger sha），
  但不是官方报表科目映射，不能当 PIT 认证值；ROIC 有效覆盖仍低（ok 只表示该行业有有效观测，n_effective/n_total
  逐格披露；hurdle share 分母是 n_effective 非全体）。
- **年份/分类断点**：taxonomy 在 as-of 2025（target 2024）从 csrc_2012 切到 capco_association，2024 与
  2018–2023 不可严格同比。
- **未覆盖（不造数，8 项）**：行业个股长期收益中位数/正收益比例（5/10 年）、PE/PB 10 年日频分位、10 年龙头
  稳定性、10 年利润波动、全行业真实份额、TTM 对齐。逐期 as-of 动态行业成员已由 A 的未认证近似覆盖
  （不再列 `not_covered`，但仍非认证 PIT/不可回测）。
- 银行/金融及缺 operating_profit/税/有息负债/capex 等字段的成员未入 ROIC 样本；5 年指标严格（缺年→null+
  missing_periods）；利润波动/亏损年数为 5 年窗口；PE/PB 为 5 个年末点近似、负利润/负权益不入样。
- 旧 L artifact 仅作对照，不得再作默认面板；`reports/214` 中 L 的行业数值/覆盖率不再作当前结论（其 D1–D4
  回测结论继续有效）。

## 6. 独立复核（PASS，无阻塞 must-fix）

- **引擎/口径**：`.planning/2026-12-28-backtest-next/reviews/review-asof-engine.md`。首轮 FAIL→**MF-1**（A 的
  ROIC/capex/fcf 在真实库结构性全 null，因 `allow_latest=False` 拿不到 not_mapped 派生账本）已修→追加复核
  **PASS**；**MF-3** pre-existing 红灯（`test_backtest_pit_panel.py` 的 revision fixture 缺
  `cninfo_report_period_mismatch=False`）由 Lead 修（20 passed）；**MF-2** 由 `ws-driver` 补「derived cutoff
  正/负例 + 真实库 000002 ROIC 非空」测试后闭合。A 的 `allow_latest=True` 只用于财务派生账本并入，所有 obs
  （含 derived）仍过滤 `available_at<=cutoff`；标签/股本仍 as-of；P/L 未被改。
- **artifact/CLI**：`.planning/2026-12-28-backtest-next/reviews/review-asof-artifact.md` —— **PASS（must-fix 0；
  MF-1/MF-2/MF-3 全部闭合）**。独立核实：递归扫描 artifact 中 `certified/pit_verified/backtest_eligible/
  official_certified/pit_claimed/alpha/latest_restated_used/pit_only` 为 true 的命中 = 0；7 个目标年选中的标签
  `available_at_max` 分别 2019-04-30/2020-04-30/2021-04-30/2022-04-30/2023-04-30/2023-04-30/2025-04-30，
  全部 ≤ as-of 15:00，`certified_true/pit_verified_true` 全 0，`report_date` 分布与独立 DB SQL 一致，无未来
  标签/无误标；runs 的 7 个 payload `mode=A`、cutoff=各自 as_of 15:00、result_hash/snapshot `f5d164c1…`
  与 artifact 一致；独立复算 2020/A 与 2020/K 两个行业各 3 个指标（共 6 单元）**位级相等**；独立 SQL 复核
  成员 L1 变化 338 只次、指标格变化 904 与 diff 一致；对 2021/A（47 只、A/L 成员集合完全相同）独立复现
  A vs L：22/47 只 A 的 as-of 股本 ≠ L latest（如 000798 319,455,000 vs 365,858,712）、1/47 归母净利不同
  （300511 原报 vs later_revision），证明 2021–2024 的 322 格纯属 cutoff 效应、价格窗口差异不参与任何指标
  （A 价格窗口是 L 超集、年点最早 2014-12-31 两版都有）。**non-blocking nits**：N-1 证据文件实际名 12-29
  （本报告/STATUS/KB 已统一）；N-2 artifact 顶层无 `mode` 键（scope/year/row 有，同 L schema）；N-3
  `definition_template` 仍指 L 模板（guard 已说明 A 覆写）；N-4 A/L 非同快照（已披露）；N-5 CSV utf-8-sig
  BOM（已声明 encoding）；N-6 显式 cutoff>as_of 守卫已补测试（本报告下方）。
- **测试**：`tests/regression/test_industry_screen.py` + `test_industry_asof_panel.py`（真实 A artifact 可选测试
  已转通过；新增 N-6 cutoff 守卫用例）→ **91 passed / 0 failed**（含可选真实库测试）；加
  `test_backtest_pit_panel.py` → **111 passed**；ruff 全绿；`scripts/check_rework_guards.py` RG1–RG10 通过。
- **结论**：A artifact 可作为「逐期 as-of 动态成员、未认证研究近似、非 PIT、不可回测」的新默认；
  **不得称官方 PIT/alpha/可回测**。

## 7. 复现命令（worktree 根）

```powershell
# 1) 重建 A artifact（正式库只读；约17min、峰值约18GB；本 worktree 无 data/ 需显式传正式库）
uv run --locked python scripts/industry_screen.py --build --membership asof --source db `
  --db-path "D:\Mr.Q\掌控经济\value-dashboard\data\valuedashboard.duckdb" `
  --output .planning/2026-12-28-backtest-next/industry/industry_history_asof.json `
  --runs-dir .planning/2026-12-28-backtest-next/industry/runs --write-csv

# 2) 查询/筛选（默认读 A artifact；旧 L 用 --artifact 旧路径）
uv run --locked python scripts/industry_screen.py --list-years
uv run --locked python scripts/industry_screen.py --year 2024
uv run --locked python scripts/industry_screen.py --metric roic_nopat_median --top 5 --year 2024
uv run --locked python scripts/industry_screen.py --industry 制造业 --year 2018

# 3) 与旧 L 对照（脚本只读 artifact+DB；输出 planning/diff/）
uv run --locked python .planning/2026-12-28-backtest-next/compare_L_vs_A.py
uv run --locked python .planning/2026-12-28-backtest-next/make_evidence.py

# 4) 定向测试 / 静态 / 门禁
uv run --locked python scripts/scoped_pytest.py tests/regression/test_industry_screen.py tests/regression/test_industry_asof_panel.py tests/regression/test_backtest_pit_panel.py -q
uv run --locked ruff check app/core/backtest/industry_panel.py app/core/backtest/engine.py scripts/industry_screen.py tests/regression/test_industry_screen.py tests/regression/test_industry_asof_panel.py tests/regression/test_backtest_pit_panel.py
uv run --locked python scripts/check_rework_guards.py
```

## 8. 证据索引

- 机器证据：`docs/evidence/evidence-industry-asof-2026-12-29.json`（本报告硬数字来源：artifact sha/字节、
  build/provenance、coverage、label_profile、diff 汇总、limitations）。
- planning：`.planning/2026-12-28-backtest-next/`：`PLAN.md`、`industry/industry_history_asof.json`、
  `industry/runs/`、`industry/industry_build_asof_db.log`、`diff/diff_L_vs_A.{json,md}`、`cli/`、`reviews/`、
  `driver/`（ws-driver 小样本证据）。
- 旧对照：`.planning/2026-12-18-backtest-delivery/industry/industry_history.json`（L artifact，旧）。
- 相关报告：`reports/214`（交付；D5 旧 L 口径由本报告局部取代，D1–D4 继续有效）、`reports/211`/`212`（背景）。

## 9. 未做 / 下一步

- 未做：同 snapshot（`--date-from 2014-12-24`）的 A/L 严格对照；官方认证行业标签（CAPCO/CSRC 官方列表→认证
  PIT）与 C4 认证账本；ROIC/capex/fcf 的官方原值（CNINFO 年报 PDF 全市场抽取）；行业个股长期收益/10 年估值
  分位/10 年龙头/10 年波动/全行业份额/TTM 对齐；Web 页面接入。正式库未写入 `industry_panel_history`。
- 下一步建议优先级：①（可选）同 snapshot 重跑 L 以严格量化 A 的成员/cutoff 效应；②行业个股长期收益中位/
  正收益比例（用户文档「收益率中位数」维度，可复用现有行情+财务重建）；③ROIC 原值认证（PDF 抽取/官方报告；
  大工程，另立里程碑）；④如要做认证 PIT 行业标签，先接官方 CAPEX/CSRC 结果列表并独立审（不要重走无限认证支线）。
