---
title: 返工、接手与架构历史第二轮审计：审查边界与分支真相
status: superseded
superseded-by: reports/224_REWORK_REVIEW_AND_MINIMAL_REPAIR_2026-12-31.md
category: reports
created: 2026-12-31
last-reviewed: 2026-12-31
audit-baseline: c3686b05e508b306e5c40e551d9d4f9937460489
observed-branches: f2a46b8adb8e9b406273e7071784ea8e31583735、a3a13ba77000b25c7216770411bcc9cff092920c
related: reports/211_REWORK_COGNITIVE_AND_ARCHITECTURE_AUDIT_2026-12-13.md
---

# 返工、接手与架构历史第二轮审计：审查边界与分支真相（2026-12-31）

> 本报告补报 `reports/211`，重点覆盖它之后的 2026-12-13~12-30 返工链、两条未合入分支带来的接手成本，以及
> 控制缺口。它不声称所有缺陷已消灭，也不把最新分支当当前主线。量化与复算见
> `docs/evidence/evidence-architecture-rework-2026-12-31.json`、`docs/evidence/evidence-onboarding-2026-12-31.json`；
> 本次新增控制与验证见 §5、`docs/evidence/evidence-architecture-verification-2026-12-31.json`；提交后最终复验见
> `docs/evidence/evidence-architecture-verification-final-2026-12-31.json`。

> **编号消歧（本报告）**：`reports/211` 指当前分支的 `211_REWORK_COGNITIVE_AND_ARCHITECTURE_AUDIT_2026-12-13.md`；
> `reports/212` 在 `a3a13ba` 语境指 `212_FIRST_PRINCIPLES_REMEDIATION_2026-12-13.md`、在 `f2a46b8` 语境指
> `212_BACKTEST_IMPLEMENTATION_DEEP_DIVE_2026-12-16.md`；`reports/214`=`214_BACKTEST_DELIVERY_2026-12-18.md`；
> `reports/217`=`217_FULL_COMPLETION_2026-12-29.md`；`reports/218`=`218_FULL_COMPLETION_PHASE2_2026-12-29.md`；
> `reports/220`=`220_FULL_COMPLETION_PHASE3_2026-12-31.md`。其余全名与归属见 §7。

## 0. 一页结论

1. **12 月的最大成本已经不是零散 Bug，而是三条生成机制。** 2026-12-13~12-30 的所有 refs 去重后共
   360 个非 merge 提交，其中 `fix` 184；`fix-first-principles-remediation` 一条线占 181 个提交（144 个 `fix`，
   含 90 个 `fix(sql)`），12-18 单日 152 个提交。前缀统计不是 Bug 数，但“同一文件被反复改”的集中度足以定位系统性问题。
2. **根因 A：内部 PASS/认证/穷尽被当作“完成”，审查没有预先写死的停止条件。** 报告 214 明载上一轮把行业筛选
   扩成 CAPCO/P 面板/PIT 认证，在 review35–41 “无限深挖”被用户叫停；217 的“未做项收口”与 218 的
   “第二轮穷尽收口”仍留 C1–C4 未做。到 12-31 并发新增的 220（初版 `665a0b4`，14:08 修订）自述 C1/C2 已签、
   C3 全表仍 HOLD、C4 未执行、正式库仍是 v5 候选；它公开承认未完成，只证明内部收口链尚未结束，不加强
   “冒充完成”的指控。根因 A 由 214/217/218/212 的验收边界与 `9ea1a21`/`61ae4f3` 的撤回认证支撑。
   内部复核变多不是错（它两次抓出真实 fail-open），错在没有先定义“为谁交付、何时停”。
3. **根因 B：威胁模型、范围与停止条件后置，且按“报告示例”而不是按“一整族”修补。** 安全证明器从 211 §6 的
   几个责任域扩张到 6 个大型 AST/守卫脚本（2 个≥1万行、新增合计约 5.5 万行）：`_sql_readonly_ast.py` 终态
   22,097 行、`verify_no_dangerous_maintenance.py` 新增 17,200 行（终态 17,285 行），前者被改 48 次；报告 212 自述威胁模型是在“数十个自然函数全判红”后才明确，且 V4.1 两次拒收
   暴露的 D4 与容器别名族缺口说明补丁按例追、非按族收。**方向有意，过度扩张也是真的。**
4. **根因 C：报告编号与基线的真相是分支私有的，而规则假定它是仓库级的。** 211 与 212 在两个分支上各对应
   不同报告；`f2a46b8` 与当前分支互不包含（`a3a13ba` 是当前分支后代 +181），各分支仍各自演化 STATUS、追加报告。
   审计期间另一会话新增 `reports/220`（第三轮收口），本轮自检实时看到后改取 221——这既证明冲突真实，
   也说明“只看当前树 max+1”已经失效。
