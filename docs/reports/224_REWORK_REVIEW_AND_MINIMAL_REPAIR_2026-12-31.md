---
title: 第二轮审计的返工复核：撤掉无效控制、修正因果与优先级
status: approved
category: reports
created: 2026-12-31
last-reviewed: 2026-12-31
supersedes: reports/221_REWORK_ONBOARDING_ARCHITECTURE_ROUND2_2026-12-31.md
audit-baseline: c3686b05e508b306e5c40e551d9d4f9937460489
related: reports/211_REWORK_COGNITIVE_AND_ARCHITECTURE_AUDIT_2026-12-13.md
---

# 第二轮审计的返工复核：撤掉无效控制、修正因果与优先级

> 本报告是 `reports/221_REWORK_ONBOARDING_ARCHITECTURE_ROUND2_2026-12-31.md` 的返工修订；221 的正文不改，保留为
> 历史。直接触发是用户 2026-12-31 晚的追问：「搞这么快？有没有派 agent 审查看看你做的怎么样？有没有越搞越复杂，
> 有没有用大问题掩盖小问题？有没有依据极简原则修理？」此前两组 `verify-*` 只复核数字与实现，未审极简、因果与
> 优先级；本轮新派 three critics（minimalism / masking / fresh-regression）独立复核，结论是**要收回自己的一部分产出，
> 而不是再加一层规则或报告**。

## 0. 一页结论

1. **越搞越复杂：是，主要是审计产物，不是产品代码。** 上一轮 7 个提交 `22 files / +4,712 / −152`；其中证据/报告/
   文档占新增约 **93%**，`app/`、`frontend/` 零改动，真正删除的生产代码只有 80 行零引用脚本。把审计写得更长，
   但没把产品问题修小，等于增加了仓库的阅读与维护面。
2. **用大问题掩盖小问题：部分成立，必须纠正。** 221 把“审查无界、验证不足、分支真相”收束成“三条过程级根因”，
   但证据只支撑其中一部分；同时它把本分支仍开放的三个产品 P0（`ResultColumn` 对象契约、Web 空库初始化锁、
   `_clean_overrides.py` 顶层 import 即 DELETE）留在“合入 a3a13ba 时摘取”的括号里，读起来像已有修复。**本报告把
   它们提到显眼位置：本分支未修、本轮也不修，除非另开实施任务。**
3. **根因重分层：1 个已证实边界问题 + 1 个部分证据的假设 + 1 个已证实但未解决的事实。**
   - **已证实**：214 §1 记录的“review35–41 无限深挖被叫停”，显示审查范围/验收边界在一个具体事件里失控；
   - **部分证据**：212 的 12 轮 review、48 次同一 AST 文件、威胁模型后置；但两次 REJECT 摸到的是真实 fail-open，
     212 最终在列明残余后 ACCEPT——这是审查有效的反证，不能只写成“审查无界”；
   - **已证实但未解决**：编号/基线是分支私有的。211/212 之间、我方 221 与并发分支 221 之间都真实撞号；
     **预检 WARN 没防住 221**，这份报告取 224 只是又向前取号一次，不是锁。
   - **撤回**：“内部 PASS/认证冒充完成”不成立。212 的 REJECT/最终 ACCEPT、214 §4.4 主动撤回旧 CERTIFIED、
     220 明确写出未完成项，都是反例；214 只能证明一把具体的范围越界，不能支撑一个普遍根因。
4. **极简原则：上一轮基本没做到；这次先做减法。** 已回退 `session_preflight` 的报告号检查（−271 行代码+测试，
   避免与 RG6 形成第二套编号实现），保留真正小而有效的部分（10 行 `pre-merge-commit` 转发、fail-open 复用现有
   `audit_log`、安装器定位修复、删两个零引用脚本）；并修复三个独立复核抓到的真实小缺陷。靶向回归 **90 passed**
   （不是上一版的 95：8 个报告号测试已删，新增 3 个针对真实缺陷的测试）。
5. **证据不可删，但不会再写大**。仓库规则是 `docs/evidence/` 证据只增不改，因此我没有删除上一版 3,433 行 raw
   evidence 或两份旧 verification 来“制造”行数下降；本轮不再新增同等体量材料，只增加一份小型最终验证 JSON。
   **代码/测试净增（口径 `.githooks + scripts + tests`，含删两脚本 −80）从 +332 降到 +111（回退 −271、修复 +59/−9 即净 +50，净减 −221）**；
   但整仓 tracked 总净增没有等额下降（截至独立复核实测仅少约 14 行，且新验证 JSON 还会加），审计产物仍占大头，这是需承认的遗留成本。
