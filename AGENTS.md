# AGENTS.md — 项目智能体规则

本文件为 AI 助手（opencode/Codex 等）在本仓库工作的强制规则。

## 0. 单一来源协议（先读这一节）

本文件是 **AI 在本仓库行为规则的唯一来源**，也是唯一的注入面。四类内容分工固定，不许混：

| 内容 | 唯一落点 | 禁止 |
|---|---|---|
| AI 该怎么干活（工作流、纪律、禁区） | **本文件**（§执行纪律 / §反返工 / §Git 纪律 / §不要删清单） | 新建 `*lesson*`、`*规则*` 文档；把规则写进报告正文；只留在对话里 |
| 一次事件的证据（数字、日志、复现） | `docs/reports/<NNN>_*.md` | 在 AGENTS.md 里堆数字 |
| 运行期硬约束 / 环境事实（DuckDB 上限、源封禁、schema） | `docs/runbooks/ops-knowledge-base.md` | 在代码注释或报告里重抄一遍 |
| 可复用操作流程（如建复合指标） | `docs/skills/*/SKILL.md` | 把 10 步清单塞进 AGENTS.md |

**规则格式**（新增必须照抄；`RG5` 强制「编号唯一 + 每块带证据 + 总行数 ≤300」）：
`### W<n|R<n> 一句话标题` + `- 规则：可执行的动作` + `- 为什么：<reports/NNN §x | tests/… | scripts/…>`。

编号约定：`W*`=工作流、`R*`=返工根因，**都只在本文件定义**；`D*/S*/E*/I*/C*` 归知识库。
注意：知识库 §10 的 `R1–R16` 是 2026-10-30 崩溃恢复项，与本文 `R1–R8` 同名不同域，
引用时必须写 `AGENTS R3` / `KB R5`。

**容量**：本文件 ≤ 300 行（`RG5` 强制）。超限按文末「规则维护」降级，不许无限追加。
**执行现实**：远端**没有 CI**；本地**已装** `pre-commit`/`pre-merge-commit` 钩子（`core.hooksPath=.githooks`，2026-12-31 补合并门禁）跑
RG1–RG10 + 暂存 `.py` 的 ruff。`--no-verify` 能绕过，但**绕过的就是唯一自动防线**——除非确有理由，别用。

## 项目一句话

A股价值投资研究与筛选工具：FastAPI + DuckDB/SQLite + Vue3 前端，CLI 入口 `vd.bat <command>`。

## 文档规则（强制，防止"读到过期结论"）

### 1. 必读顺序（任何任务开始时）
1. `docs/reference/CODE_MAP.md` — **代码地图**：想改 X 就读 Y（含 7 本词汇表 + 同名陷阱）
2. `docs/STATUS.md` — **当前状态唯一权威**（当前裁决、剩余缺口、进行中工作）；`docs/README.md` — 文档地图与生命周期
3. `docs/runbooks/ops-knowledge-base.md` — **域知识/运行期硬约束**（`D*/S*/E*/I*/C*` 定义处）。**不必通读**：
   改数据/更新/存储/口径前先 `grep -n "<关键词或编号>"` 定位，域事实以它为准
4. 任务相关代码/文档；做指标/筛选时读 `docs/skills/composite-indicator/SKILL.md`

### 2. 文档状态语义（front-matter `status` 字段）
| 状态 | 含义 | 处理 |
|---|---|---|
| `approved` | 当前有效 | 可作建议依据 |
| `superseded` | 已被取代（`superseded-by` 指向新文档） | **禁止**引用为当前结论；仅追溯用 |
| `historical` / `archived` | 历史决策 / 已归档 | 同上；`archived` 默认不读 |

### 3. 禁止行为
- ❌ 引用 `status: superseded` 的结论当当前状态（如 25/27/28 的 BLOCK 已被 29 更新）；引用 `docs/archive/`、
  `docs/evidence/` 当结论依据（证据 ≠ 结论）