5. **接手成本没有因“行数下降”变低，且新增分支有一个反例。** `update.py` 比 11-17 少约 1,400 行，但最宽类方法
   136→144、`update_parts` 有 86 处 `owner: Any`，Day-1 必读文档从 18.2 万字符涨到 28.4 万字符；fix-first 分支
   12-13~18 六天累计新增 128,274 行（净增 126,464；单日最大插入 39,191 是逐提交 numstat 插入合计，非单日净 diff），
   其中约 96% 落在 scripts/tests。
   `onboarding_metrics.py` 只看 `app/`，对这种膨胀几乎失明。
6. **历史包袱的结论：** 没找到新的“事故防线”可删；但按纯消费者口径找到并删除了两个零引用一次性脚本
   （`fix_csv_stock_codes.py`、`verify_deducted_profit.py`，共 80 行）。同时确认新引入的 6 个安全证明/守卫模块
   与 3 个巨型测试是不成比例的抽象，**不能现在直接删**，应先改为“未登记默认拒绝写正式库 + 有限 AST 扫描”的收缩策略。
7. **GitHub 上没有 PR 可审。** 公开 API 实测 `pull requests=[]`，仓库只有 15 个 merge 提交与多条本地/远程分支 ref；本报告只分析
   Git 节点、报告与私有 review 痕迹，不冒充 GitHub 评审讨论。

## 1. 范围、基线与证据规则

- 当前审计分支以 `c3686b0` 为基线（含 12-13 的 preflight/pre-commit 修正与报告 211）；本地主线
  `fix/audit-remediation`=`9e79510`（630 提交），远程默认 `origin/fix/audit-remediation`=`5aaf0ba`（落后本地 2 个提交）。
  两条未合入线：`audit-backtest-data-readiness`（12-30 冻结快照 `f2a46b8`，+165 提交）与
  `fix-first-principles-remediation`（`c3686b0` 之后 +181 提交，至 `a3a13ba`）。**三者不能互相替代。**
- 返工窗口为 committer-time `2026-12-13~2026-12-30`，排除 merge；`--all` 统计去重。上面的 3/165/181 都是
  相对本地主线 `9e79510`；相对远程默认 `5aaf0ba` 则是当前树差 5、f2a 差 167。并发 `audit-backtest` 在审计期间
  持续前进：13:47 `665a0b4`（220 初版）→14:06 `7cc9924`（交易成本代码）→14:08 `1c7ce03`（220 修订）→
  14:20 `25a9b86`（C4 scope-limited importer/loader 代码）；这些只在本分支本地，`origin/audit-backtest-data-readiness`
  仍是 `f2a46b8`。滚动统计：审计开始 `--all`=993，取号时=994，14:22 复核=1001，最终复验（HEAD=`3a3d34b`，含本轮
  两个后续审计提交）=1003；这些是带时点快照，不复述后续实时 tip（evidence 的 live obs 记录 14:15 的
  active=`1c7ce03`/next=222；25a9b86 与 1001/1003 为复核时 git 现测）。本报告窗口统计冻结 12-30。
- **并发 220 的快照（另一分支自述，非本审计独立验收）**：220 初版 `665a0b4`（13:47）、14:08 的 `1c7ce03` 修订称
  C1（v7）与 C2 均已签，C3 2025 年报比较列全量完成但全表 `version_verified` HOLD，C4 未执行，正式库仍是 v5 candidate；
  该报告自述 tracked code 无改动（指 220 提交本身；其后 `7cc9924`/`25a9b86` 另有代码）。历史 FY2015–FY2023 中
  6 个早期 fork 年份重跑 6/6，但留 `000530 long_loan` 的潜在回归。220 公开承认未完成：它只证明内部收口链到
  12-31 尚未结束，不是“冒充完成”的证据；本报告不独立验收其数据。218 的 C1/C2/C3 未签不是 12-31 最新状态。
- 证据优先级：当前源码与可执行反例 → Git 原始提交/文件 → 已提交到分支的报告（注明分支与快照）→ 旧报告。
  精确数字只引用本轮证据 JSON，不复制旧报告；`fix`、关键词、同文件重合是风险入口，不是 Bug 因果证明。
- 四路只读调查（返工、接手、Git 考古、控制）加主控独立复算；随后另派独立审查 agent 复核事实与实现。
  没有读取正式数据库、写库、启动 Web 或跑全量 S1。

## 2. 最近的 Bug、返工、回滚与重复修改

### 2.1 量化总览

