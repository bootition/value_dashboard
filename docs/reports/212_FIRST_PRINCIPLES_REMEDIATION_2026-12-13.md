---
title: 第一性原理修复与有界验收闭环（报告 212）
status: approved
category: reports
created: 2026-12-16
last-reviewed: 2026-12-18
supersedes: reports/211_REWORK_COGNITIVE_AND_ARCHITECTURE_AUDIT_2026-12-13.md
---

# 第一性原理修复与有界验收闭环

> 本报告是 211 §6 未闭环项的修复与有界验收记录，不是“所有缺陷已消灭”的声明。每个责任域先由实现者落盘，再交独立 reviewer 复现；缺陷回修后重新送审，REJECT→修复→独立 ACCEPT 的过程全部保留。最终机器事实、原始日志路径、源码提交与哈希见 `docs/evidence/evidence-first-principles-remediation-2026-12-18-recheck.json`；本文不手抄可由证据复算的计数。

## 0. 一页结论

211 指出的主要未闭环项已在明确范围内修复并获独立验收：结果列存取/恢复/再运行同源；Web 空库初始化与 CLI 共用排他锁且失败不缓存为就绪；维护脚本默认安全、显式确认、锁/备份/事务对应；进程终态与业务健康/值守事实分开；旧清理脚本 import-time 删除与扫描器盲区收口；StepProgressReporter 纵切与联合结构预算落地。

验收不是“跑绿就完”。报告保留全部独立 REJECT：包括只读 SQL 边界、SQL 静态证明器多轮动态 SQL/污点/helper 导入绕过、C7 清理扫描器多轮顶层 SQLite 写入绕过。最终验收所依赖的边界是**明确威胁模型**：静态扫描器是有界 AST 分析器，不是任意 Python/SQL 的完备安全判定；语义上无法枚举的形态以“明确残余”列出，不把它们说成已防注入。

本轮未执行生产 Web、真实浏览器 E2E、外部取数、部署或真实维护写正式库；正式数据库内容查询在严格约束下未被本验收使用（早期一次独立 reviewer 的只读事故已保留在 §6）。未完成事项、残余和过程偏差均在 §4–§8 列出。

## 1. 目标、真正闭环对象与边界

1. **结果列不是只在入口处转字符串。** `app/core/screening/engine.py::normalize_columns`、`app/web/api/screening.py::_normalized_result_columns` 与 `_prepare_run_rule_and_locks` 统一保存、读取、再运行及冻结指标锁；前端 `useScreeningColumns.ts` 与 ScreeningPage 的真实 POST、草稿、watchlist/CSV 消费者有对应行为回归。
2. **Web 初始化不把失败的初始化缓存为就绪。** `app/web/main.py::_merge_initialization_readiness` 复用数据库路径对应的排他更新，区分持有锁等待、初始化失败、另一写者完成后的实际状态；初始化不是只读动作，也不是 DDL-only，运行期硬约束见 KB D64。
3. **维护面把批准和锁证明分开。** 新增/强化 CLI 均有默认计划与真正绑定 argv 的显式批准；写路径要求 canonical confirm 与 `exclusive_update(已验证的 duckdb_path)`，再核 schema、备份、真实事务、调用点支配。`write_connection()` 不是入局即自动具备事务边界；deducted 目标、`fetch_batch`、`source_audit` 已在同一 `duck.transaction()` 并用中途故障验证回滚。
4. **更新进程完成不再等同业务健康。** 状态策略、事实驱动的 `app/core/update_health.py` 与 `app/web/api/data_status.py::_with_operational_health` 分开进程状态与业务追平/持续缺失；controller、持久事实和前端展示各有真实消费者。
5. **值守反馈必须被看见。** `update_health.py::read_watchdog_latest` 提供持久值守事实的 Web 消费入口，不再把 watchdog 留在控制台；前端保存/运行对象、按钮状态与说明使用同一响应式投影。
6. **结构简化只承认已完成的纵向切片。** `update_parts/step_progress.py::StepProgressReporter` 建立类型边界并接线到流；`update.py` 与巨型 updater 未消失，不能称为全仓去耦或认知成本问题已全部消失。

## 2. 按责任域的改动与独立验收