6. **GitHub PR=[]**；实际历史是本地 15 个 merge 提交、两条根提交、多棵并行分支。当前审计分支仍只是候选修复线，
   产品 P0 与数据 P0 都未被本轮替换为“完成”。

## 1. 范围、时间点与编号

- 审计基线为 `c3686b0`（211 的交付）；上一版 221 最终提交到 `6cdd77b`。返工期间新增：
  `00833cb`（回退报告号预检）、`23326a7`（三处控制缺陷修复），及本报告/验证提交。`app/`、`frontend/` 仍无改动。
- 并发 `audit-backtest-data-readiness` 在审计期间持续推进（16:10 到 `a2fd6c3`，含报告 220/221/222/223；其远端仍是
  `f2a46b8`）；我方原 221 与对方 221 是同号不同文件。**我方已用本报告（224）取代旧 221 作为当前解释**，
  旧的物理文件保留为历史；对方 221–223 在该分支合入前仍需按合并时规则重编号（后取号者改名，不能只加 note）。
  本机“下一空闲号”随时间移动，不是稳定事实；这也是删除报告号 WARN 检查的原因。
- 证据：上一版 `evidence-architecture-rework-2026-12-31.json`（3,433 行 raw，保留）、`evidence-onboarding-2026-12-31.json`、
  旧 verification 两份（历史）；本轮另增 `evidence-architecture-verification-rework-2026-12-31.json` 为当前验证。
  证据只增不改；旧 raw 里的 14:15 观察（active=`1c7ce03`、next=`222`）已过期，以本报告与最终验证快照为准。
- 未读/写正式库、未运行 Web、未跑全量 S1、未做真实新人计时、未看 GitHub PR 讨论（API 实测为空）。

## 2. 上一轮证据哪些站得住、哪些要收回

### 2.1 站得住的量化（12-13~12-30，所有 refs，非 merge 去重）

| 事实 | 值 |
|---|---:|
| 窗口提交 / `fix` / `docs` / `feat` | 360 / 184 / 87 / 57 |
| 12-18 单日提交 | 152 |
| fix-first 提交 / fix / fix(sql) | 181 / 144 / 90 |
| `_sql_readonly_ast.py` 被提交次数 | 48 |
| 96h commit 对（后一个 fix） / fix-first 对 | 227（179） / 139 |
| 12-29/30 收口提交 / 文件 / 净 diff | 13 / 56 / +35,186−334 |

- `fix` 不是 Bug 数；96h 同文件重合是风险入口，不是因果。外部证据与复算命令在 raw JSON；窄口径固定，**不再追加
  “三条过程根因”的普适结论**。
- 本轮第 3 个 critic 独立复算窗口 360/184/87/57、181/144/90、152、48、128,274/1,810 与报告原数一致；它没有推翻
  数值，只推翻了结论放大与证据/报告体量。

### 2.2 四条链路的结果与边界

- **SQL 证明器（fix-first）**：48 次改同一 22,097 行 AST/守卫族，139 对同文件全为 fix。支持“范围/威胁模型后定、
  按例修补成本高”；但 212 的两次 REJECT 抓到真实运行时 fail-open，最后在明确残余下 ACCEPT——审查有产出，
  不是“PASS 冒充”的实例。可行动项仍是**收紧威胁模型与形态测试，而非再扩写**。
- **回测/行业审查潮（audit-backtest）**：12-18 有 129 提交、23 个 review 号（11–40）。214 §1 明记范围扩张被用户叫停，
  是“审查/验收边界失控”的直接证据；9ea1a21、61ae4f3 是主动撤回认证，是反例，不应算作“冒充完成”的证据。
- **12-29/30 与 12-31 收口**：218 仍列未做；并发 220 初版公开承认 C3 全表 HOLD/C4 未执行及 `000530 long_loan`
  潜在回归；14:58 并发 221 随即执行了 **C4 scope-limited A**（仅 `capex_gross`，写 `backtest.official_financial`，
  独立 Gate/执行后 closure PASS），但其自述全表 C4 未签、C3 全表 HOLD、candidate 仍 v5、000530 仍开放。
  **数据正确性不归本报告验收**；它们仍是 audit-backtest 的待办，不能因为“根因叙事”而被降成脚注。
- **旧链复验**：`035b3fa`、`867ac20`、`dc3c923→b7e888a`、`d320ab4`、`d517d16` 的存在与范围沿用 211 复核；
  窗口内原生 revert=0 不代表没有回滚。