| 指标（窗口 2026-12-13~12-30，全部 refs，非 merge 去重） | 值 |
|---|---:|
| 提交总数 | 360 |
| `fix` / `docs` / `feat` | 184 / 87 / 57 |
| 12-18 单日提交 | 152 |
| `fix-first` 提交数 / `fix` / `fix(sql)` | 181 / 144 / 90 |
| 运行时文件 96h 相邻同文件对 / 后一个为 `fix` | 227 / 179 |
| `fix-first` 96h 同文件对（后一个均为 `fix`） | 139 |
| `_sql_readonly_ast.py` 被提交次数 | 48 |

> 96h 行为 `(first, second)` commit 对去重（file 级相邻命中 276）；fix-first runtime commits 153，139 对全部后一个是 `fix`。

这些数字说明**同一批文件的压力**，不能写成“184 个 Bug”。详见 `evidence-architecture-rework-2026-12-31.json`。
样本取自 360 个提交的完整哈希、日期、前缀、文件对与行变动；真实缺陷判定仍要逐条看 diff 与行为测试。

### 2.2 四条可核验的链条

1. **SQL 静态证明器（`fix-first`，12-13~18）**：181 个提交、144 个 `fix`，其中 90 个 `fix(sql)`；`_sql_readonly_ast.py`
   48 次、约 +23,900/−1,803 行，`verify_no_dangerous_maintenance.py` 22 次；`reports/212 §3.1` 记录 task-261
   12 轮复审、task-78 两轮 V4.1 `REJECT→回修→ACCEPT`。第二次拒收是真实 fail-open（容器/解包/for/with 别名，
   隔离运行仍执行 DELETE），所以审查有实际产出；但威胁模型在“自然函数全判红”后才定，且首轮只闭 50 例、复检
   才发现同族 7 例，说明 **范围未前置、修补不按族** 使成本失控。212 的 AST 只证明有限形态，212 自身列了
   accepted residual，不能当“任意脚本安全”。
2. **回测/行业审查潮（`audit-backtest`，12-16~18）**：12-18 单日 129 个提交，提交标题出现 23 个不同 review 编号
   （11、16–35、39、40）。`reports/214 §1` 直接写明上一轮把行业筛选扩成“行业历史面板/P面板/L面板/CAPCO 认证/
   PIT 标签认证/PDF 认证”，在 review35–41 无限深挖后被用户叫停；用户对 CAPCO 等内部词完全陌生。代码侧还有
   两次撤回先前认证：`9ea1a21`（AlphaPilot 观测：撤回认证、隔离异常、修时点/权益口径）与 `61ae4f3`（行业证据
   全行 certified=False）。这不是说审查无用——`reports/214 §4.4` 主动撤回了 guard 前的旧 CERTIFIED，是诚实纠偏；
   问题是**把内部认证词当交付目标，且不设退出条件**。
3. **12-29/30“收口”再扩张，12-31 另一分支仍在收口**：13 个提交、56 个文件、+35,186/−334 行；从 214 的
   “差不多能用、不追认证完美”回到 25 指标、官方年报候选账本、Web 接库、10 年早期 cohort、51 个社区份额来源
   与多轮 review。用户 12-29 指令确实要求“没做完不要停、彻底找免费源、截止前独立审计”，所以扩张有用户要求；
   但 217 标题是“未做项收口”、218 是“第二轮穷尽收口”，218 §0 自认 C1/C2/C3 未签、§11 写 C4 未执行/官方
   年报未入 DB；到 12-31 并发 220 才把 C1/C2 推进到已签，却仍留 C3 全表 HOLD/C4 未执行/DB v5 候选。220 公开写明
   这些未完成项，所以它只证明**内部收口链到 12-31 仍未结束**，不是“把未完成说成完成”的例子；根因 A 由
   214/217/218/212 支撑。反例是 218 对匿名免费范围的限定/不插值，这是诚实边界。
4. **之前 211 引用的旧链已复验**：`035b3fa`（增量检查误判 `needs_update=False`、另一侧目标日口径打架）、
   `867ac20`（`up_to_date` 被算 executed 使整轮永远 partial）仍在；`dc3c923→b7e888a` 是 12 分钟内完成的原生
   Revert；`d320ab4` 是用户只要求评审、却越界实现 ROCE 逐年序列后的撤回；`d517d16` 撤的是自选页排查入口与
   前端契约，保留了后端 `watchlist_ops`，不能概括为“功能全回滚”。窗口内原生 `Revert` 为 0，不等于没有回滚。

### 2.3 共同根因：为什么反复支付同一笔钱

这轮能把 12 月的问题串起来的是三个过程级根因，它们把 211 已识别的技术根因放大成指数级返工：