| 责任域 | 改动/提交 | 独立验收记录 |
|---|---|---|
| I1 结果列全链 | `7852b54`、`2f0f833`；engine/API/前端同源投影与锁身份测试 | `review-results-semantic-chain` ACCEPT；`review-save-shape-contract` 自身契约领域 ACCEPT；I1 的拒收→回修史见 `.planning/2026-12-13-first-principles-remediation/progress.md` |
| I2 初始化单写者 | `32cf704`；Web 初始化整段包入 `exclusive_update(duck.db_path)`，readiness 不再被后续缓存覆盖 | I2 独立验收记录（交付记录）；隔离锁冲突测试与 CLI 重入测试 |
| I4/I5 状态与健康 | `f75e91f`、`6a55b93`、`6d3543b`；终态单点、业务健康事实、持久化及前端展示 | I4/I5 独立验收记录（交付记录）；隔离健康事实与 Web overlay 回归 |
| I7 值守可见 | `61bf850`；watchdog 原子写持久报告、Web 读取并分级；runbook `service-watchdog.md` | I7 独立验收记录（交付记录）；隔离路径/坏 JSON/陈旧用例 |
| I6 认知成本纵切 | `c98e588`（新模块先入库）、`e7be76d`（consumer 接线与联合预算） | I6 只验收 `StepProgressReporter` 纵向职责与 joint structure budget；不宣称巨型 updater 已重构 |
| 冷库证明/范围 | `b27d103`、`9c0caae`、`6d1e736`；required/allowed/present 集合、file identity 与计划库存边界 | 冷库 scope 独立验收；hash 非密码学认证，非授权表不能被 pending 冒充 |
| CSMAR 有限放行 | `219f1c3`、`f74c9db`、`99ae559`、`0a79aba`、`4d7f3fa`；共享原子写 core、三入口、repository、废弃 FI_T7、时区/残留引用 | CSMAR 独立验收；只覆盖三导入脚本，不是全仓统一仓储 |
| 成交量修复 | `00e92b3`；三表同目标集、锁内候选、备份回读、提交前终检与回滚 | task-224/226/228/237/243/222 等独立验收（见最终证据 JSON 的 `independent_acceptances`） |
| watchlist 迁移测试 | `ab1ffc6`；不硬编码版本、合成库迁移与幂等验证 | 独立合成库验证（交付记录） |
| 清理脚本与 C7 扫描 | `_clean_overrides.py` 系列提交；最终 C7 复核对象 `61551b3` + 最终 SQL 证明器 `59b61f2` | task-32 C7 最终 ACCEPT（`.task32-cleanup-review/REVIEW_recheck_c7_7.md`）；task-261 最终 ACCEPT（`.task261-sql-recheck-review/SUMMARY_recheck12.md`） |
| SQL 主扫描器收口 | `f6f3571`、`914a284`、`446c8e8`，此后多轮收口至最终提交（见 §3） | task-261 十二轮独立复审最终 ACCEPT；task-204 最终写路径/别名验收；task-78 由 `global-final-v41-deepseek`（DeepSeek V4.1 Flash）独立终审：先 REJECT（D4 守卫属性写 fail-open；D7 外部 Query 边界待裁定），task-280 回修 `19cf08d` 后 V4.1 recheck 再 REJECT（同族容器/解包/for/with 别名 7 例）；第二轮容器族回修 `f06a87f`；V4.1 最终 recheck（14:04–14:20）**ACCEPT**（`.task78-final-review/REVIEW_task78_resolved.md`，附残余与 S1 限制）；11 个独立 ACCEPT（详 §3/§10） |
| S1 首跑暴露的过时测试/守卫 | `a0cade1`（5 个测试/守卫最小修正；不改产品逻辑）；首跑失败日志保留在 §4 | lead 定向复验原失败用例全转绿，第二次 S1 重跑；task-78 V4.1 独立终审覆盖 S1/证据一致性（先 REJECT D4；recheck 再 REJECT 容器族；第二轮 `f06a87f` 后 V4.1 最终 recheck ACCEPT，S1 仅旧树限制已披露） |

前端真实本地 Node 命令（lint/类型检查/单元与组件测试/生产构建）及 `frontend/dist` 与 tracked `index.html` 的 manifest 由 `review-ui-state198` 归档；这只是 jsdom/编译与静态交付一致，不是真实浏览器、线上服务或部署验收。

## 3. 维护脚本安全：从“证明域不可信”到最终有界证明器

维护脚本安全不是一次改完的：211 之后先有 readonly AST 边界与 sql-ast-soundness 的独立 REJECT，再有 task-72/77 的 fresh/cold/CSMAR/调用图反例、只读 Query adapter 误报与 main dispatch 回归。修复采用“告知真实结构事实，不接受名字/注释/同名 helper/静态 token”的方向；最终证明器对锁、确认、schema/backup/transaction 支配、canonical helper import-set、冷库 required/allowed/present、CSMAR 有限注册、SQL literal/结构、动态 SQL 的来源均设失败关闭条件。

### 3.1 SQL 证明器与 C7 的多轮 REJECT→回修→ACCEPT（全部保留）

