---
title: 原始三问复核：返工根因、接手认知成本与 Git/架构历史（2027-01-01）
status: approved
category: reports
created: 2027-01-01
last-reviewed: 2027-01-01
related: reports/211_REWORK_COGNITIVE_AND_ARCHITECTURE_AUDIT_2026-12-13.md, reports/224_REWORK_REVIEW_AND_MINIMAL_REPAIR_2026-12-31.md, reports/225_P0_CLOSURE_MINIMAL_BACKUP_AND_DISK_GATE_2027-01-01.md
---

# 原始三问复核：返工根因、接手认知成本与 Git/架构历史（2027-01-01）

> 按用户 2027-01-01 重述的原始三问（近期 Bug/返工/回滚根因与防复发、强新工程师接手认知成本、
> Git/PR/架构历史与可安全移除项），在当前分支重新取证。审计基线为 `04db656`（工作树干净，
> 远程同 SHA）；本轮新增的代码/文档改动单独注明。三位独立只读调查员的原始记录留在本机会话目录
> `.planning/2027-01-01-three-questions/`（不随仓库分发）；本报告只复述可执行结论与证据。

## 0. 一页结论

1. **返工不是“Bug 数在涨”，而是四种已证实的生成机制**：同一事实多实现/多消费者未成契约；
   门禁量错对象/输入（绿灯≠完成）；控制只防旧症状且执行层会空转；并行多基线/租约/编号。
   另有一类范围有限的过程成本：审计/控制产物本身过重。`reports/224` 对“内部 PASS/认证冒充完成”、
   “审查无界是普适根因”“96h 同文件=Bug 数”的撤回仍然成立，本报告不复活它们。
2. **既有规则/自动化不是没有，但补了两处真实缺口**：`session_preflight` 现在会核对 Git hooks 是否
   真正武装（未配置/半装 WARN，不再静默通过）；`s1-pytest` 清扫失败分支有了反向测试断言。
   `onboarding_metrics` 现在量真实代码面（app + scripts + tests/regression + frontend/src），不再只看 app。
   没有新增规则编号、没有新建 Skill 家族；AGENTS 仍为 300 行，W4 折入 hooks 检查。
3. **接手认知成本没有因三 P0 修复而变轻**：app 86,899 LOC 只是真实代码面 548 文件 / 218,770 LOC 的
   **约 40%**；Day-1 必读入口合计 294,594 字符（约 9.8 小时，按 500 字/分粗估；即使只读最小入口也约
   2.1 小时）；报告 62/214 superseded、64 份 stale approved；最大单项仍是 `update.py` 5,171 行入口 +
   `update_parts` 730 行流程回叫 73 个 owner 方法，闭包 51,064 LOC。**本轮没有大拆**；只修了入口文档
   的自相矛盾并补了度量盲区（详见 §2、§4）。
4. **Git 事实**：两个根、并史于 2026-08-31；审计开始时全史 1,021 个提交 / 15 个 merge，HEAD 652，
   主线 630；GitHub API 实测 **0 PR、0 issue，仓库无 `.github` CI**；本地 15 个 merge 全是分支合并，
   **没有 PR 评审/审批可审**。有意设计（S1/锁/错误分类/派生列/单位双源/冷库等）仍有消费者，
   历史遗留（update 入口、18 个零消费者旧脚本等）不能盲删；本轮**没有高置信“今天立即安全删”**项，
   只有登记/迁移后删队列与 top3 候选（未执行）。
5. **边界**：未跑全量 S1、未写正式库/整库重建、未启 Web、未做真实新人计时；没有把审计建议变成
   update.py/schema 等大重构；候选脚本没有删除；`a3a13ba` 整条仍未合入，其 12-16 临时目录硬化也不在
   HEAD。数据侧 C3 HOLD/全表 C4 未签/`000530` 未解决，仍归 `audit-backtest`。

## 1. 近期 Bug、返工、回滚与共同根因

### 1.1 时间窗与可复核数字