- **A. 验收/停止条件缺位——把“内部流程通过”当“用户完成”。** 一个“收口/穷尽/全认证/完成”报告若没有预先写死
  用户要的结果、可观察交付物、未做项与谁签字，`PASS/REVIEW` 就会持续吸收新要求；“再查一层/再穷尽一个源”成为默认。
  证据：214 §1 的 user 叫停；218 的“第二轮穷尽收口”标题 vs 未做项（217 是“未做项收口”）；212 的两轮 REJECT；
  9ea1a21/61ae4f3 撤回认证。（220 证明的是收口链仍未结束，不充当“冒充完成”的证据。）
  **反例**：212 在明确威胁模型与残余后接受，214 主动撤回旧认证，218 不声称受限来源不存在——这些都说明审查
  本身有价值，要改的是停止条件后置，不是减少审查。
- **B. 威胁模型/范围未先定，修补按“示例”而非“一族”。** SQL 证明器为了“证明所有 Python 形态”不断扩张；
  review 每发现一种语法就补一个洞，却不把“有限威胁模型/允许残余/退出条件”放在开工前。证据：212 自述 12 轮后
  才定威胁模型、首轮 50 例未覆盖同族 7 例、48 次重写同一文件；214 的 35–41 轮无限深挖。**反例**：两次 V4.1
  REJECT 抓到的都是真实运行时 fail-open，最终按族修后在明确残余下 ACCEPT，所以不能把全部 review 视为浪费。
- **C. 报告编号、基线与分支真相当成仓库级唯一，实际是分支私有。** 规则/文档写“当前是唯一真相”，但 `f2a46b8`
  与当前/a3a 树互不包含，a3a 又在当前树上叠加改写 STATUS/报告/控制；编号按当前树 max+1 取，必然跨分支撞号。证据：211/212 跨分支同号不同文件；
  `fix-first` 与 `audit-backtest` 互不包含却共享旧基线 `9e79510`；本条审计进行时另一会话又新增 220。
  **反例**：212 在自身分支用全文件名 supersede 211，214 用全名归档 216，都是正确内容治理；坏的是命名空间和合并契约。

这三条与 211 的旧根因（一个事实多处实现、状态由最后写者决定、派生列、除法和单位、时区、假绿门禁、旧文档滞留）
是叠加关系：旧根因让代码/数据出错，新根因让“验证与交付”本身无限循环。后续新规则不替代既有 R1–R7/RG1–RG10。

## 3. 接手认知成本与简化方案

### 3.1 三棵树量化（同一 `onboarding_metrics` 口径）

| 指标 | 11-17 基线 | 当前 c3686b0 | f2a46b8（回测线） | a3a13ba（first-principles 线） |
|---|---:|---:|---:|---:|
| app 文件 / LOC | 105 / 63,185 | 135 / 86,736 | 166 / 110,752 | 139 / 88,369 |
| 最大文件行数 / 最宽类方法 | 6,575 / 136 | 5,171 / 144 | 5,174 / 144 | 5,171 / 144 |
| >150 行函数 / >1000 行模块 | 35 / 17 | 49 / 23 | 73 / 30 | 50 / 23 |
| Day-1 可读录入字符 | 182,422 | 284,439 | 323,222 | 290,318 |
| reports 已 superseded / 总数 | 59 / 132 | 61 / 210 | 63 / 218 | 62 / 211 |

> 注：三棵树原始 `--json` 输出已固化；分支用 Python tarfile 导出，报告数已与 `git ls-tree` 对齐（218/211），没有先前的漏解。
> 行数只作成本信号，不是“接手更简单”的证明。
> 完整对照与复算意图见 `evidence-onboarding-2026-12-31.json`；本表不将行数下降当作接手变简单的证明。

### 3.2 真正的断点、过度抽象与需大量上下文的代码

- **`update.py` / `update_parts`（当前、两条分支相近）**：入口是兼容委托壳，主流程在 `update_parts/flow.py`；
  `update_parts/` 内 86 处 `owner: Any`（`indicator_scope.py` 42、`prices_step.py` 29、`flow.py` 9、
  `financial_history.py` 4、`incremental_check.py` 1、`retry_tasks.py` 1）；`update.py` 5,171 行、144 个方法。新人读入口
  找不到实现、读实现不知依赖。`tests/regression/test_update_structure.py` 只卡文件行数，奖励搬到另一文件而非职责收敛；
  这是“名词减少、上下文未减少”的典型。
- **SQL 安全证明器（仅 a3a13ba）**：`_sql_readonly_ast.py` 22,097 行/15 类/531 个函数（含方法/嵌套）；6 个证明/守卫脚本合计
  +55,352 行，3 个巨型测试 +29,496 行，二者占该分支新增 128,274 行的 66.1%。它只做文件内、纯 AST、有限形态证明，
  不验证运行时、不枚举外部 caller、仍列 7 类 accepted residual 与保守过红。对“本地单用户、作者是自己/AI、风险是
  误写/并发”的场景，应把运行时锁/备份/确认/事务/默认拒绝作为主防线，有限 AST 仅兜底，而不是追任意 Python 语义。