- 早期：旧 scanner 有真实 finding/violation 与大量误报并存；task-72/77 与 sql-ast-soundness 均未给全量 ACCEPT。修复后建立证据/日志入口，不将中间绿当最终。
- C7 清理脚本专线：`_clean_overrides` 默认 dry-run、显式确认、锁→备份回读→按 id DELETE→回滚先独立通过；问题转到扫描器。C7 第 5 轮公开的多重顶层/动态 SQLite 写入反例（quoted dynamic、argparse、DB 元数据、helper shadow）逐轮修复。C7 第 6 轮（task-32）接受明确威胁模型与残余后 ACCEPT；此结论对 61551b3 冻结字节成立，其后只增扫描约束、不改 `_clean_overrides`。
- SQL 主证明器（task-261）：从第 5 轮起公开并修复了 helper 外部绝对 `sys.path`/`sys.modules`/importlib、import 别名/from-import/global、argparse/config/DB 元数据/容器/闭包/返回/**args/**kwargs/默认参数、模块级 quoted dynamic、顶层调用链、`*args` 与 concat、模块顶层回调、helper sys 别名/切片/下标/`__dict__`/runpy/builtins 反射、with/文件二级污点、match 捕获、lambda 默认参数、dict/list 下标赋值/直调/get/slice/unpack、helper 条件/or/walrus 与 tuple/dict path 别名等反例。每一轮 reviewer 有真实 probe 与隔离子进程运行时证据（只使用私有临时 DuckDB/SQLite，不访问正式库内容），作者按完整族修复后 lead 复验、提交、重新冻结、重送独立复审。
- 关键收敛决策：当“所有 argparse/config/manifest/DB 元数据/内部变量动态 SQL 都要求证明”会使数十个合法自然函数站点（清单见 `.task274-sql-repair6/remaining_after_exp3.txt`；涉及 x100/rebuild/cold_archive/backfill 等）全部判红并迫使大规模改写既有脚本时，lead 明确定义威胁模型：守卫对象是维护脚本误写/危险结构，不是恶意运维操作者的完整安全边界；Tier 1/2 强制边界之外列为 accepted residual，并在 212 和证据中逐项披露。该决策不是把已知强制边界反例放过：每一轮新发现的 Tier 1/2 漏检都继续回修，直到第 12 轮 reviewer 对 59b61f2 明确 ACCEPT。
- 最终 task-261 第 12 轮独立复审：重跑 natural、full safety、定向、ruff 及第 7–12 轮全部反例矩阵与运行时；确认 R7–R11 阻断全闭、R12 条件族收口，无违反已声明 Tier 1/2 的新 fail-open，才给 ACCEPT（附残余清单）。
- **task-78 V4.1 全局独立终审与 D4 回修（2026-12-18）**：deepseek-flash 候选审者连续 QUOTA 402 后，用户允许切换 DeepSeek 来源；`global-final-v41-deepseek`（llmgw/deepseek-v4.1-flash）在 HEAD `46fa6a9` 独立复跑 natural 101/61/0、full safety 576 passed、boundaries 14、cold_ddl_authorization 52 及 D1–D9 自写 probes，给 **REJECT**：D4 —— `_GuardAnalyzer` 在 `args.yes=True`/`args.yes=1`/`args.dry_run=False`/`setattr` 等 CLI namespace 属性写后仍以 mutate 前 guard 支配写（scan 0 violations/CLI exit0；隔离内存运行时 args.yes=False 仍 DELETE）；D7 —— 纯外部 `Query`/callable DML 为 0/0（既有测试明确 external boundary），待裁定。lead 裁定 D7 为明确残余。`sql-d4-implementer-v41` 由 task-280 对 guard 可观测的属性/别名/属性链/容器/解构/AugAssign/setattr/控制流内 mutation 全族 fail-closed 修复（`19cf08d`）；修后原 blocker 1 violation/CLI1，natural 101/61/0，full safety 709 passed，boundaries 14，task280 定向 133 passed，ruff clean；D7 与跨函数/闭包 helper 改写残余不宣称闭合。冻结后由同一 V4.1 审者 recheck（见 §10）。REJECT 报告 `.task78-final-review/REVIEW_task78.md` 保留，不隐藏。V4.1 recheck（13:13–13:30，`cf98d51`）确认原 D4 blocker 50 例全闭，但再次 REJECT：同族函数内 `holder=[args]; holder[0].yes=True`、dict/tuple 容器、`a=[args][0]`、解包、`for a in [args]`、`with nullcontext(args) as a` 共 7 例仍 0/0/CLI0（不是残余）；报告 `.task78-final-review/REVIEW_task78_recheck.md` 保留，lead 已重开第二轮容器别名族回修并提交 `f06a87f`（scanner +245/-12、tests +393/-0）：字面容器递归归属、解构逐元素、for/with/comprehension 绑定、unbound 容器 mutator 全族 fail-closed；7 例全部 CLI1；旧 50 例未放宽；natural 101/61/0、full safety 863 passed、scanner-importing 9 文件 1102 passed、boundaries 14、task280+281 定向 287；完整计数/日志见 `.task281-sql-repair13/SUMMARY_round2.md`。V4.1 最终 recheck（14:04–14:20，HEAD `0482b69`）独立复跑 natural、full safety、scanner-importing 9 文件、boundaries、task280+281 定向、ruff 与 7 例/12 bypass/扩展 31+27/旧 50 probes，给 **ACCEPT**（原 7 例全 red/CLI1；旧 50 例未放宽，仅 1 个已知保守过红；动态反射 0/0 属已披露残余）；报告 `.task78-final-review/REVIEW_task78_resolved.md`；task-78 已追加到 `accepted_reviews.json`（共 11 项）。

### 3.2 威胁模型：Tier 1、Tier 2 与 accepted residual

**强制拦截的 Tier 1**：helper import-set 完整性（允许的 canonical bootstrap 之外的外部/动态 `sys.path` mutation、`sys.modules`/`__dict__` 注入、`builtins.__import__`/importlib/runpy/exec/eval 等动态导入通道、shadow/多候选/hidden-exec）→ `<helper-integrity>`；模块级/import-time 的任何未证明动态 SQL fragment（含 quoted、DB 元数据、argparse、config、nested CTE/subquery）以及模块顶层（非 `if __name__`）可达未证明动态 SQL 函数的调用链 → `<dynamic>`。

**强制拦截的 Tier 2**：真正外部源 `sys.argv`、`os.environ`、`os.getenv`、`input()`（含 import 别名/from-import/属性/getattr、`builtins.input`）及其通过赋值、global/nonlocal、容器/属性 mutation、闭包、返回值、`**kwargs`、`*args`、默认参数、With 文件读取链、match 捕获、lambda 默认参数、条件/or/walrus/元组解包/下标/切片等简单传播形态驱动的函数内动态 SQL → `<dynamic>`。

**明确 accepted residual（不宣称防注入）**：
1. `if __name__ == "__main__"` main guard 或普通函数体内，由 argparse/config/manifest/DB 元数据/operator 输入驱动的动态 SQL（自然函数站点清单见 `.task274-sql-repair6/remaining_after_exp3.txt`；残例包括 `resid_fn_*`、fixtures main-guard、inline main argparse/dbmeta、`taint_argparse_fn_entry`）。
2. 通过高阶回调把显式外部值传入动态 SQL 的构造（`partial(run, sys.argv[1])()`、`map(run, sys.argv[1:])`、`sorted([...], key=run)` 等）。
3. 其它未枚举 C1 getattr 反射/深层反射/动态 import 通道（`globals()["run"]()`、动态 `getattr` 名、`object.__getattribute__`、descriptor、`helper object.__getattribute__` 取 path/modules 等）。
4. 类属性动态构建（非 class body 静态字面属性）、更复杂动态函数引用构造与函数返回容器/跨函数容器（例如 `def get(): return {"cb": run}; get()["cb"]`、更深嵌套返回容器、`lambda`/`def` 返回 `sys.path` 后的别名 mutation）。
5. 既有 C1/C4/C5/C7 边界：例如 C1 getattr，C4 外部 helper/方法/list.sort/random.shuffle/立即 lambda，C5 容器 tuple/importlib/exec，C7 main/extra INSERT、main DROP、restore_boundary；helper 合法改动须同步 `_TRUSTED_HELPER_SHA256` 重审。
6. **纯外部 `Query`/callable 适配器边界**：如 `def runner(query: Query): return query("DELETE FROM income_statement WHERE 1 = 1", [])` 或 `runner(query, user_sql)`，外部传入 callable 的实现不可见；既有测试把它固定为 explicit external boundary，扫描器保持 0 findings/0 violations，不伪造本地证明。本地可见 factory/调用链仍按本地 callable 规则判红（有本地 factory 时红）。该外部 adapter 内部 DML **不被本证明器覆盖**，是明确残余。
7. **跨函数/闭包/高阶 helper 改写 CLI namespace 不在 intraprocedural `_GuardAnalyzer` 可观测范围**：如 `force(args)` 内 `a.yes=True`、闭包 `force()` 内写 `args.yes=True`、`getattr(builtins,"setattr")(args,"yes",True)` 动态分派，实测仍 0/0；属既有 C1/C4 同族。D4 只保证函数内可观测的 CLI namespace/别名属性、字面容器/解构/for/with/comprehension/setattr/AugAssign/控制流内 mutation 使 guard 失效（第二轮 `f06a87f` 已补容器/解构/for/with 族），不宣称闭合跨函数/反射族；第三方/自定义函数向容器塞入 args（如 heapq.heappush/custom helper）同属跨函数 helper 残余。另：`if args.verbose: args.yes=True; return; if not args.yes: return; DELETE` 当前为**已知保守过红**（非泄漏；不是 clean，不在 docs/证据称其 clean）。

这些残余与自然扫描的 0 violations 一致：自然 61 findings 中没有 violations，不代表所有残余被防住；残余类在独立探针下仍有 0/0 并能在隔离运行时注入，证据与清单保留。对外不得引用本报告称“SQL 证明器可防任意动态 SQL 注入”。

### 3.3 其它关键维护修复与残余

- CSMAR 三导入脚本采用有限表注册、标识符拒绝、真实 CLI/调用点证明与共享原子写；不是把任意 SQL 模板或公共 literal API 全面放行。合法全量重载也是受控操作，须兼有备份、真实事务、确认及协调锁。
- Share-capital 数值不再直接引用计划长度；锁内候选、匹配、真实字段变化、完整修复与仍缺另一字段分别报告；revert 的更新后终态必须满足同一目标谓词，否则回滚及可见失败。
- `init_duckdb_schema` 可能规范化 NULL 上市标志，也会写 schema/archive 的迁移数据。它可能改变后续 SQL 的候选；目标表备份不能被描述成 schema 初始化的全量回滚。
- legacy `import_csmar.py` 仍有既存的 `INSERT ... SELECT *` 列数不匹配；隔离临时库中 balance_sheet 实测 BinderException 并回滚。本次只验证 dividends 的可完成正例，未改厂商数据语义，也不宣称默认全部导入源能成功。
- 默认安全是行为变更：若干维护 CLI 的旧缺省（write）改为 dry-run，`main()` 变为可注入 `argv`，`repair(duck, dry_run)` 被移除；不是无声兼容承诺。
- readonly/冷 DDL 证明是有界 file-local AST 证明，不是任意 Python 的完全安全判定。Unsupported 与 class-body callback 等未知不可证不可当安全；预算耗尽必须失败关闭。COPY 是文件产物，不是只读 SQL 事实。
- 自动攻击回归使用 AST 或隔离子进程；Python audit hook 不覆盖 DuckDB/SQLite native open；加倍端点、真实临时库读回与 canary 是有界行为证据，不冒充 native 文件访问的完备证明。

## 4. 已执行验证的层级

- **最终独立证据**：`docs/evidence/evidence-first-principles-remediation-2026-12-18-recheck.json`（机器生成；包含 source HEAD、S1 日志计数/哈希、readonly facts、前端直接 Node 测试摘要、independent_acceptances 与关键源码哈希）。本文只引用路径，不手抄可复算数字。
- **S1 全量回归**：仅由 lead 按 `scripts/s1-pytest.ps1 tests/regression` 包装器执行（在其他会话测试/服务空闲窗口启动），共两次真实运行；两次实际日志、计数、哈希、temp root 处理与失败历史写入最终证据 JSON（`s1` 与 `s1.first_failed_run`）。不得把过去的 focused、scanner 自测或 Reviewer 的 full safety 称作全量 S1。
- **S1 首跑未通过且保留**：首跑日志与 formal delta 原件在 `docs/evidence/evidence-s1/5e55054732ce4bdaa910842b6a0bec2f/`、`.task212-evidence/s1-final-wrapper.log` 与 `.task212-evidence/s1-first-run-app-fallback.log`。首跑暴露：1) `test_log_setup` 的 monkeypatch teardown 把已加载的 `pandas` 从 `sys.modules` 删除，后续 akshare/analyst_forecast 出现 `_pandas_datetime_CAPI` 缺失（全量顺序独有的跨文件污染）；2) `test_indicator_incremental_scope` 0.7 时间比值在小样本/共享主机下误报；3) snapshot_atomicity 与 source_result_contract 的测试前提停留于旧配置/零财报语义；4) 基线后新增 `test_sql_source_readonly.py` 的分类器 fixture 字面串被旧 schema 守卫误当可执行 `CREATE INDEX`；5) 首跑内测试相对 cwd 写出 `data/logs/app-fallback.log`，导致整棵 `data/` 指纹 FATAL，且运行根中的测试 junction 让 wrapper 清理安全拒绝。相关 5 个测试/守卫已最小修正（`a0cade1`）；临时根拆掉全部 junction/hardlink 后清理；第二次 S1 通过 `VD_LOG_DIR` 把测试日志引至 TEMP。首跑不是通过证据，也不以最终通过抹去它的失败细节。
- **S1 第二轮（pytest 全绿，wrapper 退出 97；如实保留）**：pytest 实际 exit 0；`pytest-summary.json` 记录 5369 passed / 3 skipped / 0 failed，`hash-evidence.json` 记录 `delta_detected=false`（`data/` 树前后一致），但 `s1-pytest.ps1` 退出 97：wrapper 的机器级 before/after Python PID 差集捕获到其他会话在 2026-12-18 04:15 新启的两枚 `app.cli.main backtest run ...` 进程（worktree `.agents/worktrees/audit-backtest-data-readiness`，非本 S1 测试子进程），并以 `S1 execution error: Process(es) survived into After capture: 267676,340196` 记录；测试内 junction 再次使 wrapper 清理安全拒绝（lead 核实链接目标均在根内后清理 junction/硬链接，日志保留在 `.task212-evidence/s1-final2-applogs/`）。最终证据 JSON 同时记录 `pytest_exit_code=0`、`wrapper_exit_code=97`、`formal_delta_detected=false`、`wrapper_errors` 与外部进程证据；因此可引用“S1 pytest 全绿、正式数据树未变化”，**不得**引用为“S1 wrapper 全绿/零退出”。造成 wrapper 非零的并发进程来自另一活跃会话，未伪改 wrapper 以取得绿灯。
- **S1 与 post-S1 提交的边界（recheck 要求披露）**：S1 两轮实际运行在 tested_head `1db8d2d`（含 `a0cade1` 测试修正）；其后 task-280（`19cf08d`、`f06a87f`）仅改 `verify_no_dangerous_maintenance.py` 与 safety tests，不改产品代码/helper/readonly 依赖。19cf08d/f06a87f 后的独立验证为 natural、full safety、scanner-importing regression、boundaries、task280+281 定向与 ruff（计数/日志见 `.task280-sql-repair12/`、`.task281-sql-repair13/` 与 recheck 报告），**未对 19cf08d 重跑 S1**；本报告不把旧 S1 说成最终树全量。若未来改动触及产品/非 scanner 面，须在最终 tested_head 重跑 S1。
- **SQL 独立复审**：task-261 第 12 轮在最终提交上复跑 natural、full safety 与定向测试，并重跑 R7–R12 的独立 probes 与隔离运行时；实际命令/计数见最终证据 JSON；见 `.task261-sql-recheck-review/SUMMARY_recheck12.md`。task-204 对写路径/备份/锁/别名边界的最终验收见 `.task204-final-sql-review/REVIEW_task204.md`；task-78 先由 deepseek-flash 候选审者因 QUOTA 402 未出 verdict；用户允许切换来源后由 `global-final-v41-deepseek`（deepseek-v4.1-flash）在 HEAD `46fa6a9` 独立终审并 **REJECT**（D4；D7 待裁定；报告 `.task78-final-review/REVIEW_task78.md`）；task-280 回修 `19cf08d` 后 V4.1 recheck **再 REJECT**（容器/解包/for/with 别名 7 例；`.task78-final-review/REVIEW_task78_recheck.md`）；第二轮回修中，task-78 仅在最终 ACCEPT 后追加到 accepted_reviews。
- **C7 独立复核**：task-32 第 7 轮复跑 fixtures_c7_5/6/7/8 与旧轮、`_clean_overrides` 干净对照、boundary 与 focused；`REVIEW_recheck_c7_7.md` 记录 ACCEPT 与残余。
- **readonly 独立审查与当前纯 AST 复核**：历史全量 readonly 证据保存在 `.task177-review/full_readonly.log`；当前审计基于 current-readonly-facts（stable）和源码 AST，关键依赖仅在与候选同指纹时才能复用。最终证据标明 `not_a_current_s1_run` 与依赖变更清单。
- **前端**：真实本地 module 命令运行 lint、test 类型检查、Node 单元测试、组件测试与生产构建；static 与 `frontend/dist` 完整 manifest 及 bundle 内容由 `review-ui-state198` 归档。只证明 jsdom/编译与静态交付一致，不是真实浏览器、线上服务或部署验收。
- **canonical checkout `.venv` 可移植性**：隔离用例保留运行时并切断源码/editable fallback，证明当前 worktree 的 junction 不是通过判据的必要条件。
- **磁盘卫生**：见 §7 的独立证据 `docs/evidence/evidence-disk-hygiene-2026-12-16.json`。

## 5. 验证对象与提交纪律

- 最终提交在 `fix-first-principles-remediation` 分支 worktree 内；所有 lead 提交按显式路径，不泛 add/commit-a，不 restore 他人改动；提交前 `git diff --cached --check`，通过 RG1–RG10 pre-commit 与按变更集 ruff。
- 独立 reviewers 只写自己的私有证据目录；最终 review 前的冻结期间实现者不修改 tracked 文件，前后 hash 一致。一轮中 reviewer 曾观察到评审期间工作树被 lead 派生下一轮回修并发修改，该轮报告明确记为不可据此 ACCEPT；之后改为冻结→复审→裁定后再修，避免重叠。
- 不将实现者绿色自测当最终验收；关键域的最终意见来自未参与实现的 DeepSeek 独立 reviewer（task-261/task-32/task-204 与 task-78 V4.1 Flash 最终 ACCEPT）。
- `git fetch` 后确认远程无冲突，再 `git push -u origin fix-first-principles-remediation`，并以 `git ls-remote origin` 校验远端提交；推送失败会如实报告而不冒充已推送。

## 6. 过程误差必须保留

- 早期不被接受的正式库只读 query 事故：一名 reviewer 违反“正式数据库禁止内容访问（含 SELECT）”的严格约定；未报告数据修改。本验收不声称全程零正式库读取，不把其精确数据行数当本验收依据。
- 早期错误 WORK 指向造成 schema 修复意外写入后的恢复，以及把整段 regression 误启后中途停止；它们不是本报告认可的正式库验证或 S1。
- 本轮 `pnpm run` 曾实际触发依赖迁移与下载，违反禁安装约束；那次验证被拒绝作证据，并删除新生成的 PNPM lock。随后一组 `Run-Step` 包装被静态产物核对证明没有完成声称的构建验收；最终只保留逐条真实本地 Node 命令的 stdout、退出码与产物一致性。
- 未操作主工作树用户已有的静态 `index.html` 修改；本会话只在本 worktree 写入。
- lead 在一次 ruff 复验中发现实现者声称 clean 但 `SIM114` 仍在，遂要求只修该风格并重冻结、重跑全量；没有把旧 hash 的通过当最终通过。
- 所有 reviewer REJECT 报告与证据保留在各自私有目录，不在报告正文隐去；最终裁定为接受的部分只在其明确声明残余与已复验状态下成立。

## 7. 磁盘卫生补充（用户选项：“先清测试残留”）

用户指定清理的是清理报告列出的旧测试根残留；实际 cleaned 项都来自已核实的测试残留，未删除正式库、备份、冷库、用户证据、活跃 worktree 或尚未获授权的副本。D:/C: 前后可用空间、释放字节、各产物分类与未决保留名单由独立生成的 `docs/evidence/evidence-disk-hygiene-2026-12-16.json` 与私有 `.task262-disk-audit/` 原始 JSON 支撑；正文不手抄释放数字。

保留/未决：`D:\vdspeed`、`D:\vdk2`、`C:\vdspeed`（名称以盘点 JSON 实测为准）、`.vd-rehearsal-star-volume`、17 个 `.planning/maintenance-backup-*`、冷归档、正式库/备份与 worktrees。正式数据主副本在主工作树 `data/`（本 worktree 的 `data/` 只有 `.locks`）；`D:\d` 中的 `valuedashboard.duckdb` 与正式库同为硬链接（links=2），不是独立备份；三处冷归档均保留。所有“未授权删除”的项没有执行，不在报告里冒充已清理。

目录清理工具（`temp_hygiene.py`/`scoped_pytest.py`/private tests）经多轮独立复审最终 ACCEPT；已知残余：空移动目录 final-rmdir/aftercheck 语义、旧 Windows 无 FileDispositionInfoEx 时只读多硬链接 fail-closed、POSIX 未实跑。测试临时根清理入口与 from-source 清理不依赖正式数据库内容访问。

## 8. 显式限制与不适用范围

- I6 只是 progress 纵向切片；CSMAR 共享仅限三导入脚本；`update.py`/巨型 updater 仍存在，不能宣称全工程认知成本完成。
- SQL 分析仅覆盖声明的 AST 结构/有界数据与调用来源；未知形态应 violation 或明确列为残余，不是任意 Python/SQL parser，不等于形式化安全证明。接受残余后可出现的 0/0 注入构造见 §3.2；自然 0 violations 不能外推为“不存在可注入动态 SQL”。
- 冷库 hash 与 volume plan 不是密码学认证；不保证联合伪造和 TOCTOU 全被挡；pending 库存项不能作为 DDL 合法表。
- 未做生产 Web、真实浏览器 E2E、外部取数、部署、真实维护写正式库。SQL/维护验证只在隔离 temp DB、内存 DuckDB、mock/recording spy 或真实子进程临时库内进行。
- 不宣称所有低风险既有问题（历史脏 JSON、旧 CLI malformed JSON 等）一次消灭；不擅改历史 rule JSON/锁成貌似正确值。
- 数据语义边界：自动/人工 update、厂商数据内容、全部财务域业务健康未纳入全覆盖；本报告只承认已列测试与有界行为证据。

## 9. 机器证据与复现

- 最终机器证据：`docs/evidence/evidence-first-principles-remediation-2026-12-18-recheck.json`（首次失败保留旧文件，不覆盖；由 `.task212-evidence/build_final_evidence.py --s1-log ... --output ...` 生成；输入缺失或哈希不一致即失败关闭）。旧 `docs/evidence/evidence-first-principles-remediation-2026-12-13.json` 保持未改（证据只增不改）；本轮 D4 修复后的最终证据为新文件 `...-2026-12-18-recheck.json`，记录完整 REJECT→回修→ACCEPT 史。
- 磁盘卫生证据：`docs/evidence/evidence-disk-hygiene-2026-12-16.json`。
- 独立验收索引：最终证据 JSON `independent_acceptances`（每项含 `task_id`、`scope`、`verdict`、`report_path`、`source_commit`、`report_sha256`）。
- 最终独立 SQL 复审：`.task261-sql-recheck-review/SUMMARY_recheck12.md`；C7：`.task32-cleanup-review/REVIEW_recheck_c7_7.md`；task-204：`.task204-final-sql-review/REVIEW_task204.md`；task-78：V4.1 独立 REJECT `.task78-final-review/REVIEW_task78.md`、recheck REJECT `.task78-final-review/REVIEW_task78_recheck.md`、最终 **ACCEPT** `.task78-final-review/REVIEW_task78_resolved.md`（及 `.task78-final-review/PLAN.md`）；task-280 两轮回修 `19cf08d`/`f06a87f` 经最终 recheck ACCEPT（附残余与 S1 限制）。
- 私有原始证据目录（不随 Git 发布，供本机追溯）：`.task177-review/`、`.task179-review/`、`.task182-cli/`、`.task261-sql-recheck-review/`、`.task32-cleanup-review/`、`.task262-disk-audit/`、`.task274-*` 至 `.task279-*` 等。

## 10. 独立终审与回修历史（task-78 / D4 / D7）

- **QUOTA 402 阶段**：阶段 1 只读 PLAN/哈希由 `global-final-review-deepseek` 落盘在 `.task78-final-review/PLAN.md` 与 `hashes-before.json`；三名候选审者（`global-final-review-deepseek`、`sql-recheck-deepseek`、`cleanup-script-review-deepseek`）在 2026-12-18 04:20–04:36 连续遇 deepseek-flash **QUOTA HTTP 402**，无 verdict/REVIEW。用户允许切换 DeepSeek 来源后终审继续。
- **V4.1 独立 REJECT（12:13–12:36）**：`global-final-v41-deepseek`（llmgw/deepseek-v4.1-flash）在 HEAD `46fa6a9` 独立复跑 natural 101/61/0、full safety 576 passed、boundaries 14、cold_ddl_authorization 52 及 D1–D9 自写 probes，给 **REJECT**：D4（CLI namespace 属性写后旧 guard 仍支配写；原 blocker 0 violations/CLI0）与 D7（纯外部 Query/callable DML 边界 0/0，待裁定）。报告与结构化证据保留：`.task78-final-review/REVIEW_task78.md`、`evidence_task78.json`。
- **回修（task-280，提交 `19cf08d`）**：`sql-d4-implementer-v41`（V4.1 Flash）修复 `_GuardAnalyzer`：CLI namespace 基/别名/属性链/容器视图跟踪；任何可观测的 CLI namespace 属性写、AugAssign、下标/解构/链式写、setattr/delattr/del、vars/__dict__/容器 mutator、for/while/try/with 内 mutation 及 namespace/标量 guard 参数重绑，均使当前路径守卫失效（fail-closed）；普通非 CLI 对象写与无 mutation 正常守卫不误红。原 blocker 由 1 finding/0 violations/has_guard=True/CLI0 → 1 findings/1 violations/guard=False/CLI1；natural 101/61/0；full safety **709 passed**（旧 576+新 133）；boundaries 14；task280 定向 133 passed；ruff clean。证据见 `.task280-sql-repair12/SUMMARY.md` 与 `final_hashes.txt`。
- **D7 明确残余**：lead 裁定保持既有外部 Query/callable 边界语义（非本地可见 factory 不伪造证明），不宣称防其 DML；并新增跨函数/闭包/高阶 helper 改写 CLI namespace、`getattr(builtins,"setattr")` 动态分派残余披露（§3.2 第 6–7 项）；不宣称闭合。
- **V4.1 recheck 首轮（13:13–13:30，REJECT）**：在 `cf98d51` 独立复跑 natural、full safety、9 个 scanner-importing regression、boundaries、task280 定向与 ruff（计数/日志见 `.task78-final-review/REVIEW_task78_recheck.md`）；原 D4 blocker 50 例闭合、controls clean。但再发现同族函数内 fail-open：`holder=[args]; holder[0].yes=True`、dict/tuple 字面容器、`a=[args][0]`、解包、`for a in [args]`、`with nullcontext(args) as a` 共 7 例仍 0/0/has_guard=True/CLI0，内存假连接实测 DELETE 执行；属 D4 承诺的函数内可观测范围，不是残余。报告 `.task78-final-review/REVIEW_task78_recheck.md` 保留。recheck 还要求：§4 写清 S1 只在 `1db8d2d`（未覆盖 19cf08d）；builder `source.note` 需更新（非“后续仅 docs/evidence”）；SUMMARY 一处“保守过红 control”口径改为已知保守过红。
- **第二轮回修（`f06a87f`）**：lead 重开 task-260，交同一 V4.1 实现者修字面容器根传播、RHS 解包、for iter/with context_expr/comprehension 绑定、unbound 容器 mutator 等全族（scanner +245/-12、tests +393/-0）并补回归；7 例全部 CLI1/guard=False；旧 50 例未放宽（1 例已知保守过红，非泄漏）；natural 101/61/0、full safety 863 passed、scanner-importing 9 文件 1102 passed、boundaries 14、task280+281 定向 287、ruff clean（日志/计数见 `.task281-sql-repair13/SUMMARY_round2.md`）。
- **V4.1 最终 recheck（14:04–14:20，ACCEPT；报告 `.task78-final-review/REVIEW_task78_resolved.md`）**：在 `0482b69`（代码 `f06a87f`）独立复跑 natural、full safety、scanner-importing 9 文件、boundaries、task280+281 定向、ruff；原 7 例容器/解包/for/with 全部 violation=1/guard=False/CLI1，12/12 bypass red；扩展 31/27 例（唯一 0/0 为已披露 getattr 动态反射残余）与旧 50 例（29red/12clean/1 已知保守过红/残余），未放宽旧控制。核对 pre-final-evidence-v2 的 source.note/post_s1_verification/§4 S1 边界与保守过红口径后给 **ACCEPT**（附 S1 未在 0482b69 重跑、残余第 1–7 项仍在等限制）。task-78 已加入 `accepted_reviews.json`（第 11 项）；新最终证据 `docs/evidence/evidence-first-principles-remediation-2026-12-18-recheck.json` 记录完整 REJECT→回修→ACCEPT 史并保留旧 `...-2026-12-13.json` 不变。

**结论**：在明确威胁模型和已披露残余下，211 §6 的全部责任域完成了实现、独立复审/验收、文档回写与 Git 交付；本报告不将残余或同理可证的未知形态包装成已证明安全。最终 S1 测试全绿且 formal data tree 无变化，但 wrapper 因另一活跃会话并发新启 Python 进程以 97 结束；该事实与首跑失败、全部 reviewer 拒收史一并保留，不称为 wrapper 全绿。额外 task-78 由 V4.1 独立终审两轮 **REJECT**：首轮 D4 非残余 fail-open、recheck 同族容器/解包/for/with 别名 fail-open；task-280 两轮全族回修（`19cf08d`、`f06a87f`）并经 natural/full safety 863/scanner-9 1102/task280+281 287/ruff 验证，D7、跨函数/闭包及保守过红口径已明确披露；V4.1 最终 recheck 于 2026-12-18 14:04–14:20 在 `0482b69`（代码 `f06a87f`）独立复跑后给 **ACCEPT**（附明确残余与 S1 仅 `1db8d2d` 的 bounded 披露；见 `.task78-final-review/REVIEW_task78_resolved.md` 与最终证据 JSON）；S1 未在最终 scanner 树重跑这一限制已写入 §4/证据，不把旧 S1 说成全最终树验证。