### 2.3 当前仍未解决的具体项（优先级）

**本分支产品 P0（本轮未修）**：

1. `app/web/api/screening.py` 的 `ResultColumn` 对象列会被并入 `set`（未哈希对象抛 `TypeError`）；前端/服务端仍按
   `string[]` 与对象两种形状保存/加载。a3a13ba 有修复（`7852b54`、`2f0f833`），未合入。
2. `app/web/main.py` 空库初始化直接 `run_full_init()`，没有与 CLI 共用的 `exclusive_update`；a3a13ba 有锁修复
   （`32cf704`），未合入本分支。
3. `scripts/_clean_overrides.py` 仍在模块顶层构造正式 SQLite store 并执行 DELETE；a3a13ba 已有默认预览、双确认、
   锁/备份的版本（`424dae2` 等），未合入。**不要用 import 验证这一旧版本**。

**数据侧待办（归 audit-backtest 分支）**：C3 全表 `version_verified` 仍 HOLD；C4 仅有 scope-limited A 执行
（`capex_gross`，写 `backtest.official_financial`），**全表未签**；candidate/legacy 仍是 v5；2020 `000530 long_loan`
仍列潜在回归（截至并发 221 自述）。本报告不代其验收、不写库，但明确交给该分支的 owner 和下一次数据复核，
不让“过程根因”吃掉这些具体项。

**历史与技术债（P1/P2）**：`update.py`/`update_parts` 巨型委托、schema/质量域混排与双向 import、同名
`to_float/to_date`、`onboarding_metrics` 不量 scripts/tests/resources 的盲区、66 份 stale approved 文档。
审查工具自身还有 `session_preflight.check_foreign_pytest` 的 `own_pid` 死参数（旧基线 P2，本次未修，不扩 scope）。
这些不是本轮可一次做完的事；方案见 §3，不冒充闭环。

## 3. 接手认知成本与简化方案

| 指标 | 11-17 基线 | c3686b0 | f2a46b8（回测） | a3a13ba（修复） |
|---|---:|---:|---:|---:|
| app 文件 / LOC | 105 / 63,185 | 135 / 86,736 | 166 / 110,752 | 139 / 88,369 |
| 最大文件行数 / 最宽类方法 | 6,575 / 136 | 5,171 / 144 | 5,174 / 144 | 5,171 / 144 |
| >150 行函数 / >1000 行模块 | 35 / 17 | 49 / 23 | 73 / 30 | 50 / 23 |
| Day-1 必读文档字符 | 182,422 | 284,439 | 323,222 | 290,318 |
| superseded / 报告总数 | 59 / 132 | 61 / 210 | 63 / 218 | 62 / 211 |

> 三棵树的原始 `onboarding_metrics.py --json` 保存在 `docs/evidence/evidence-onboarding-2026-12-31.json`；
> 11-17 基线列未在本轮重跑。`stale_approved_docs=66`、`duplicate_helper_defs=41`（c3686b0 raw）；基线 JSON 没有同名字段，不能硬比。
> `onboarding_metrics` 不量 `scripts/`、tests LOC 与 `app/resources` 的文档/JSON，所以**行数下降不等于接手更简单**。

- **最大认知债**：`update.py` 以兼容委托壳存在，主流程在 `update_parts/flow.py` 等文件回叫 `owner: Any`（86 处，
  分布 `indicator_scope.py`42、`prices_step.py`29、`flow.py`9 等）；5,171 行、144 个方法，入口与实现分离。
  单文件行数棘轮奖励“搬到另一文件”，需要联合预算（步骤触碰的 owner 成员数/转发壳数）并迁移调用方后删壳。
- **最不成比例的抽象**：a3a13ba 的 6 个安全证明/守卫脚本（2 个≥万行，新增合计 55,352 行）+ 3 个巨型测试新增
  29,496 行，占该分支新增 128,274 行的 **66.1%**；它仍依赖被接受残余。对本地单用户工具，主防线应是运行时锁/
  备份/确认/事务/默认拒绝，有限 AST 只兜底，不再追“证明任意 Python 语义”。
- **入口失联（回测线）**：f2a46b8 新增 31 个 app `.py`、46 个测试文件、22 个脚本、39 份新增 docs 文件
  （其中 9 报告 + 30 evidence JSON）、+103,219 行，但 code map/AGENTS 对 backtest/行业研究/financial_versions 提及 0。
  不是删研究数据；是补短 ID 索引与 CODE_MAP 入口。