- ❌ 把会话产物（findings/progress/task_plan）写入 `docs/` —— 一律放 `.planning/<date>-<topic>/`
- ❌ 修改 `docs/reports/` 历史报告正文（只可改 front-matter 状态字段）

### 4. 必须行为

- ✅ 建议必须标注依据路径 + `last-reviewed` 日期；新文档必须带 front-matter（status/category/last-reviewed）
- ✅ 结论/状态变化时：更新 `docs/STATUS.md` → 新报告写 `docs/reports/` → 旧文档 front-matter 标 `superseded` + `superseded-by`
- ✅ 机器证据（JSON/hash 等）只放 `docs/evidence/`
- ✅ 修订 PRD（`docs/decisions/01_PRODUCT_REQUIREMENTS_V1.md`）时同步更新其 `last-reviewed` 并记录变更到其修订章节

### 5. 隐性知识回写规则（强制，防止"知识只存在于对话里"）

**背景教训（2026-09-01 体检）：** 大量运行期硬约束只活在报告/会话里（12GB 实验库"为什么不敢删"、DuckDB 上限、东财封禁），新会话要翻几十份报告才拼得全。现立规则：

- ✅ **对话中确认的任何固定事实/硬约束/保留期限/口径裁决，必须在本会话内写入文档**——优先登记到 `docs/runbooks/ops-knowledge-base.md`（运行期硬约束唯一常驻入口，含环境/数据源/DuckDB/口径/门禁/git 约束），同时更新其 `last-reviewed`
- ✅ 新约束涉及状态变化时，按 §4 流程更新 `docs/STATUS.md`
- ✅ 决策附着在决策物上：schema/代码级设计（quarantine 隔离表、冷热分层）在代码注释或 knowledge-base 登记意图；**AI 自己的工作流教训**一律并入 §执行纪律，不得新建 `*lesson*` 文档
- ❌ 禁止把"定了但没写"的结论只留在对话里；会话结束时对话中不应残留未落文档的固定结论
- ❌ 禁止删除/清理任何有保留期限的产物（如数据库重建回滚快照）而不在本文件/STATUS 登记依据

## 常用命令

```bash
# 会话开工自检（W4 执行器：脏工作区/别的 worktree/别人的 pytest/8765；退出码 2 = 先别动手）
uv run --locked python scripts/session_preflight.py
uv run --locked python scripts/scoped_pytest.py tests/regression/test_xxx.py -q   # 靶向测试唯一入口：自动建根、跑完必删
# 测试（S1 隔离回归，保护正式数据库）
scripts/s1-pytest.ps1 tests/regression
uv run --locked ruff check app tests/regression          # 静态检查
# 全部门禁一条命令：RG1–RG10（时区/状态合并/单位/派生域/规则来源/编号/supersede/真相源/测试资产/编码）
uv run --locked python scripts/check_rework_guards.py
# 提交门禁钩子（已装）：sh scripts/install-git-hooks.sh 安装 / bash .githooks/pre-commit 试跑
# 认知成本度量（不做门禁；改结构/拆文件后用它证明"真的变简单了"）
uv run --locked python scripts/onboarding_metrics.py --compare docs/reference/onboarding-baseline-2026-11-17.json
# 前端门禁（cd frontend 后）；锁文件
cd frontend; npm run lint; npm run test; npm run build
uv lock --locked
```

## 执行纪律（W1–W8，2026-11-17 实测 `reports/138`；W8 见 `reports/140`）

> 这一节管的是"AI 怎么干活"，不是"产品怎么工作"。复盘来源：`reports/138`（sleep 2.5 小时、两次全量 57 分钟且失败与改动无关、一个 agent 两小时零落盘）、`reports/140`（并行写同一文件）、`reports/144`（多会话同仓）。