- 审计基线 `04db656`（2027-01-01 18:18）前，窗口 2026-11-15T00:00+08 → `04db656`：HEAD 可达
  **328 个非 merge 提交**（fix 103、docs 122、feat 46、perf 14、test 15、refactor 13、chore 6、
  build 4、revert/Revert 4、audit 1）；其中 103 个 `fix` 中 80 个触及 app/frontend、20 个只触及
  scripts/`.githooks`/tests、3 个是文档/证据纠错（不计为代码 Bug）；`fix` 单提交可能含多 Bug
  （如 `7f3be94`、`e06e859`、`15a31e7` 各 8 个，`bbf95e8` 2 个）。**这些数字不能换算成“Bug 总数”或
  “规则让返工下降”。** 原始统计口径见 bug-retro.md（本机）与证据。
- 严格回退 4：`d320ab4`（未裁定 ROCE 实现）、`b7e888a`（Revert 重抓优化）、`d517d16`（撤操作记录
  入口）、`00833cb`（回退报告号 preflight）。丢后重做 3：`3726e5f`（租约重叠丢 docstring）、
  `0b9a1d7`（被误 reset 冲掉后重做）、`15886af`（补回 screening run 只读回退）。同一轮新增控制后
  整体回退 1 组：`aa2f35d`+`052e9d8` → `00833cb`（−271 行代码/测试）。本轮摘取存量 P0 3 个
  （`3c89a8a`/`541a876`/`690b7a2`），不是新回归。
- 此前 `reports/224` 的窗口数字（360 fix 184 等）是 12-31 时点；本报告换成本次窗口，不能相互比较或
  推出趋势。原生 `revert` 少不等于没有回滚（见上面 4 次 strict + 3 次重做）。

### 1.2 共同根因（证据强弱分层）

| 根因 | 已证实证据 | 约束/防线 |
|---|---|---|
| RC1 同一事实多实现/多裁决者，消费者没成契约 | 211 §2.3：交易日水位/终态码多消费者；单位 RG3 曾漂移（`9161f00` 13 指标 unit 误标）；旧 3 套备份要求在 PRD/技术文档/config 散落；报告号 preflight 与 RG6 第二套解析（`00833cb` 回退） | R1/R3/R5/R6/R7、RG1–RG4、W8；**先问单源与消费者全链再改** |
| RC2 门禁量错对象/输入，绿灯不等于完成 | `db0ba9e` RG1 正则→AST 才清 53 条违规；多处指纹假绿链（`088356a`/`a5c4390`/`6fe7ed3`/`03944ee`/`68f3434`）；`f6262db` 钩子改索引快照+未知异常阻断；`23326a7` MM/AM porcelain 漏判 | R2 证据真实读数、W1 精确编辑、W5 时间盒/停止、RG/M 钩子；**必须让认证在旧版会失败** |
| RC3 控制只防旧症状、执行层还会空转 | `reports/149` 的 W6 只量自有 `%TEMP%` 根；`reports/225` 中 D 只剩 3 GB 时旧 preflight 仍 PASS；s1 自动清扫路径源码为 `scripts<TAB>emp_hygiene.py`（no-op）、`catch{}` 吞失败；scoped `rmtree(ignore_errors=True)` 假报已删 + `--include-legacy` 死选项；维护 3 套要求未评估 | W6 扩为卷余量+总 TEMP+最小备份 1 套；`2a7f779`/`7424596`；G1/G2 新断言；**不能靠记性/单点WARN** |
| RC4 并行多基线、租约、编号 | `reports/140` W8 写下后仍复发（`3726e5f` 丢改动、`0b9a1d7` 重做）；`reports/144` 同工作树两写者；211/212、221→221 再撞号；`c3686b0`→`a3a13ba` 的三 P0 12-13 拖延到 2027-01-01 才摘取 | W4/W8、私有 worktree、pre-merge+RG6、报告号分支私有；**W8 仍是约定不是锁** |
| RC5（范围有限，过程成本） | 221 7 提交 +4,712/−152 中约 93% 为审计产物、app/frontend 0；a3a13ba 两万行 AST 守卫 + 六万行测试占新增 66.1%；s1 源路径 TAB、hook 八进制陷阱是机械编辑同型；2 个万行 AST 文件只在未合入分支 | W5 停止规则、W1；**不把审计产物膨胀升格为普适 Bug 根因**，但审计交付默认 1 结论 1 证据即可 |