- **回测新域（仅 f2a46b8）**：新增 31 个 app `.py`、46 个测试文件、22 个脚本、39 份新增 docs 文件（9 份 reports +
  30 份 evidence JSON）、+103,219 行；但该分支的
  CODE_MAP/AGENTS 对 `backtest`/`回测`/`行业研究`/`financial_versions` 提及为 0。21 个 JSON 定义、约 140 字符的
  实验文件名、README 1,320 行放 `app/resources`，外加 217/218 的长报告，使入口靠“撞见”而非索引。不是要删研究成果，
  而是要补短 ID 索引、每域唯一入口与当前结论映射。
- **真实交接断点（当前/f2a 未修，a3a 已修，未合入）**：`ResultColumn` 对象在 Web/CLI 保存/恢复/再运行时与
  `string[]` 类型冲突；Web 空库初始化未与 CLI 共用排他锁；`scripts/_clean_overrides.py` 顶层 import 即 DELETE
  正式 SQLite 行；终态/业务健康/进程健康消费者不全。a3a13ba 已给出修复、测试与残余，**不要在主线按 211 §6 重新派工**，
  合入时单独摘取即可。
- **schema/质量域（三者相近）**：`schema.py` 3,351 行混排迁移与当前 DDL；`data_quality.py` 3,186 行与
  `quality/asset_health.py` 双向 import；同名 `_to_date` ×6 返回类型不同，不能按名合并。先行为契约/旧库升级 fixture，
  再拆垂直切片。
- **`onboarding_metrics.py` 盲区**：只计 `app/**/*.py`、报告数、测试文件数，不计 `scripts/`、tests LOC、
  `app/resources` 的文档/JSON。分支 a3a13ba 的 66% 新增成本在它输出里几乎不可见；以后凡是“文件更小所以更简单”
  的结论，先补口径并做行为验证。

### 3.3 简化方案（按收益/风险）

**P0（先做，直接降低误操作/交接失败）**：对象列全链同一契约；Web 初始化补齐排他锁；`_clean_overrides` 只读预览+
双确认+锁/备份/按 id 删（不直接删除）；给 `app/*` 每个新域补 CODE_MAP 活入口（回测先短 ID 索引、历史“当前有效”
块收成一处）；终态统一注册表，遍历所有状态检查聚合/日志/前端消费者。a3a13ba 已有实现的，按显式路径摘取并重验。

**P1（收缩成本，不搞大爆改）**：SQL 证明器冻结范围并优先切到“未登记脚本默认禁止写正式库 + 受控 API + 运行时控制”，
AST 只保留有限形态与真实事故负例；把形态矩阵参数化，删任何用例前先做覆盖矩阵；`update.py` 用“步骤触碰 owner 成员数/
外部入口数/转发壳数”的联合预算替代单文件行数；schema 先做旧库升级 fixture；质量域先抽无副作用 field catalog，
消除循环依赖；报告编号在合并前重编号/加命名空间。

**P2（最后）**：同名日期/数字工具只合并经边界反例证明语义相同的一组；`path_policy`、写锁、ErrorKind、`merge_step_status`、
阈值策略、单位双源、派生列守卫、冷库视图、plan→confirm、`dividend_yield` shim、`legacy_dangerous`、SPA 入口与打包配置
等当前消费者仍在，不能按“看起来多余”删除。

**验收应以行为为准**：同一任务冷启动 agent 在只读 CODE_MAP 后找到入口的次数；对象列四链/初始化双入口锁/
未登记写库拒绝/合并门禁反向用例；旧库升级终态对拍；“整轮成功但数据未追平”可见；而不是单看 LOC。

## 4. Git 历史、关键合并与架构演变

### 4.1 双根、分叉与真正的“最新”

- 两个根：`f4517d2`（07-24 事故隔离基线，只被 `origin/fix/s1-path-isolation` 可达）与 `40ba9ff`（08-28 合并前
  的工作区快照）；`f3747f5`（08-31）并史。`--follow` 在此前断代属历史结构，不是删除。
- 截至本审计开始（active 快照 `f2a46b8`）：`--all` 993 个提交、15 个 merge；本地主线 `9e79510` 630（远程默认
  `5aaf0ba` 落后 2）、当前分支 `c3686b0` 633、active 795、fix-first 是 `c3686b0`+181（814）。
  并发线在审计期间持续前进：13:47 `665a0b4`（220 初版）→14:06 `7cc9924`（交易成本代码）→14:08 `1c7ce03`
  （220 修订）→14:20 `25a9b86`（C4 importer/loader 代码）；这些只在本分支本地，`origin/audit-backtest` 仍是
  `f2a46b8`。取号时 `--all`=994；14:22 复核=1001；最终复验（HEAD=`3a3d34b`，含本轮 2 个后续审计提交）=
  1003。这些是带时点的口径，不是同一串可服务代码，也不复述后续实时 tip。