### W1 改文件只用"精确匹配、不匹配就报错"的编辑，不用 sed / 内联 heredoc 拼中文或 SQL

- 规则：改文件用精确字面量替换（替换前后各校验一次）；批量生成内容先写临时文件再落盘；
  每次改完立刻 `ruff check <单文件>`。
- 为什么：`reports/138` §3.1 —— 3 次替换静默没生效、2 次控制台编码写成 mojibake 直接 `SyntaxError`、
  1 次写入真实换行写成语法错误（29 个 ruff 报错），每次都要重读整块重写。

### W2 后台任务用作业工具等待，不用 `sleep N` + `tail`

- 规则：起后台任务后用 `job_output(wait=true, timeout_ms=…)` 阻塞等待；禁止用 `sleep` 轮询日志。
- 为什么：`reports/138` §2 —— 单会话纯 sleep ≈ **2.5 小时**，是最大单项浪费；工具本身不是瓶颈（python 启动 151ms、开库+聚合 329ms）。

### W3 查证类查询先聚合后取样，禁止无 `LIMIT` 的明细 dump

- 规则：先 `COUNT(*) GROUP BY 桶`；需要样本再 `LIMIT 10`；扫大表前先想"能否用主键/索引缩成区间"。
- 为什么：`reports/138` §1 —— 未加 LIMIT 的明细 dump 一次吐 14KB 被截断进 spill 文件，关键信息淹没；同一个聚合对 14 万行表重复跑了 3 次。

### W4 并行会话的共享可变状态一律私有化，开工前先侦察

- 规则：**开工前**先跑 `uv run --locked python scripts/session_preflight.py`（查他人未提交改动 / 其他
  worktree / 8765 端口 / 别人的 pytest 进程）。BLOCK 就换私有资源：工作树 `git worktree`（本环境可用
  `enter_worktree`）、分支独立、Web 端口按 `web.port` 分配、**全量 S1 只由主控串行跑**（端口与 Python
  进程表是机器级的，worktree 隔不开）；agent 在跑时不重启共享 Web 服务、不写正式库，验证接口只在
  临时库起临时实例。命令级流程见 `docs/skills/multi-agent-safe-session/SKILL.md`；preflight 还核对 hooks
  已武装（`core.hooksPath` 指向 `.githooks` 且 `pre-commit`/`pre-merge-commit` 都在；未装/半装 WARN，先跑安装脚本）。
- 为什么：`reports/144` §2 —— 同工作树两写者一次踩出 6 类冲突：改动被对方 `commit` 吸走两次、5 个历史
  提交因「新模块未入库就被 import」而 `ModuleNotFoundError`、裸 pytest 让 S1 preflight 反复失败、
  8765 被占触发 `freeze S1`、对方中途写文件造出假失败。靠"大家小心"是概率性的，私有化是结构性的。

### W5 派活与审查：时间盒 + 落盘 + 提前定验收/停止

- 规则：任务书必须写死「最多 N 分钟」「每完成一个文件就落盘」「做不完交现状 + 卡点」；审计/验证任务另须先写死
  用户要的结果、威胁模型/不做清单、审查停止规则（只对范围内影响结论或用户风险的 P0/P1 出 must-fix，P2/nit/新范围记 backlog，一轮无新 P0/P1 即收口）；超时/一轮无 P0/P1 即停，判据类先由主控用 SQL/复现自证，空闲 agent 催一次、无落盘就中断。
- 为什么：`reports/138` §4（无时间盒导致两小时零落盘）；`reports/224_REWORK_REVIEW_AND_MINIMAL_REPAIR_2026-12-31.md`（复核说明：停止规则必要，但 212 的 REJECT/214 的撤回不等于“冒充完成”，A 根因撤回；只保留具体边界证据）。