**明确撤回/不成立**：旧“内部 PASS/认证冒充完成”的根因说法（212 REJECT→修复→ACCEPT、214 撤回、220 自述是反证）；
“审查无界”是普适根因（只保留 214 §1 一次具体边界越界）；“96 小时同文件重合=Bug 数/治理改善”；
“至少 3 套全量备份”可行性（2027-01-01 已按最小可行改为 1 套）。报告 224 的撤回仍有效。

### 1.3 现有防护覆盖与剩余缺口

- **已覆盖**：R1–R7、W1–W8、RG1–RG10；pre-commit（索引快照+暂存 ruff+未知异常阻断+SKIP 留痕）；
  pre-merge 转发同一门禁；`session_preflight` 的工作区/worktree/端口/pytest/租约/C-D 卷余量/临时预算；
  `scoped_pytest`/`s1-pytest` 磁盘与清理；`BackupManager` 1 套+峰值余量；P0/清洗/磁盘都有真实路径反向测试。
- **本轮补的最小缺口**：
  - `session_preflight` `collect_git_hooks`/`check_git_hooks`：核心 `core.hooksPath=.githooks` 且
    `pre-commit`/`pre-merge-commit` 都存在才 PASS；未配置/指错/半装/探测失败→WARN 并提示安装
    （不静默通过、不阻断开工）。反例覆盖 4 类（`tests/regression/test_session_preflight.py`）。
  - `s1-pytest.ps1` 的清扫失败分支补静态反向断言（`$hygieneExit -ne 0`、`temp_hygiene 退出码`、
    `自动清扫未确认成功`、`[WARN] temp_hygiene 调用失败`），删掉会被 `test_disk_headroom` 抓红。
- **仍靠人工/未设通用执行器（不新编号、不造系统）**：pre-commit 不跑 pytest；W5 停止规则靠主控执行；
  硬数字不得手抄但有制度无通用执行器；报告号仅在合并点硬拦；旧 `.planning`/开发副本清理需用户授权；
  无 CI、`--no-verify`/`SKIP_GATES=1` 可绕过；**`a3a13ba` 12-16 的临时目录原子删除 hardening 未合入 HEAD**。
  本轮没有新增规则编号/新 Skill，G3（审计最小规则）仅作为建议，不堆文案。

## 2. 强新工程师接手的认知成本与简化方案

### 2.1 当前实测（2027-01-01，含本报告）

| 指标 | 11-17 基线 | c3686b0 | 本次收口 |
|---|---:|---:|---:|
| app 文件 / LOC | 105 / 63,185 | 135 / 86,736 | 135 / 86,899 |
| scripts `.py` 文件 / LOC | 76 / 20,942 | — | 96 / 33,249 |
| tests/regression 文件 / LOC | 156 / 43,408 | — | 260 / 81,031 |
| frontend/src 文件 / LOC | — | — | 57 / 17,591 |
| **真实代码面（四者合计）** | — | — | **548 / 218,770** |
| 最大文件 / 最宽类方法 | 6,575 / 136 | 5,171 / 144 | 5,171 / 144（update.py） |
| >150 行函数 / >1000 行模块 | 35 / 17 | 49 / 23 | 49 / 23 |
| 同名 helper 组 / 冗余 def | — | — | 29 / 41 |
| Day-1 必读入口字符 | 182,422 | 284,439 | **294,594** |
| 报告（superseded / total） | 59 / 132 | 61 / 210 | **62 / 214（含本报告）** |
| stale approved 文档 | — | 66 | **64** |

`scripts`、`tests`、frontend 是**真实代码面**，旧 metrics 只量 app 会漏掉约 60%；app 86,899 只是整体
218,770 的约 40%。“单文件从 6,575 降到 5,171”没有改变闭包：update 入口仍覆盖 72 模块 / 51,064 LOC
（占 app 58.8%）。Day-1 全读约 9.8 小时、最小强制入口约 2.1 小时（500 字/分粗估，**不是新人实测**）。

### 2.2 最大认知税（5 类，按读多久×谁碰×churn）