- **分叉状态**：审计基线 `c3686b0`（`audit-rework-onboarding-architecture` 的 tip；本工作树在其上只增加控制/文档/删脚本审计提交，不改运行时模块）与本地主线 `9e79510` 差 3；`audit-backtest-data-readiness`
  (`f2a46b8`) 与本地主线差 165 且**不含** 12-13 控制修正；相对远程默认 `5aaf0ba` 则分别为 5 与 167。
  `fix-first-principles-remediation` (`a3a13ba`) 是当前分支后代 +181。
  三者均未合入主线。当前的 `.githooks/pre-commit` 修正、pre-merge 门禁和报告编号工具只在本分支；活跃分支仍用旧控制。
- **关键合并节点**（无 PR 正文/评论可验证）：`f3747f5` 并史；`41889363`、`0538a0fc`、`3a8f2181`（11-19 数据/测试
  审计→重构→主线）；`4a95e9f6`/`7607299c`/`61f86b13`/`3e3c4244`（11-19~20 测试与收口）；`f1e49d67`/`c63b49ff`
  （11-20 临时盘、更新/筛选优化）；`f374` 之后 12-08~11 的 `8f79fddd`/`7a472769`/`9e79510`（更新增量优化合并）。
- **PR**：GitHub 公开只读 API 返回 `pull requests=[]`、`open issues=0`；本地 15 个 merge 都是本分支合并提交。
  212/215 等引用的 `.task*`/review 文件在私有工作区，不是可审阅的 PR 讨论。

### 4.2 哪些有意、哪些遗留、哪些为已消失问题而生

| 时代/主题 | 留下结构 | 今天仍要吗 | 判断 |
|---|---|---|---|
| 07-22 事故→路径隔离/S1 | `path_policy`、S1 包装器、证据捕获、生命周期 | 要 | 唯一结构防线；不可删 |
| 并发写与红队 | `update_lock`/`exclusive_update`、CLI plan→confirm、SPA 入口、job 状态 | 要 | 写锁/不可逆操作/fresh clone 的安全/可用价值仍在 |
| 数据完整性与吞吐 | raw/archive、冷库 17 视图、readiness cache、统计 worker | 要 | 冷库/缓存有真实正确性/运维消费者；211 的“不迁”结论仍成立 |
| 11 月指标/告警/单位 | 派生列注册表+守卫、RG1–RG4、单位双源、复合指标 Skill | 要 | ROCE 清空/100 倍错乱事故的直接防线 |
| 11-17 以后工程治理 | pre-commit、RG5–RG10、preflight/lease、temp hygiene、scoped runner | 要，但工具自身要验证 | 本轮发现合并绕过/fail-open 无痕并补齐；新规则不新增编号 |
| 残留的旧清单 | `_domestic_direct`、预览页、旧遮蔽别名、运行时 CSMAR 裁定器、PDF 除权链 | 已删/迁出 | 136 §7 的旧“可直接删”只作历史；不要重派工 |
| 新回报 | `audit-backtest` 的回测/行业数据/研究索引；`a3a13ba` 的 SQL 证明器和 6 个巨型守卫 | 部分要、部分过度 | 研究数据可保留但需索引；运行时控制必须保留，证明器应收缩 |

**为已消失的问题引入 / 已失效的结构**：`_domestic_direct`（代理直连开关从未生效）、除权日 PDF 解析链（走结构化源后
整体删除，但公告 PDF 下载/归档是另一个仍在用的对象）、`/design-preview` 假数据样稿、运行时 CSMAR 裁定器（迁到
测试支持面）都已无当前消费者；`legacy_dangerous` 看起来像遗留，但它是两条安全门禁的固定负向 fixture，不能删。
SQL 证明器的扩张则是对“完整防恶意运维”这一被主动收窄的威胁模型继续投入（212 已把 argparse/config/DB 元数据动态
SQL 列 accepted residual）；它解决的不是当前用户风险，却留下 2 个万行文件与 6 万行测试，这是“过度设计”而非“历史遗留”。

**历史包袱的边界**：`legacy_dangerous`、跟踪的 `static/index.html`、打包配置副本、`cold_archive_split.py`、
`populate_csrc_industry.py`、`null_reason_sweeper` 的现位置、`screening_readiness_cache`、`cli/protocol.py` 都有测试或
runbook 消费者；`trust_env=False` 的代理路由不能用离线测试替代真机验证。报告 136 §7 的“永久保留”清单随 211/本轮
更新后仍然成立；只是标题不能再把已 historical 的 136 当“现行硬规则来源”。