### W6 测试范围：定向优先；全量 S1 只走包装器，禁止裸跑
- 规则：改动 <5 个文件先跑定向用例；全量只在合并前跑**一次**，且必须 `scripts/s1-pytest.ps1 tests/regression`
  （服务在跑时 wrapper 按设计拒绝 freeze S1，不得绕过——若原因是别人在跑，见 W4）。
- **临时根不许手搓**：靶向测试只走 `scripts/scoped_pytest.py <目标>`（`try/finally` 保证删根 + 开跑前
  回收旧残留）；**禁止** `mktemp -d` + `--basetemp` 这种跑完没人删的写法。`reports/149`：`%TEMP%` 这样
  涨到 **107 GB**，全量回归报 50 个 `No space left on device`（像代码塌了）。
  自有根超 5 GB WARN、超 15 GB BLOCK；总 %TEMP% 超 15/25 GB 亦 WARN/BLOCK；清理用 `python scripts/temp_hygiene.py -h`。**卷级余量同属硬门禁**（`reports/225`）：开工/包装器/全量前查 C、D 真实余量，<15 GB BLOCK、<30 GB WARN（探测失败也 BLOCK），大额备份或导出先用 `session_preflight.py --require-bytes` 声明余量（产品 `vd backup create` 也内置目标卷峰值检查）；**整库备份按最小可行**，只滚动保留最近 1 套可用全量备份（危险操作临时另留一份、验证后轮换），不再要求 3 套或未实现的增量链。
- 为什么：`reports/138` §1/§6.4 —— 两次全量 57 分钟且失败都与改动无关；**裸跑全量会派生真实的
  `app.web.main` / `data auto-update run` 子进程**（实测留 4 个孤儿进程）。`reports/144` §2 C3：别人的
  裸 pytest 会让本会话 S1 preflight 反复失败。`reports/225`：D 只剩 3 GB 时旧检查仍 PASS，S1 自动清扫路径曾被 TAB 写坏、scoped 清理失败被吞掉，3 套备份硬指标把项目做重。新增测试按 `test_<域>_<行为>.py` 命名、事故编号进 docstring。

### W7 删除 / 取消跟踪前先 grep 契约测试

- 规则：`reports/136` §7 这类"可移除清单"只是**候选**；动手前先
  `grep -rn "<路径>" tests/ scripts/ *.spec docs/runbooks/`，有存在性断言或**运维指引**就不能删，
  并回来更正清单。
- 为什么：`reports/137` §3 —— `legacy_dangerous/` 被两条门禁当固定 fixture；`index.html` 的"必须跟踪"被误读成
  wheel 测试要求（实际要求的是构建后产物），两条都差点误删/误改。`reports/140` 又抓到同型：
  `populate_csrc_industry.py` 代码零引用却是 `docs/runbooks/ops-data-rebuild.md` 的运维步骤
  —— **grep 漏了 runbooks 就等于漏了使用者**。

### W8 并行 agent 必须有文件租约，写同一文件先认领

- 规则：同时跑多个 agent 时，先按文件/目录划分**互斥的写域**写进任务书（「你只准写这 N 个文件」），
  跨域修改走主控串行合入。**提交只按显式路径**：`git add <file>…` / `git commit -- <file>…`，
  禁止 `git add -A`、`git add .`、`git commit -a`，提交前 `git diff --cached --stat` 核有无跨主题文件混入。
  **新建模块必须先单独入库**再让别人 `import`；提交钩子审核**索引快照**，worktree 列表读取用 `--porcelain`（`reports/211_REWORK_COGNITIVE_AND_ARCHITECTURE_AUDIT_2026-12-13.md`）；**报告号是分支私有的**：新增前人工核对可见分支，合入前重编号（后取号者改名），合入点由 pre-merge + RG6 硬拦；跨分支同号时引用写全文件名（`reports/224_REWORK_REVIEW_AND_MINIMAL_REPAIR_2026-12-31.md`）。