1. **日常更新主线**：`update.py` 5,171 行入口壳 + `IncrementalUpdater` 5,012 行/144 方法；
   `update_parts/flow.py::run_incremental_update_flow` 730 行/11 参数，`owner: Any` 回叫 73 个 owner 方法；
   改一个步骤要同时读入口、flow、8 个步骤模块与 8 个测试文件；90 天 churn 顶部代码文件仍是 update.py。
2. **交接文档与旧裁决**：`ops-knowledge-base.md` 171,144 字符/989 行、STATUS 33,360 字符、报告 214 份
   其中 62 superseded、64 stale approved（含 Day-1 合同 35,460 字符和 5 份旧 runbook）；KB 重号
   §22/§23/54-b/55-b 与 STATUS/CODE_MAP 的引用歧义（U8/U16 实际落在哪节）**未修**；读错旧裁决的成本高于读代码。
3. **数据/Schema/指标三座大山**：`schema.py` 3,351 行、`calculator.py` 3,599 行/81 方法、
   `data_quality.py` 3,186 行（比 11-17 +58%）；app 内 4 个 import cycle 中 3 个在质量域。
4. **scripts 第二代码库**：96 个 `.py`/33,249 行，旧 metrics 不计；`scripts` + regression tests 合计约
   114k LOC，新手会把“运行时 87k 行”误当全部；`full_audit.py`、临时清理器等多份入口的归属不清。
5. **跨层双形状/同名**：筛选 `web/api/screening.py` 2,294 行、`ScreeningEngine` 1,755 行；
   `_to_date ×6` 有两种返回契约、`_now_iso ×4` 有两种精度、`list_rules/update_rule/delete_rule×3`。
   ResultColumn 双形状的**基础**已在 225 闭环，但这仍是新人必须带着上下文理解的一轴。

### 2.3 简化方案（本轮执行/建议）

- **已执行的小切片**：
  - S1 文档勘误：CODE_MAP 的基线提醒（P0 后 app 文件已变）、L67 “内容全在 update.py”与主流程在 flow 冲突、
    AGENTS “6 千字”改为约 300 行、Day-1 全量 S1 改成先靶向测试；AGENTS §1 编号 1,2,4,5→1–4；
    `onboarding_metrics` 范围说明与新字段同步；`docs/STATUS`/README 指向 report 226/225。
  - S2 度量补盲区：`onboarding_metrics` 增 scripts/tests/regression/frontend/src + `code_face_*` + `day1_docs`
    逐份拆分；`test_onboarding_metrics_scope` 断言这些字段，防止再用 app 数冒充全项目。
- **下一步建议（未做，不一刀大爆改）**：
  - S3 统一旧文档状态：逐份核实 5 份 stale approved runbook + 合同 → 补复核或标 superseded；修 KB §22/§23
    重号与 STATUS/CODE_MAP 引用；不要把历史报告正文当活文档改。
  - S4 代码小切片（收益小、排最后）：只合并已证同语义的 `_to_date`（date|None）两处，不按名字合并
    6 份；不合并精度不同的 `_now_iso`。
  - **不在本轮启动**：update 主流程拆 STEP_PLAN/UpdateContext/收敛 owner: Any、schema 迁移/DDL 拆、
    calculator 拆、data_quality→quality 断环、scripts 仓储化、批量重命名 CLI。原因：测试钉住现有壳、
    风险/工期不成比例；用户明确反对越搞越复杂。验收未来改为真实小任务试跑（入口跳数/误读旧文档/验证耗时），
    不以 LOC 下降宣称“变简单”。

## 3. Git 历史、PR 与架构演变

### 3.1 事实骨架

- **两个根 + 并史**：`f4517d2`（2026-07-24 事故基线，tag `incident-2026-07-22`）和 `40ba9ff`
  （2026-08-28 基线快照），`f3747f5`（2026-08-31）合并。审计开始时 `git rev-list --all --count` =
  **1,021**、`--all --merges`=**15**；HEAD `04db656` 可达 **652**；默认主线本地 `9e79510` 630，
  远程默认 `5aaf0ba` 落后本地 2。HEAD 相对主线 **+22**（交付分支内容），审计后又加本次小切片提交。