- **简化优先级**：先摘修 §2.3 的三个 P0（a3a13ba 已有实现，先按显式路径拿，不整分支合并）；其次冻结 SQL 证明器
  范围、拆 update/schema/质量域、把 onboarding 口径补上 scripts/tests/resources；最后才动同名日期/数字工具。
  保留 `path_policy`、写锁、ErrorKind、`merge_step_status`、阈值策略、单位双源、派生列守卫、冷库视图、
  plan→confirm、`dividend_yield` shim、`legacy_dangerous`、SPA 入口、打包配置——这些都有测试/fixture/runbook 消费者。

## 4. Git 历史、架构有意的与遗留

- 两个根：`f4517d2`（07-24 事故隔离基线，只被 `origin/fix/s1-path-isolation` 可达）与 `40ba9ff`（08-28 工作区
  快照）；`f3747f5`（08-31）并史。`--follow` 断代是历史结构，不是删除。
- 15 个 merge；本地主线 `9e79510`（远程默认 `5aaf0ba` 落后 2）；f2a46b8 与当前树互不包含，a3a13ba 是当前
  基线的后代；并发 audit-backtest 在审计期间继续推进（16:10=`a2fd6c3`，含 220–223），这些都是**不同 ref**，
  不构成一棵“最新可服务代码”。
- **有意保留**：路径隔离/S1、`update_lock`/`exclusive_update`、`ErrorKind` 分类、`merge_step_status`、发布阈值、
  单位双源、`DerivedSnapshotDomain` 守卫、冷库 Parquet 视图、CLI plan→confirm、`dividend_yield` shim、打包配置同步；
  README/211 已逐项列出事故来源，本轮未发现可基于当前消费者推翻的项。
- **为已消失问题而生/已删出**：`_domestic_direct`（直连开关从未生效）、除权日 PDF 解析链（与仍在用的公告 PDF
  归档是两回事）、`/design-preview`、运行时 CSMAR 裁定器（已迁测试）；`legacy_dangerous` 虽看起来像遗留，仍是
  两条门禁的固定 fixture，不能删。
- **新过度设计**：不是历史遗留，而是 12-13 的检查/审查循环把维护脚本安全性推到 2 个万行 AST 文件与 6 万行测试。
  它解决的不是当前用户的主要风险；应设置范围退出条件，保留有限扫描与真实事故负例。
- **可安全移除（本轮真正执行的减法）**：`scripts/fix_csv_stock_codes.py`（47 行）、`scripts/verify_deducted_profit.py`
  （33 行），共 80 行；W7 全仓零引用、无分支改动、spec 无引用。其余零消费者项（`full_audit.py` 等有活跃分支或运维
  语义）先确认再改引用，不盲删。**本轮无其他现行生产文件可安全删除。**

## 5. 本轮返工实际做了什么

| 动作 | 结果 | 理由 |
|---|---|---|
| 回退报告号 preflight（`aa2f35d`、`052e9d8` → `00833cb`） | **−129 行代码、−142 行测试** | 只 WARN，没阻止 221 撞号；与 RG6 形成第二套解析；每次启动永久噪声 |
| 修 porcelain 脏态（`23326a7`，`session_preflight.py`） | +1 测试 | `MM/AM/RM/AA/T/DD` 原先被判干净，W4 自检会漏别人的半成品 |
| 修 fail-open 审计日志路径（同上，`pre-commit`） | +1 linked-worktree 测试 | `--git-dir` 在 linked worktree 是 `.git/worktrees/<name>`，删树会丢日志；改公共 git dir |
| 修 sh 安装器早检（同上，`install-git-hooks.sh`） | +1 测试 | 旧流程先设 `hooksPath` 再查 pre-merge，缺钩子时“半安装”会让合并绕过 |
| 保留 | 10 行 `pre-merge-commit` 转发；fail-open 复用 `audit_log`；ps1 按脚本目录定位（+测试）；删 2 个零引用脚本；AGENTS 仅改写 W5/W8 仍 299 行 | 小而实的事故防线；不新增规则编号/大工具 |
| 不做 | 不改产品 P0、不下载/写正式库、不跑全量 S1、不新增同类 WARN 控制、不为 nit 再开审查循环 | 审计边界；P0/数据待办显式列在 §2.3 与报告 211/并发分支 |

- **证据/历史**：旧 raw/旧 verification 保留（`docs/evidence/` 证据只增不改）；旧 221 正文不改、只改 frontmatter
  （历史报告规则 + RG7 supersede 闭环）；新增本报告与一份返工后验证 JSON。没有为了漂亮的折旧数字删除历史材料。