- 为什么：`reports/140` §R9 —— `0024586` 与 `f6e9cd2` 在 `calculator.py`/`update.py` 上重叠 5.5 小时；
  `W1–W7` 原本**没有一条**涉及文件所有权，而静态门禁只能事后抓、管不了同时写。`reports/144` §2 C1/C2
  是同一事故的**被撞方视角**：双方都写了"只改这 N 个文件"、也都按路径 `git add`，仍被对方 `commit -a`
  吸走两次并留下 5 个 `import` 不通的历史提交。`reports/140` §14.4 是对方自查（违反 W8 三次）。

## Git 纪律（强制，防止工作丢失）

**背景教训（2026-07）：** 7-26 ~ 7-31 共 5 天的审计修复、数据重建脚本、60+ 测试全部未提交，仅因 AI 默认"不主动 commit"且项目无规则兜底。现立规则如下：

### 1. 提交时机

- ✅ **会话结束前**：若工作区有未提交变更，必须提交（这是默认动作，不再等待用户明确要求）
- ✅ **里程碑完成时**：每完成一个可独立验证的阶段立即提交
- ✅ 提交前先 `git status`，确认没有误入 `data/`、构建产物、证据目录等被 ignore 的文件；禁止跨主题打包提交（按 docs/ feat/ fix/ chore/ 拆分）

### 2. 提交边界（哪些永不提交）

- `data/`（正式数据库）、`*.whl`、`app/web/static/assets/`（构建产物）、`tests/regression/<hash>/`、`docs/evidence/evidence-s0|s1/`、`_legacy/`、`.omo/`、`.opencode/`、`.planning/`、`frontend/test-results/` —— 见 `.gitignore`；有遗漏先补 `.gitignore`，不硬提交

### 3. Push 纪律

- ✅ 每个会话的提交完成后 **必须 `git push`**（remote 已配置：`origin` → github.com/bootition/value_dashboard）
- ✅ 推送前 `git fetch` 检查远程是否有新提交，有冲突先解决再推
- ✅ 代理：本机通过 `127.0.0.1:10808` 访问 GitHub（已在 git 全局配置 http proxy），如网络变更需重新确认
- ✅ 重要历史分支/事故基线打 tag 并推送（如 `incident-2026-07-22`、`s1-path-isolation-archive-156dded`）
- ⚠️ **网络失败必须如实告知**：push 失败（如忘记开梯子、`Failed to connect to github.com`、认证失败等）时，**禁止**说"已推送/已提交完成"；必须明确告知用户「push 失败 + 原因 + 当前状态（提交在本地但未上远程）」，并提示打开梯子后重试（`git push`），直到 `git ls-remote origin` 确认远程已更新

### 4. 提交消息风格

参考现有历史（`feat:` / `fix:` / `chore:` / `docs:` 前缀 + 中文摘要 + 可选要点列表）。

### 5. 会话收尾检查清单（每次会话结束前强制逐项执行）

1. ✅ 工作区 `git status` 清零（有未提交变更则按主题提交）
2. ✅ `git push` 到 origin（代理 127.0.0.1:10808；失败必须如实告知，见 §3）
3. ✅ 按"文档规则 §5"提炼本会话确认的知识到 `docs/runbooks/ops-knowledge-base.md`（或更新其 `last-reviewed`）
4. ✅ 清实验产物：数据库副本、临时 CSV、调试脚本、`.planning/<本会话>/` 中间文件，以及工作树 `.planning` 大件；有保留期限的先登记，整库备份只留最小可用（reports/225）
5. ✅ 本会话学到的"怎么干活"是否已并入本文件 §执行纪律（**不得**新建 lessons 文档）？证据是否已落 `docs/reports/`？

## 反返工硬规则（强制，2026-11-17 复盘 `reports/133`）