- **PR/CI 事实**：`gh api` 实测仓库 public、默认分支 `fix/audit-remediation`、`pulls?state=all`=
  **0**、`issues`=**0**；`git ls-remote` 正常（不是网络不可用）。本地 15 个 merge 全是分支合并，
  没有 `Merge pull request`，仓库无 `.github`。**PR 正文/评论/审批不可得，不能编造 PR 评审。**
- 未合入分支不能算当前能力：`a3a13ba`（+184，SQL guard/一性原理/12-16 临时硬化）、`a2fd6c3`（+174）、
  `cb6a9aa`（+24）、`387dcb8`（+31）均不在 HEAD；`c3686b0` 已在 HEAD 祖先链。
- **“机器人/审计”**：没有 GitHub bot；Windows 计划任务 `ValueDashboard-Watchdog`（`7ecb0a3`，2026-12-02，
  reports/201）是外部服务守护；其他是本地 RG/审计脚本与 red-team 报告。`61bf850` 持久化健康报告只在
  未合入 `a3a13ba`。

### 3.2 三种性质

- **有意的设计（当前有真实消费者/事故防线，不能当“旧”删）**：
  S1 路径隔离+包装器（2026-07-22 事故，`bbab83d`/`156dded`）；`update_lock`/`exclusive_update`；
  `ErrorKind`+熔断桶+`merge_step_status`（reports/117）；`DerivedSnapshotDomain`+派生列守卫
  （reports/133 R3）；`field_units.py`+前端 `screening-format.ts` 双源（reports/80）；以及 17 表冷库、
  `legacy_dangerous` 固定 fixture、两份 `default.yaml` 同步、跟踪的 SPA index、CLI plan→confirm。
- **历史遗留（含仍在用入口、旧脚本与历史材料，不等于可删）**：`update.py` 巨型入口（11-19 拆分到 update_parts，但入口仍被
  CLI/auto_update import，prices/retry 只搬走一部分）；`schema.py` 迁移+DDL 混排；
  18 个零消费者旧脚本；旧“3 套备份”只在 historical 文档（PRD 已改 1 套）；S0 runbook 已 historical；
  `legacy_dangerous` 是 fixture 不能删。
- **为已不存在问题而引入/仍留的**：`business.py::_ensure_index_fresh`/`reindex_table` 是 v50
  （`8faa4d6`，11-21 删 30 个二级索引）后的安全 no-op，但仍被 business 与两个测试调用，保留为兜底；
  报告号 preflight 检查已在 `00833cb` 回退（不是当前死代码）；`_domestic_direct`/`_net.py`、
  PDF 除权解析、`csmar_formulas` 运行时早已删/已迁测试；这些不要重复施工。

### 3.3 可安全移除：本轮没有“立即删”项

W7 扫描 96 个 `scripts/*.py` + 8 个 `.ps1/.sh`，零消费者（代码/测试/现行 docs/runbook/hook/config/spec）
共 **18 个**（16 py + 2 ps1）：

- **不可删（现在）6 个**：`clean-formal-test-residue.py`、`full_audit.py`、
  `repair_dividend_announcement_dates.py`、`repair_share_capital.py`（HEAD 零文本命中但 `a3a13ba`
  有 4 处引用/12-15 改动，删会造成合并冲突/测试红）、`repair_sse_circ_from_tencent.py`、
  `repair_star_volume_rows.py`（活跃分支 `a3a13ba` 改了并有测试/契约）。
- **需确认运营/证据价值 4 个**：`capture_formal_evidence.py`、`import_financial_sector_items.py`、
  `repair_bse_qfq.py`、`verify_data_completeness.py`（221 §4.3 原结论，本次不推翻）。
- **登记/迁移后删队列 8 个**：`backfill_indicator_ext.py`、`calibrate_source_rates.py`、
  `compare_shares_asof_before_after.py`、`fetch_hk_quote.py`、`profile_price_domain.py`、
  `repair_supplement_lineage.py`、`chain-finalize.ps1`、`cleanup_leaked_temp.ps1`。
