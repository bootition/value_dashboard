---
title: 代码地图（CODE MAP）—— 想改 X 就读 Y
status: approved
category: reference
created: 2026-11-17
last-reviewed: 2026-12-18
---

# 代码地图

> **这份文件的唯一目的**：把"按入口读整棵静态依赖树"压缩成
> "按任务读 3–5 个文件"。配套数字与判断依据见 `reports/134`。
>
> 读法：**先看 §1 的 30 行心智模型，再从 §3 的表里找你今天要改的东西。**
> §4/§5 在你"看见一个词但不确定它什么意思"的时候查。

---

## 1. 心智模型（60 秒）

```
                      ┌───────────────────────── config/default.yaml（配置单一来源）
                      │
外部数据源 ──▶ adapters/（源适配器 + AdapterManager）
                      │        · 每个适配器只负责"取数 + 分类错误 error_kind"
                      ▼
              ┌───────────────┐         ┌────────────────────┐
              │ init.py       │ 首次全量 │ storage/           │  DuckDB（正式库 data/）
              │ backfill.py   │ 补历史   │  duckdb_store      │  SQLite（状态/锁/重试/日志）
              │ update.py     │ 日常增量 │  schema.py         │
              └───────────────┘         └────────────────────┘
                      │                          │
                      ▼                          ▼
              indicators/（calculator 算指标；extended 算扩展；roce 算 ROCE）
                      │
                      ▼
              quality/（asset_health 体检规则）+ data_quality.py（门禁/告警码/可信判定）
                      │
                      ▼
              web/api/*.py  ──▶  frontend/src/（Vue3）──▶ app/web/static/（构建产物，勿手改）
```

三条不变量，先记住它们比读代码有用：

1. **写库只有一个写者**：任何写 `data/` 的路径都必须拿 `storage/update_lock.py` 的排他锁；
   测试必须用 `app/core/storage/path_policy.py` 的隔离路径（`scripts/s1-pytest.ps1` 已封装）。
2. **状态必须由事实派生**：步骤/作业状态只经 `job_status.merge_step_status()`；`rejected` 吸收一切。
3. **派生列必须先登记**：不在 `indicators/calculator.py` staging 里的快照列，登记到
   `derived_snapshot_domains()`，否则发布时会被清空（`reports/133` R3）。

---

## 2. 三条主线（每条只看这几个文件就够）

### 2.1 日常自动更新（最常改）

| 顺序 | 文件 | 看什么 |
|---|---|---|
| 1 | `app/core/update_parts/flow.py` | **主流程实现在这里**；先看 `run_incremental_update_flow` 的 `report_step(...)` 序列。`update.py` 仍保留 `IncrementalUpdater` 与兼容/未迁移职责，入口的 `_run_incremental_update_flow` 只是委托 |
| 2 | `app/core/adapters/manager.py` | 多源回退、熔断、错误分类 |
| 3 | `app/core/job_status.py` | 状态怎么归并；新状态还要核 controller 日志、前端文案与持久化 |
| 4 | `app/core/update_steps.py` | **`STEP_ORDER` 是可读步骤清单的唯一来源**（实现顺序由结构测试核对）（每步带 `label`）；`auto_update.py` 的 `STEP_LABELS` 由它派生，不要再手写第二份 |
| 5 | `app/core/update_parts/step_progress.py` | **step 进度/回调/持久摘要的单一归属（报告212 的 I6 纵向切片）**；`flow.py` 只调用 `StepProgressReporter`。这只是进度职责切片，不代表 `update.py` 或巨型 updater 已重构 |

> 反直觉：`auto_update.py` 只负责**调度与子进程生命周期**，不负责更新内容；内容全在 `update.py`。

### 2.2 指标与筛选

| 顺序 | 文件 | 看什么 |
|---|---|---|
| 1 | `app/core/indicators/calculator.py` | 指标定义 + 快照发布（`_publish_snapshot*`、`_derived_columns_guard`） |
| 2 | `app/core/screening/engine.py` | `SNAPSHOT_COLUMNS` / `EXTENDED_COLUMNS`（**字段白名单的唯一来源**）+ DSL 执行 |
| 3 | `app/core/screening/field_units.py` | 单位口径（pct / percent / ratio），加字段必须在这登记 |
| 4 | `app/core/dsl/` | 表达式 DSL（parser/codegen/validator/engine），只在写自定义指标时需要 |