**背景教训（2026-10-18 ~ 11-17）：** 46 次提交里 23 次是 `fix`；25 次 `fix`+`chore` 中 **15 次（60%）
在 96 小时内又改到同一批文件**；19 份报告 5 份被自己人取代；ROCE 一个指标 40 小时内返工四次（4,322 行），
PDF 除权日方案 26 小时建成又被整体删除（1,769 行）。根因不是能力，是 7 类**固定生成机制**（`reports/133` §4）。

> **总判据（先问这一句）**：这次修复有没有改变"下一次同类事故的生成条件"？只改出口表现 = 延期付款，不算修完。

### R1 一个事实，只能有一个实现

- ❌ 禁止把同一语义（缺口数、市值、可信判定、时区、单位口径）在第二处再写一遍
- ✅ 发现第二份实现时，**先合并成单一函数**，再改调用方（`reports/117`/`126` 的教训）
- ✅ 单位/百分比口径必须同时登记 `app/core/screening/field_units.py` **与** `frontend/src/utils/screening-format.ts`
- 🔒 门禁：`scripts/check_rework_guards.py` RG3（跨语言单位一致）、RG1（时区单源）

### R2 状态必须由事实派生，不得由"最后一个写它的人"决定

- ❌ 禁止 `{**子步骤, "status": ...}` 这类覆盖式合并；状态一律走 `job_status.merge_step_status()`（`rejected` 最高、永不被覆盖）
- ❌ 禁止用"刷新时间戳"掩盖陈旧（`calculated_at` 刷成当天 ≠ 数据是新的）
- ✅ 证据必须带**真实读数**：写"批量写入 N 只/M 行"而不是"批量写入"；报告里的关键数字必须能追到日志/evidence
- ✅ **报告/STATUS/KB 里的硬数字只能"引用"不能"手抄"**：能复算的数字（行数、期数、只数、覆盖率、
  阈值）必须写进 `docs/evidence/` 的证据 JSON 并由脚本生成，正文只允许引用其路径。
  做不到复算的，写"约/量级"并标注口径，**不得给出精确到个位的数**。
  （`reports/133` §7 的升级条款已在 24 小时内被触发 ≥4 次：`432,343`→`432,523` 曾同时错在
  STATUS + KB + reports/139 三处；`79 期`→实为 86、`5,666 只`→实为 5,934 亦同型。
  这是四份调查一致指向的**单一最大返工源**，且是唯一"没有任何执行器"的那一类。）
- ✅ **"改了多少行"必须修前按同一谓词数一遍 + 修后终检**，不采信驱动返回的 rowcount
  （DuckDB 对 `UPDATE` 返回 −1；`reports/138` §3.4 里同一个坑踩了三次）
- ✅ 新增探针/门禁时，必须同时写"它会失败"的反向用例；验证对象与实际提交必须是同一索引快照，未知执行异常不得包装成环境问题放行（`reports/125`、`reports/211`）
- 🔒 门禁：RG2、`tests/regression/test_rework_guards.py` §2（检查器必须抓得到）

### R3 派生列三件套：保全 + 重建 + 校验（缺一不可）

- ✅ 任何"不由指标计算器 staging 产出、但住在 `indicator_snapshot` 里"的列，必须在
  `app/core/indicators/calculator.py::derived_snapshot_domains()` 登记（列名 + 重建函数）
- ✅ 两条发布路径（`_publish_snapshot` / `_publish_snapshot_delta`）都走 `_derived_columns_guard()`：
  删除前按 `(stock_code, report_date)` 保全 → 重建 → 校验没有列从"有值"掉到"全空"
- ❌ 禁止只给某一条发布路径打补丁（`reports/131 §9` 只补了整表路径，增量路径当天仍在清空）
- ❌ 禁止用"名单式补丁"（`*_pending` 集合）代替重建触发；名单只能做兜底
- 🔒 门禁：RG4、`tests/regression/test_snapshot_derived_columns.py`

### R4 每一次除法都要过四问（比率类指标的最高风险在分母）