- top3 低风险建议（**未执行**，需先登记）：`scripts/chain-finalize.ps1`（2026-08-04 CSRC 旧收尾）、
  `scripts/cleanup_leaked_temp.ps1`（旧手动清理入口，已被 temp_hygiene/scoped/s1 取代）、
  `scripts/calibrate_source_rates.py`（一次性研究工具）。历史报告/证据提及不算活跃消费者；但删除前要登记
  保留依据并做 W7 复核，本轮不替用户删。此前 224 已删 `fix_csv_stock_codes.py`+`verify_deducted_profit.py`
  （80 行）；其余 136 旧候选已过时/已删/已迁/是 fixture/历史 runbook。

### 3.4 对 HEAD 近期修改的 eval

三项 P0 是 `a3a13ba` 三个源提交的安全摘取，带新测试、不冲突既有设计；最小备份 1 套与 updated PRD §18.3/
runbook/KB 一致；磁盘门禁是 W6/225 的延伸，只让旧手动清理入口变候选。`a3a13ba` 仍有被摘取文件的
平行版本，未来整条合入有冲突/重复风险。**边界**：HEAD 不含 `a3a13ba` 的
12-16 临时目录原子删除 hardening（`9ef6f61`/`dd52bc3`/`55e987e`/`268787d`），不能把未合入分支的这层能力
当作 HEAD 已有；无 PR 可审、无 CI。上述是未验收风险边界，不是本轮 P0。

## 4. 本轮实际动作与验证

- **代码提交 `d03273d`**（P0/磁盘修复 `3c89a8a`/`541a876`/`690b7a2`/`2a7f779`/`a26fe9f` 已在 225，不重复计）：
  `session_preflight` 增加 Git hooks 武装检查与 `test_session_preflight` 的 3 条新测试（覆盖 4 类状态）；`s1-pytest.ps1`
  清扫失败分支加静态反向断言（`test_disk_headroom`）；`onboarding_metrics` 扩真实代码面与 Day-1
  逐份字符，新增 `test_onboarding_metrics_scope`；AGENTS W4/编号与 CODE_MAP 事实勘误随文档提交。
- **验证（本轮）**：定向 22 文件 **216 passed**，71.20s（含新 hooks/指标测试）；`onboarding_metrics --json`
  重新生成真实代码面；ruff 通过、RG1–RG10 通过、最终干净树 `session_preflight` PASS、
  护栏测试 42 passed、PS 解析 0 错误（完整值见 evidence）。
- **不做**：全量 S1、正式库读写/重建、Web、PR 评审（不存在）、真实新人接手计时、update/schema 大拆分、
  top3 脚本删除、修改历史报告正文。数据 C3 HOLD/C4 全表未签/000530 仍开放交 `audit-backtest`。

## 5. 独立审查与不确定性

- 三份调查（`bug-retro.md`、`cognition-cost.md`、`git-architecture.md`）分别由未参与实现的 agent 完成；
  独立复核员 `three-question-reviewer` 已完成复核（本机 `independent-review.md`）：**P0 无、P1 无**；
  三问回答齐、关键数字/Git/PR/零消费者/metrics 复算一致；重跑 4 文件 **80 passed**（含护栏 42）、
  PS 解析 0 错误。未阻塞 P2 保留：hooks 检查仅 `is_file`（POSIX 新 clone 可能无执行位）、G3 审计最小规则
  未折进 W5、KB 重号/64 stale approved 等待办；按停止规则不阻断。
- 未验证/不能推断：PR 内容与审批不可得；未跑全量 S1 与真实新人计时；GitHub API 只证 PR/issue=0，
  不证未来；W7 是文本消费者扫描，不是 import/AST/运行证明；LOC/天数只是估算；`a3a13ba` 未合入线
  的 schema v52–v55、12-16 临时硬化不在 HEAD；数据正确性交 `audit-backtest`。

## 6. 来源与复算

- 既有审计：`reports/211`、`reports/224`、`reports/225`；旧 221 已被 224 取代；旧 136 只作历史。
- 本轮只读调查（本机、不随仓库分发）：`.planning/2027-01-01-three-questions/{bug-retro.md,cognition-cost.md,git-architecture.md}`；
  复核记录 `independent-review.md`（已完成，本机）。
- 机器证据：`docs/evidence/evidence-original-three-questions-2027-01-01.json`（metrics、git 计数、测试/护栏、
  独立复核结果）；代码提交 `d03273d`；本轮 docs/report 提交见分支历史。