### 4.3 可安全移除的项（已执行）与下一步

**已删除**（单独 `chore`）：`scripts/fix_csv_stock_codes.py`（47 行）与 `scripts/verify_deducted_profit.py`（33 行）。
全仓 tracked 文本零引用，所有活跃分支中内容未改，PyInstaller spec 没有引用；两者都是硬编码路径的一次性临时脚本。
历史仍在 Git 中，可回溯；删除不改变运行期。

**仍应保留**：上述“要”的防线与 136 旧项；另有 `full_audit.py` 零 W7 消费者但 a3a13ba 在改（+6/−2），先协调不删；
`capture_formal_evidence.py`、`import_financial_sector_items.py`、`repair_bse_qfq.py`、`verify_data_completeness.py`
零当前消费者但有独立运维/证据能力语义，先确认运营价值再改引用，不能按“未 grep 到调用”批量删。

**先改/迁移而非删除**：`_clean_overrides.py`（a3a13ba 已有安全版，合入时单独摘取并复验）；两份 default.yaml 的打包映射；
schema 迁移折叠（需旧库升级 fixture）；`_to_float`/`_to_date` 只合并同契约子集；`update` 巨型对象；质量域循环 import；
SQL 证明器的万行范围。**没有发现其他可“今天直接删且不触碰活跃改动”的生产文件。**

## 5. 本轮把共性问题沉淀成什么

| 形态 | 落点 | 能拦住什么 |
|---|---|---|
| 规则（合并既有，不新增编号） | `AGENTS W5`：审计/验证先写死用户结果、威胁模型/不做清单、停止规则；`W8`：报告号按全仓取号、引用写全文件名；AGENTS 仍 299 行 | 审查无界/按例修补/裸编号二义；不增加规则通胀 |
| Skill（扩既有） | `docs/skills/multi-agent-safe-session/SKILL.md`：preflight 新增报告编号 WARN 的读法、跨分支取号、合并门禁与收尾清单 | 新会话把“编号/基线”当 worktree 私事而撞号 |
| 自检自动化 | `scripts/session_preflight.py`：扫描 HEAD、当前工作区（含未跟踪/已暂存）与各本地/远端 refs 的 `docs/reports`，WARN 报出同号不同文件与全仓下一空闲号（不阻断；失败 fail-open） | 给号前就能看到已占用/碰撞；本轮取号时实见 220 后取 221；工作区已有 221 时推荐 222 |
| 提交/合并自动化 | 新增 `.githooks/pre-merge-commit`（转发同一 `pre-commit`），更新 README 与安装脚本；`pre-commit` 的 fail-open 各分支补写 `hook-skips.log` | 默认合并会触发同一门禁、fail-open 留痕；但 `--no-verify`、未安装钩子或仍用旧钩子的分支仍能绕过 |
| 维护 | 两个零引用脚本删除；`AGENTS` 300 行内改写既有条；README/STATUS/KB/CODE_MAP 更新至 12-31 | 减小可安全移除的旧成本；不把旧文档当当前规则 |

**验证（本次本分支）**：新增 preflight 8 个测试（含采集、工作区未提交号、build_report 接线）、hook 2 个（merge 拦截、
fail-open 留痕）、安装器 1 个（PowerShell 不按 CWD 找仓库）；连同既有 preflight/预提交/守卫/到期门禁与安装器测试，
5 个文件 **95 passed**；ruff、`sh -n`（pre-commit、pre-merge-commit、安装脚本）、
PowerShell 语法解析均通过。过程证据见 `evidence-architecture-verification-2026-12-31.json`；提交后在干净 HEAD=`3a3d34b`
复验同 9 项全部通过（95 passed）并另存 `evidence-architecture-verification-final-2026-12-31.json`。
**未做**：不跑全量 S1、不查/写正式数据库、不启动 Web、不把其他分支的修复合入本分支。独立 review 结果与主控处置见 §6。

## 6. 独立审查、处置与局限

独立复核 agent 的结果（均为只读、未改 tracked）：

- `verify-claims`：核心数字全部复算 PASS；抓出的必须修项已全部落盘——220 的第三轮语义此前只当撞号而漏报；
  `prices_parts`/`indicator_parts` 模块名不存在（实际 86 处 `owner: Any` 分布在 6 个真实文件）；12.8 万新增是六天累计
  而非单日；远程默认主线仍是 `5aaf0ba`；217 标题是“未做项收口”；`a3a13ba` 是当前分支后代而非互不包含；函数计数按
  AST 标准含嵌套/方法是 531。报告已逐条更正并把 220 的状态纳入 §1/§2。