1. 分母到底是什么（精确字段路径，不是中文术语直译）？
2. 它会不会趋零或变负？≤ 0 时**只标 `status`**，不截断、不设上限、不置空；
3. 量级对得上外部标杆吗（ROCE 16%–52%、PEG<1、F-Score 0–9、Z-Score 1.8/3.0）？
4. 空值是"数学不成立"还是"数据没抓到"（写进 `indicator_null_reason`）？

- ❌ 禁止用护栏（`if abs(x) > 1: None`）掩盖看不懂的数字 —— 48 只真实 ROE > 100% 曾被静默置空
- ✅ 新复合指标一律走 `docs/skills/composite-indicator/SKILL.md` 的 10 步清单
- 📎 依据：`reports/131` §10（8 个坑）、`reports/132`（分母口径四次返工）

### R5 "今天"永远是北京时间

- ✅ 只用 `app.core.financial_period.cn_today()` / `cn_now()`；跨日比较必须先 `astimezone(CN_TZ)`
- ❌ 禁止 `date.today()`、`datetime.now(UTC).date()` 参与"距今几天 / 是否到期 / 同一交易日"判断
- 🔒 门禁：RG1；依据 `reports/117` §7、`reports/118` §3（两次 UTC/CN 边界事故）

### R6 不得一票否决：逐股隔离 + 阈值硬阻断

- ✅ 单只股票的数据问题只能隔离该股票（`max(50, 1%)` 或占比 ≥1/3 才整批拒绝），并在响应里如实披露 `quarantined_codes`
- ✅ 熔断桶必须是 `(adapter, data_type)`，只计"源不可用"；`legal_empty` / `per_symbol_data_error` 不增不减
- ✅ 空适配器链是**环境问题**（`source_unavailable`），不是"该票没数据"
- ❌ 禁止把"某只股票缺失"升级成"全站不可用"（`reports/117` 的全市场快照被拒）

### R7 口径变更必须走 Skill 清单，且必须在报告里写"为什么不选另一个口径"

- ✅ 报告必须有一节"外部核验 + 反例"（书里的标杆、手算 1 家、行业常识）；口径被推翻时，新报告
  `supersedes` 旧报告并把旧报告 front-matter 标 `superseded`；结论必须附依据路径 + `last-reviewed`（§4）
- 📎 依据：`reports/128 → 129 → 130 → 132`（同一指标 40 小时内四次返工，全是口径没定死）

## 不要删清单（已固化在本表；`reports/136` 已 historical，仅供追溯）

**用法**：要删任何"看起来多余"的结构前，先查这张表 + 做 W7 的契约测试 grep（含 `docs/runbooks/`）。
判据是 **"能指出它防的是哪次事故，就不算过度设计"**——下表每项都对应一次已发生的事故，永久保留。