### 2.3 数据可信与展示

| 顺序 | 文件 | 看什么 |
|---|---|---|
| 1 | `app/core/data_quality.py` | 告警码 → `indicator_trust()` → 遮蔽哪些字段；发布门禁阈值 |
| 2 | `app/core/quality/asset_health.py` | 14 条体检规则 + `severity(block/disclose/inventory)` + `tier(cheap/expensive)` |
| 3 | `app/core/quality/null_reasons.py` | NULL 的 6 种含义（**先看这个再看 null_reason_sweeper**） |
| 4 | `app/web/api/stock_detail.py` | 详情页如何应用遮蔽、如何拼历史 |

---

## 3. 「我要改 X」索引

| 我要改… | 从这里进 | 联动改（容易漏） |
|---|---|---|
| 加一个指标（比率类） | `docs/skills/composite-indicator/SKILL.md` → `indicators/calculator.py` | `screening/engine.py`(白名单) `screening/field_units.py`(单位) `storage/schema.py`(列) `frontend/src/utils/screening-format.ts`(单位/标签) `derived_snapshot_domains()`(若外部算) |
| 加一个数据源 | `core/adapters/<name>_adapter.py` + `config/default.yaml` 的井号链 | `adapters/manager.py`(错误分类) `schema.py`(源名 Literal) `tests/regression/test_adapter_configuration.py` |
| 改更新顺序/加一步 | `update_parts/flow.py::run_incremental_update_flow`（`report_step` 序列）与 `update_steps.py::STEP_ORDER` | `job_status.merge_step_status()` 的归并、前端数据状态页字段 |
| 改发布门禁阈值 | `data_quality.py::gate_hard_block_threshold` | readiness (`web/main.py`)、`data_status.py`（必须同源） |
| 改体检规则 | `quality/asset_health.py`（规则表 + severity/tier） | `data_quality.py::_SNAPSHOT_BLOCKING_WARNINGS`、前端 `data-quality.ts` 的码表 |
| 改"空值为什么空" | `quality/null_reasons.py`（6 种）→ `null_reason_sweeper.py`（判定） | 前端 tooltip 文案表 |
| 改分红/除权 | `app/core/update.py::_refresh_market_actions` + `dividends` 写入路径 | 隔离区 `dividends_quarantine`、`asset_health` 的 `DIVIDEND_DATES_UNVERIFIED` |
| 改口径/单位 | `screening/field_units.py` | `frontend/src/utils/screening-format.ts`（RG3 门禁会拦） |
| 改 A+H 相关 | `core/ah_metrics.py`（算）+ `scripts/refresh_ah_market_snapshot.py`（落库） | `ah_market_snapshot` 表、`/api/stock/{code}/ah-metrics` |
| 改库结构 | `storage/schema.py`（DDL + `schema_migrations`） | `docs/STATUS.md` 的 schema 版本、`data_quality` 的 `SCHEMA_DDL_DRIFT` |
| 改前端页面 | `frontend/src/views/*.vue` + `frontend/src/types/*.ts` + `frontend/src/http.ts` | `npm run build` 会同步到 `app/web/static/`（`sync-static.mjs`），**不要手改 static/** |
| 加 CLI 命令 | `app/cli/main.py`（Typer 子 app） | 历史命令 snake/kebab 混用，**新增一律 kebab-case，旧名保留兼容** |
| 改筛选结果列/保存-载入-再运行 | `core/screening/engine.py::normalize_columns` + `web/api/screening.py::_normalized_result_columns` / `_prepare_run_rule_and_locks` | `frontend/src/composables/useScreeningColumns.ts`、`ScreeningPage.vue` 的存取/重跑；参数和冻结指标锁须共用规范化结果，不可仅转换列表中的字符串 |
| 改后台终态、业务健康或值守反馈 | `core/job_status.py` + `core/update_parts/step_progress.py` + `core/update_health.py` | `update_parts/flow.py`、`web/main.py::_merge_initialization_readiness` 和 `web/api/data_status.py::_with_operational_health`；进程完成不等于业务追平，watchdog JSON 的持久出口由前端读取，不能停在日志 |
| 跑/修数据或改 SQL 证明 | `scripts/verify_no_dangerous_maintenance.py`，以及 `scripts/_sql_readonly_ast.py`、`scripts/_sql_ast_bindings.py`、`scripts/_sql_literal_ast.py`、`scripts/_maintenance_safety.py`（备份目的地与唯一备份 cohort）、`scripts/_cold_ddl_ast.py` | **不能假设默认 dry-run**。初始化和写连接均有独立数据影响；显式批准、已验证路径上的 `exclusive_update`、备份和真实 `store.transaction()` 分开证明。维护 COPY 目的地须走 `resolve_backup_destination/root` 与 `reserve_backup_cohort`，事实见 KB D64，不能只匹配 `.planning` 路径片段或把 resolve 目标重授权；只读恢复输入路径须与备份输出目的地分开处理。只读/冷 DDL 是有界 file-local AST 证明，未知或预算耗尽必须 Unsupported/拒绝，不把白名单当豁免。固定 `legacy_dangerous` fixture 仍禁止 import | `tests/regression/test_maintenance_scripts_safety.py`；`scripts/_clean_overrides.py` 已有默认只读与受控写入口，但固定负例目录不得拿来试执行 |
| 清测试临时目录/磁盘残留 | `scripts/temp_hygiene.py`（默认 dry-run；owner/active PID/链接/身份边界） + `scripts/scoped_pytest.py`（运行根 finally 严格清理） + S1 包装器开跑前回收 | **禁止手搓 `mktemp`/`--basetemp` 留根**；不得按前缀泛删 `D:\` 测试目录、数据库副本/彩排目录、冷归档、`.planning` 或 worktrees。2026-12-16 的已批准低风险清理与保留项见 `docs/evidence/evidence-disk-hygiene-2026-12-16.json`；未获用户确认的高风险副本不动。 |
| **删任何"看起来多余"的东西** | 本文件 §9 + `AGENTS.md` 不要删清单 | `reports/136` 已 historical；先核当前消费者、事故防线、runbook 和打包路径 |
| **加一个"全局隐藏某只股票"的机制**（黑名单/白名单/忽略名单） | `app/core/blacklist.py`（排除谓词的**唯一**生成点 `exclusion_condition()`） | 读侧出口清单见 `docs/runbooks/ops-knowledge-base.md` §20；单股端点写进 `stock_detail.py` 的 `_guarded_router`，否则结构性测试会红；**不要**停止抓取，理由见 KB U2 |
| **加一条「自动拉黑」规则 / 改浮动黑名单口径** | `app/core/floating_blacklist.py`（`PRESET_RULES` 与 `refresh()`） | 规则**禁写绝对日期**（用相对年限/滚动指标，否则第二年就失效），门禁在 `test_floating_blacklist_rules.py`；求值必须 `pool_excludes_floating=False`，否则自筛自；口径裁定见 KB §22 |
| **要同时开第二个会话 / 并行干活** | 先跑 `uv run --locked python scripts/session_preflight.py`（`AGENTS W4` 的执行器），再按 `docs/skills/multi-agent-safe-session/SKILL.md` 开工 | 工作树 `git worktree`、端口按 `web.port` 分、**全量 S1 只由主控串行跑**；提交禁 `git add -A`。事故全貌见 `reports/144`，机器级硬事实见 KB §21 |

---

## 4. 七本词汇表（同一个词在不同地方含义不同，这是本项目最大的沟通成本）

| 词汇 | 取值 | 定义在哪 | 用途 |
|---|---|---|---|
| **作业/步骤状态** | `rejected > failed/error > partial > success/ok/success_with_retries > skipped`；`up_to_date` 是良性终态 | `core/job_status.py` | 聚合、日志和前端展示都要核；`rejected` 吸收一切 |
| **适配器错误分类** | `none / legal_empty / per_symbol_data_error / source_unsupported / source_unavailable / deadline / truncated_ok` | `core/adapters/base.py::ErrorKind` | 决定是否计入熔断、是否重试 |
| **告警码** | `SNAPSHOT_STALE / LINEAGE_INVALID / MINIMUM_DATA_NOT_READY / ...`（26 个） | `core/data_quality.py` | 进 `warning_codes`，决定是否遮蔽整站/字段 |
| **体检严重度** | `block / disclose / inventory` | `quality/asset_health.py` | 只有 block 进 `warning_codes` / 退出码 |
| **体检成本档** | `cheap / expensive` | `quality/asset_health.py` | 每轮跑 vs 只给 `vd data doctor` |
| **空值原因** | `SOURCE_EMPTY / NOT_APPLICABLE / INVALID_DENOMINATOR / NOT_DISPATCHED / MASKED_UNTRUSTED / NOT_COMPUTED` | `quality/null_reasons.py::NullReason` | 解释"为什么这个格子是空的" |
| **可信/遮蔽** | `untrusted_all`（整站）/ `masked_fields`（字段级） | `data_quality.py::indicator_trust()` | 决定 API 返回 null 还是数值 |

> 一句话区分：**`partial` 是"这轮没全成功"，`disclose` 是"问题存在但不遮数字"，
> `MASKED_UNTRUSTED` 是"这个格子本来有值，但被判为不可信所以不显示"。**

---

## 5. 六组"同名不同物"（新人最容易踩）

| 现象 | 事实 |
|---|---|
| `data_quality.py` vs `quality/` | 前者是**门禁/告警/可信判定**；后者是**体检规则 + 空值原因 + 归档核验**。两者不是父子关系，是不同语义域；不要为消歧强行合并 |
| `masked_fields_for_codes()` vs `masked_indicator_fields()` | 曾**同一个函数两个名字**（别名）。2026-11-17 已删除别名（`reports/137`），现在只有 `masked_fields_for_codes()` 一个公开入口，由 `test_trust_gate_single_entry.py` 守护 |
| `app/core/pdf/` | `reports/123` 说"PDF 方案已删除"——删的是**分红除权日 PDF 解析链**；`pdf/manager.py` 是**公告 PDF 下载/归档**，仍然活着（CLI `vd data download_pdf`） |
| `scripts/` vs `app/core/` 里的同名能力 | 很多维护脚本直接连库，承载"一次性/维护"逻辑。财务 UPSERT 已有部分复用，但 backfill、价格维护和增量仍有独立写入链；没有统一仓储层 |
| SQL 扫描器 0 violations vs 安全 | 它是**有界 AST 证明器**，不是任意 Python/SQL 安全判定；自然 0 violations 只对声明结构与已登记残余之外成立。Tier1/2 强制边界、明确残余与 211→212 的 REJECT→回修史见 `reports/212` §3；不得引用为“已防任意动态 SQL 注入” |
| `update.py` vs `init.py` vs `backfill.py` | 三个都能写行情/财务：`init`=首次全量、`backfill`=补历史缺口、`update`=日常增量。**同一个数据可能有三条写入路径**，改口径要三处一起看 |
| `domain` | 至少三种用法：①数据域（treasury/business）②DSL 字段域（`balance.`/`income.`）③空值原因域（`snapshot`/`ext`）。看上下文判断 |

---

## 6. 运行时 vs 维护面（决定你"要不要读"）

当前静态闭包以 `scripts/onboarding_metrics.py --json` / 最新证据为准。下面区分运行时与维护面，不沿用过时数量：

- `quality/null_reason_sweeper.py` 由 `scripts/classify_null_reasons.py` 写、Web 读；**已裁决不迁出**。
- `ah_metrics.py` 等维护面实现按实际调用链阅读；静态 import 闭包不等于数据生产—消费全链。
  - `csmar_formulas.py` 已迁至测试支持面，不要重复迁。

> 新人第一周**不要读维护面**。等你要跑数据修复时再按 §3 最后一行进。

---

## 7. 读法（1 天 / 3 天 / 1 周）

**第 1 天（4 小时，只求能改一个 bug）**
1. `AGENTS.md`（6 千字，规则与红线）
2. 本文件 §1–§3
3. `core/job_status.py` + `core/update_parts/flow.py::run_incremental_update_flow` 的 `report_step(...)` 序列
4. 跑一次 `scripts/s1-pytest.ps1 tests/regression`（了解门禁长什么样）

**第 2–3 天（建立"为什么这么多门禁"的直觉）**
5. `docs/reports/133`（7 类返工根因）+ `docs/reports/117`/`118`（一次真实事故的完整链条）
6. `core/data_quality.py` 的 `indicator_trust()` 与 `gate_hard_block_threshold()`
7. `quality/asset_health.py` 的 severity/tier 注释块（不用读 14 条规则实现）

**第 1 周（按任务深入）**
8. `screening/engine.py` + `dsl/`（如果要做指标/筛选）
9. `codegraph`/import 图：`uv run python scripts/onboarding_metrics.py --compare <baseline>`；当前复核入口为 `reports/212`，旧数字只看历史基线
10. **门禁**：`scripts/check_rework_guards.py`（一条命令跑 RG1–RG10）——代码语义与仓库完整性两组
    （编号唯一 / supersede 闭环 / 真相源不引用作废结论 / 测试资产必须入库）；仓库完整性部分在 `scripts/repo_integrity_guards.py`，带基线棘轮 `docs/evidence/repo-integrity-baseline.json`
11. **提交钩子**：`.githooks/pre-commit`（已装，`core.hooksPath=.githooks`）提交时自动跑上面门禁 + 对暂存快照的 ruff
12. **写硬数字前**：读 `docs/skills/hard-facts-registry/SKILL.md`（数字必须可复算、只引用不手抄，见 `AGENTS R2`）
13. 需要历史时再按 §3 查 `docs/reports/NNN`（先看 front-matter；旧 superseded 数字会漂移，别硬抄）；
    要找某个测试测什么，先看 `tests/regression/README.md` 的旧名→新名映射表

---

## 8. 读代码时反复会遇到的 5 个"为什么"

| 疑问 | 答案（一句话） |
|---|---|
| 为什么每个模块顶部都有 `reports/NNN`？ | 代码里大量 `reports/NNN` 引用：这些是**事故编号**，不是设计文档。行为看 docstring 第一段，编号只在追责/溯源时看 |
| 为什么有的函数 500 行不分拆？ | 多数是"事故修复时把 5 个分支塞进同一事务"的历史产物（`_update_prices_incremental` 501 行）。拆分方案见 `reports/134` §5 S1 |
| 为什么判空/判可信要跨 8 个文件？ | 可信判定只有 `indicator_trust()` 一个出口，但那 8 个文件都在**调用**它；改判据只改 `data_quality.py` |
| 为什么适配器/工具里有多个 `_to_float`？ | 公共转换已收口大部分；剩余 bool/NaN/Inf 语义不同，不能只按名称机械合并。日期转换也有 `str` 与 `date` 两类返回值 |
| 为什么测试文件叫 `test_fix20261112_*`？ | 以前按事故日期命名；2026-11-17 已全部改为按行为命名（`incident_named_tests` 25 → 0），旧名→新名映射见 `tests/regression/README.md`；新测试请按 `test_<域>_<行为>.py` 命名 |

---

## 9. 当前删除决策与后续简化

**先读 `AGENTS.md` 的不要删清单，再查 tests/scripts/spec/runbooks/打包消费者。**
`reports/136` 已 historical，只能追溯；本次复核见 `reports/212`（last-reviewed 2026-12-18）；`reports/211` 已 superseded、仅追溯。
**本次没有找到新的、已证明安全的现行文件删除项。**

- **已移除，勿重复派工**：`_domestic_direct`、预览页、旧公共遮蔽别名、运行时 CSMAR 裁定器及已删的一次性脚本。
- **当前有真实消费者**：`null_reason_sweeper`（已裁决不迁）、`screening_readiness_cache`（正确性职责）、
  `legacy_dangerous`、跟踪的 `app/web/static/index.html`、冷库维护脚本及 `populate_csrc_industry.py`。
- **配置是有意保留的生成物**：根配置为唯一来源，构建期同步包内兜底；不要用删副本代替打包验证。
- **同样不可按旧清单删除**：DSL、health 的 severity/tier、NULL 六义。
- **需要迁移，不宜直接删**：巨型 update 对象和长 flow/price 管线，按小垂直切片拆；schema 折叠先做真实旧库升级 fixture；
  质量域先抽无副作用的字段 catalog；同名日期/数字函数只合并语义相同的子集。
- 结构指标不能只看单文件行数，也要覆盖委托、owner 可达职责、长函数和联合主流程预算。