- `verify-implementation`：独立复跑当时 4 个测试文件（93 passed）、guards/ruff/sh -n/ps1 parse/diff-check 全部通过；
  抓出的两个必须修项已修并重验：新 hook 文件头误写的 220 改为 221；preflight 原先漏当前工作区未提交报告（221 已存在时
  仍建议 221），现已并入 HEAD+WORKTREE 并加工作区反向测试，下一空闲为 222。另修了 PowerShell installer 按调用者 CWD
  误操作别的仓库 hooksPath 的既有缺陷、`origin` 符号引用过滤、碰撞文案改为“同号不同文件”，并补安装器回归。
  复核后的 5 文件靶向回归为 **95 passed**；未做的 P2 backlog（同号同名不同内容比较等）保留在复核记录。

当前保留的清醒边界：

- **没有真实新人接手计时/对照**；“局部改动一个工作日、独立更新步骤数天、数据发布/schema 数天+风险分层”只是基于入口
  与闭包的结构估计，不是实证天数，也不承诺“按行数下降就能接手”。
- **无 GitHub PR 评审内容**；review 号与 212 的 12 轮/2 次 REJECT 来自分支报告与提交标题，未逐轮重读其未跟踪附件。
  报告 212 自述最终 scanner 树的 S1 未重跑/曾以并发 97 结束，本轮不宣称那棵树全绿。
- **数据/回测交付正确性不在本次审计**；12-31 并发 220 自述 C3 全表仍 HOLD、C4 未执行、DB 仍 v5 候选，并留 000530
  潜在回归；本报告只将其自述状态作为“收口未完成”的流程样本，不替代独立数据验收。
- **没有证据证明旧报告直接导致某个错误代码提交**；结构冲突（报告号/基线/分叉）是已证实事实，因果链不可验证。
- **没有合并/修复 211 §6 的旧待办**；a3a13ba 已有实现但未合入本分支。合入时应单独摘取结果列/初始化锁/
  `_clean_overrides`/健康与终端消费者等，避免按旧报告重新施工；同时先解决 211/212 重号。
- 当前分支没有 f2a46b8 的 backtest 代码与其 218 份报告；本报告引用 f2a46b8 的结论以 §7 全名/归属为准。报告的精确数字以
  `docs/evidence/` 本轮 JSON 为单一来源；其他日期、行数、review 次数属于各自分支/报告口径，更新前需重查。

## 7. 来源与复算

- 本轮量化：`docs/evidence/evidence-architecture-rework-2026-12-31.json`；
  接手测量：`docs/evidence/evidence-onboarding-2026-12-31.json`；
  控制验证（过程）：`docs/evidence/evidence-architecture-verification-2026-12-31.json`；
  最终复验（提交后干净树）：`docs/evidence/evidence-architecture-verification-final-2026-12-31.json`。
- 当前代码地图：`docs/reference/CODE_MAP.md`；当前状态：`docs/STATUS.md`；文档地图：`docs/README.md`。
- 前序：`reports/211_REWORK_COGNITIVE_AND_ARCHITECTURE_AUDIT_2026-12-13.md`（当前分支；在 a3a13ba 分支被
  `reports/212_FIRST_PRINCIPLES_REMEDIATION_2026-12-13.md` supersede）；`reports/212_BACKTEST_IMPLEMENTATION_DEEP_DIVE_2026-12-16.md`、
  `reports/214_BACKTEST_DELIVERY_2026-12-18.md` 等只在 f2a46b8 分支；`reports/220_FULL_COMPLETION_PHASE3_2026-12-31.md`
  是审计期间由另一分支新增的第三轮收口报告（初版 `665a0b4`，14:08 修订；其后分支还有代码提交）；本报告只引用其自述
  高层状态（C1/C2 均已签、C3 全表 HOLD、C4 未执行、DB 仍 v5 候选、000530 潜在回归），**未独立验收其数据**。
- 复算命令（在 worktree 根）：
  - `git log --all --no-merges --since='2026-12-13T00:00:00+08:00' --until='2026-12-31T00:00:00+08:00' --date=short --pretty=format:'%H%x09%ad%x09%s'`
  - `git rev-list --count --no-merges c3686b0..fix-first-principles-remediation`
  - `git log --no-merges --format='%s' c3686b0..fix-first-principles-remediation`（筛 `^fix(\(|:)`、`^fix\(sql\)`）
  - `git diff --numstat c3686b0 a3a13ba` / `git diff --stat c3686b0 f2a46b8`
  - `python scripts/onboarding_metrics.py`（分支复算用 `git archive <ref>` 导出后 `--root`）
  - `python scripts/session_preflight.py --json`（取号前输出含 211/212 碰撞、下一空闲 221；工作区已有 221 后下一空闲 222）