| 项 | 看起来可删的理由 | 删了会重演的事故 |
|---|---|---|
| `storage/path_policy.py` + `scripts/s1-pytest.ps1` + 证据捕获 | "本地工具，路径校验太重" | 2026-07-22 测试写坏正式库（`incident-2026-07-22`）——这是唯一的结构性防线 |
| `storage/update_lock.py` / `exclusive_update` | "单人工具，不会并发" | 自动更新子进程 + CLI + Web 三方并发写库 → DuckDB 损坏 |
| `adapters/base.py::ErrorKind` 七分类 | "错误就是错误，分类这么细干嘛" | `reports/117` 熔断放大：5 只股票让 3 个源同时熔断、假 `retry_exhausted`、永久 missing |
| `job_status.merge_step_status()` | "合并一个 dict 而已" | `reports/117` P0-2：success 覆盖 rejected → 14 天对外假绿 |
| 门禁阈值 `max(50,1%)` / 1/3 占比 | "为什么不能全放行或全拦" | 全拦 = 26 只新股拖死全市场发布；全放行 = 系统性单位错乱无人拦（`reports/117`/`118`） |
| `field_units.py` + 前端 `screening-format.ts` 双份 | "前端不用管单位" | `reports/80` 簇 A/B/C：显示与筛选口径分叉 → 100 倍误差 |
| `DerivedSnapshotDomain` 注册表 + `_derived_columns_guard` | "又一个概念税" | `reports/133`：ROCE 六列被快照重发清空、静默变 NULL（增量路径仍有坑） |
| `cold_archive` 17 表 Parquet 视图 | "为什么不放回主库" | 19GB 主库继续膨胀、重建变慢（`reports/109`/`123`） |
| `cli/protocol.py` 的 plan→confirm 机制 | "单人工具要什么审批令牌" | `backup restore` / 冷库归档等**不可逆**操作一条命令就能执行 |
| `dividend_yield` 废弃列 + `DEPRECATED_SCALE=100` shim | "直接删列更干净" | `reports/124`：旧筛选草稿静默变成"全市场命中"（差 100 倍） |
| `scripts/legacy_dangerous/` | "隔离目录用不上了" | `test_maintenance_scripts_safety.py` 把它当**固定 fixture**（存在性 + 内容双重断言），删了 2 条门禁直接红（`reports/137` §3.1） |
| `app/web/static/index.html`（保留跟踪） | "构建产物不该进 git" | 它让 **fresh clone 立刻可服务 SPA 根路径**；`.gitignore` 有意只忽略 `assets/`。wheel 测试要求的是"构建后产物"，不能拿它当"必须跟踪"的唯一理由（`reports/137` §3.2） |
| `scripts/cold_archive_split.py`（1,333 行） | "单次提交、命名像一次性迁移脚本" | 9 个测试 `_load_module()` 直接加载它，`cold_archive_guard.py` 的恢复指引也指向它；删了 **19GB 主库的冷库 17 视图无法重建**，且 pytest 报 `FileNotFoundError` 而非可读失败（`reports/140` §4.2） |
| `app/resources/config/default.yaml` + `sync_packaged_config.py` | "两份配置明显重复，删一份" | 它是 wheel/安装版的**打包兜底**（`config.py:84` 用 `importlib.resources` 读）；删了源码跑正常、**发布即事故**（曾漂移到 93 行、缺 51 个 `update.*` 键、把 DuckDB 上限砍到 2GB，`reports/135`）。**正解是改打包映射同一份文件，不是删** —— 见 `reports/140` §5 `[F2]` |
| 国内源适配器的代理路由（`trust_env`） | "国内源就该直连" | 改成 `trust_env=False` 会真实改变路由，且失败**静默返回空结果**，离线测试覆盖不到；必须单独做真机探针验证（`reports/137` §3.3） |

## 工作区边界

- `data/` — 正式数据库（**只读**！写操作必须经 CLI/维护脚本 + 单写者串行）；`docs/evidence/` — 证据只增不改；`.planning/` — 会话私有工作区（**gitignore**，结论必须回写 `docs/`）

## 规则维护（新增 / 合并 / 降级）

- **新增**：只允许追加到本文件对应小节，格式见 §0；一次会话最多新增 2 条（防规则通胀）。
- **合并**：新教训若与既有规则同源，改写既有规则的 bullet，**不新增编号**
  （例：`reports/138` 的"不采信 rowcount"、`reports/140` 的"硬数字只能引用不能手抄"都折叠进 R2）。
- **降级**：两个复盘周期（约 2 个月）内既没再触发、也没有门禁引用的规则，正文压成一行索引
  「W<n>：一句话 → 见 reports/NNN」，细节移回对应 `docs/reports/NNN`。
- **门禁**：`scripts/check_rework_guards.py` 一条命令跑 RG1–RG10。**RG5** 查 AGENTS.md ≤300 行、
  W/R 编号唯一且每块含 `规则`+`为什么`、`docs/**` 下不得出现新的 lesson/规则 文档、被引用编号必须已定义。