- **总账**：只宣称代码/测试口径（`.githooks+scripts+tests`）净减 −221；整仓 tracked 净增没有等额下降——上一版
  `+4,712/−152`，本轮审计产物仍在，独立复核实测只少约 14 行，且新验证 JSON 还会增加。**不能把“代码 −221”读成“仓库变轻”。**
- **编号教训**：我方 221 于 14:18 入库，并发分支在 14:58 仍取了 221、15:18 取 222、16:10 取 223；本机未 fetch 的
  remote 和未合并的旧控制让“下一空闲号”无法跨 session 加锁。**后取号/合并前重编号；引用写全文件名；由
  `pre-merge-commit` + RG6 在合并点挡重号，而不是依赖 WARN。** 本报告取 224，并把旧 221 标 superseded；
  对方 221–223 在合并前也需重编号。

## 6. 独立审查与未验证边界

- 新派的三位 critic（minimalism / masking / fresh-regression）均为只读、未参与实现；原始评审记录留在本机会话区，
  不随仓库分发（本报告复述其可执行结论与处置）。它们分别指出：审计产物占新增 93%、报告号 WARN 没防住 221；
  根因 A 被反证污染、本分支 3 个 P0 被“合入时摘取”遮住、旧复核未覆盖最终版本；以及 MM 漏报、linked worktree
  日志丢、sh 半安装三个真实缺陷。以上已按 §5 处理并重跑；**本轮仍不宣称“所有问题修完”**。
- 上轮两位 verify-* 的“must-fix 清零”仅指对当时草稿的数字/实现复核，不等于根因/优先级/产品 P0 已验收；
  本报告把这一口径差明确写出。后续若需产品修复，先按 §2.3 的 P0 另开实施任务。
- 未做：全量 S1、正式库读写、Web/前端、真实新人计时、a3a13ba 的完整行为验收、PR 评审内容（无 PR）。
  `000530`/C3/C4 只复述并发分支的自述，未独立数据验收。

## 7. 来源与复算

- 历史报告：`reports/211_REWORK_COGNITIVE_AND_ARCHITECTURE_AUDIT_2026-12-13.md`、旧
  `reports/221_REWORK_ONBOARDING_ARCHITECTURE_ROUND2_2026-12-31.md`（现 superseded，保留正文）、
  `reports/224_REWORK_REVIEW_AND_MINIMAL_REPAIR_2026-12-31.md`（本报告）。
- 机器证据：`docs/evidence/evidence-architecture-rework-2026-12-31.json`（历史 raw）、
  `docs/evidence/evidence-onboarding-2026-12-31.json`、`docs/evidence/evidence-architecture-verification-rework-2026-12-31.json`（本轮）。
- 分支专属报告（未合入）：`reports/212_FIRST_PRINCIPLES_REMEDIATION_2026-12-13.md`（a3a13ba，supersedes 该分支的 211）、
  `reports/212_BACKTEST_IMPLEMENTATION_DEEP_DIVE_2026-12-16.md`、`reports/214_BACKTEST_DELIVERY_2026-12-18.md`、
  `reports/220_FULL_COMPLETION_PHASE3_2026-12-31.md`、
  `reports/221_THIRD_ROUND_FOLLOWUP_AND_C4_SCOPE_A_2026-12-31.md`、
  `reports/222_WEB_V2_TRACKED_AND_DATA_SOURCE_2026-12-31.md`、
  `reports/223_JOINT_V2_SOURCE_ALIGNED_2026-12-31.md`（audit-backtest；仅其自述状态，未在本报告独立验收）。
- 复算命令：
  - `git log --all --no-merges --since='2026-12-13T00:00:00+08:00' --until='2026-12-31T00:00:00+08:00' --pretty=format:'%H%x09%ad%x09%s'`（窗口）
  - `git rev-list --count --no-merges c3686b0..fix-first-principles-remediation`
  - `git diff --shortstat c3686b0..HEAD`；`git diff --numstat c3686b0..HEAD -- app frontend`
  - `python scripts/session_preflight.py --json`（核心自检，不含报告号检查）
  - `./.venv/Scripts/python.exe scripts/scoped_pytest.py tests/regression/test_session_preflight.py tests/regression/test_pre_commit_checks_staged_content.py tests/regression/test_rework_guards.py tests/regression/test_auto_update_due_gate.py tests/regression/test_install_git_hooks_cwd.py -q`
