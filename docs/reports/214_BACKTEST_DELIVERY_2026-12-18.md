---
title: 回测数据入库与长期回测交付（行业量化近似版）
status: approved
category: reports
created: 2026-12-18
last-reviewed: 2026-12-18
related: reports/211、reports/212、reports/213
---

# 回测数据入库与长期回测交付（行业量化近似版）

## 0. 结论先说（给用户的人话）

- **数据进正式库了**：正式库 `D:\Mr.Q\掌控经济\value-dashboard\data\valuedashboard.duckdb` 新增隔离的 `backtest` schema（11 张表 + dataset_manifest，共 **23,304,194 行** staging 数据：价格、证券、公司行动、退市结算、基准、股本、行业、多版本财务、年度补充）。旧库 89 个对象（70 表 + 19 视图）一个没动；写前做了整库备份（28.79 GiB，sha256 校验一致）；导入后可一键 `--verify-only` 复核。
- **回测能直接读正式库跑**：`backtest run --source db` 直接读 `backtest.*`（只读）；默认 staging 旧用法仍兼容。DB 与 staging 同数据（100 码子集）的 snapshot/readers 完全一致；正式库 full primary 已实跑成功（见 §4.1）。
- **用清洗后的财务口径重跑了主回测**：按参考文档的「只增不改、公告日≤模拟日」思路，采用 fail-safe「原报原值优先 + 隔离疑似错列/假重述」guard，并补掉 `later_revision`（period mismatch）残余漏洞；primary 2016–2024 九窗与 extended 2016–2025 十窗用最终 guard 从正式库重跑，结果与旧 run 的差异如实列在 §4。**旧 9/9、10/10 证书是 guard 前的历史，不再作为当前有效结论。**
- **5 年长期 A/B 分组回测（近似版）**：按参考文档「站在过去、只看当时公开数据、分 A/B 池、持有 5 年、比密度/lift/中位回报/暴雷率」的要求，新增 `longhold_5y` 定义并真实跑出 2016–2020 五个 cohort（约 5.13–5.15 自然年）；结果与局限见 §5。这是 exploratory（无 walk-forward 预注册），不称 alpha 或样本外；10 年持有、跨市场 OOS、消融未做。
- **行业历史数据 + 筛选**：`scripts/industry_screen.py` 可按目标年/指标阈值/行业名查询或筛选；artifact 覆盖 target 2018–2024 × 19 行业 × 16 指标 = 2,128 格（1,958 ok / 170 null，全部带原因不填 0），全部来自正式库 clean 数据重新计算。**这是研究用近似、非官方认证 PIT**：行业分类为最新标签回填（非逐期 as-of 成员），2024 年 taxonomy 切换，ROIC 有效覆盖偏低（详见 §6）。
- **一句话**：研究平台这条「正式库 → 回测 → 结果可复核」的近似闭环现在通了，行业量化也有可直接用的历史指标与筛选入口；但它**不是**官方认证 PIT 数据、**不是** alpha/前瞻 OOS，数据缺口与未做项全部如实列在 §6 / §10。

## 1. 需求来源、纠偏与目标

- 上一会话第一条用户消息的原意：读 `额外资料/‎Google Gemini.md`（两块内容：1) 筛选行业的量化方法；2) 数据库的构建与清洗），审查并升级项目，**目标是回测功能**；数据库要按文中要求处理财报回修等信息。
- 用户 2026-12-18 原话：「把数据爬下来入库，能够满足我回测的要求就行了。回测的要求怎么做？在上一个会话最开始的文档里也写了。不是说到一模一样，反正有个差不多、大概的功能就行，我们后面还可以再调。」
- 交付形态：用户选择 **CLI 闭环 + 可复核报告**。
- 上一轮为什么被叫停：把「行业量化筛选」扩成「行业历史面板 / P 面板 / L 面板 / CAPCO 官方结果列表认证 / PIT 行业标签认证 / 全市场官方 PDF 认证」，在 P0-1/P0-2/P0-5 与 review35–41 里无限深挖；**数据始终在 planning staging，没有进正式库，也没有用 clean 数据真正重跑回测**；用户对 CAPCO/P 面板/guard 原值等内部词完全陌生，也不认为「行业历史面板」是自己提的需求。
- 本轮纠偏（`PLAN.md` + goal）：先做「数据进正式库 → 回测跑出真实结果」端到端闭环，再做行业；差不多能用、可复核即可，不追认证完美；不购买、不编造、不冒充可信；不数据挖掘凑 alpha；每阶段独立复核。

## 2. D1：正式库隔离 `backtest` schema（已独立复核 PASS）

- 代码：`scripts/import_backtest_db.py`（新）；`tests/regression/test_backtest_db_import.py`（19 passed）；ruff 通过。
- 正式库位置：`D:\Mr.Q\掌控经济\value-dashboard\data\valuedashboard.duckdb`。
- 表（`backtest` schema）：与最新 staging `backtest-staging-supplemented-baostock-actions-sina6-terminals` 的 11 个 parquet 同名同列同类型；另加 `backtest.dataset_manifest`（13 行 key/value）：

| 表 | 行数 |
|---|---:|
| prices | 17,701,062 |
| financial | 4,936,061 |
| industry | 302,936 |
| shares | 245,483 |
| actions | 65,158 |
| benchmark_price | 22,677 |
| benchmark | 18,651 |
| securities | 6,289 |
| benchmark_proxy | 3,647 |
| annual_metric_supplement | 1,524 |
| terminals | 706 |
| **合计** | **23,304,194** |

- 写入方式：单写者、持 `exclusive_update` 写租约；先备份，再 `CREATE SCHEMA/TABLE` + CTAS；`CHECKPOINT`；`--verify-only` 独立复核（16 项 check 全 OK）；幂等（第二次 dry-run → skip）；`--replace` 只重建 `backtest` 内对象。
- **备份**：`data/backup_accept/valuedashboard.PRE-BACKTEST-20261218.duckdb`，30,917,275,648 bytes（28.79 GiB），sha256 `69411e0a577aa369c46dacd69901ed91f87851bee36997cb4e28f0dcb764f3af`；写前原库 sha 同值（单遍流式复制 + 回读校验）。回滚：关闭所有 DB 客户端后拷回该文件即可。保留登记见 `docs/runbooks/ops-knowledge-base.md` §67。
- **旧库未动**：main 89 个对象（70 表 + 19 视图）before/after 指纹 `e83b41fd21e5df2917ba60e3ec0ccb6925286da40c9eb7075326c381d9262ecf` 完全一致（missing=0/added=0/changed=0）；SQLite 未动（mtime 仍 2026-12-18 02:18:33）。
- 正式库大小：30,917,275,648 → 31,592,820,736 bytes（+675,545,088 = +0.63 GiB）；WAL 不存在。
- 导入耗时：总 94.15s（写事务 19.82s：prices CTAS 3.708s、financial 11.065s、industry 0.898s；备份复用校验 71.65s）；verify 0.87–1.02s。
- 证据：`.planning/2026-12-18-backtest-delivery/db-import/NOTES.md` 与 `evidence-summary.json`、`verify-result.json`、`backup-info.json`、`import-result.json`、`old-tables-before/after.json`、`content-crosscheck.json`；`docs/evidence/evidence-backtest-delivery-2026-12-18.json`。
- 独立复核（reviewer-data）：D1 **PASS**（独立只读重算行数/列/sha/内容指纹/旧 main 指纹/备份 sha/幂等/--replace/测试）。

## 3. D2：回测入口直接读正式库（已独立复核 PASS）

- 代码：
  - `app/core/backtest/db_source.py`（新）：`from_backtest_db(db_path, ...)` → `DbBacktestData(StagingData)`；`duckdb.connect(read_only=True)`，SQL 过滤/列裁剪；读 manifest 并校验 schema_version、11 表/必需列/行数；`source_manifest` 记录 `layout=backtest-duckdb`、`hash_verified=true` 且 `hash_verification_stage=import`（**不声称读时重算表哈希**）。
  - `app/core/backtest/runner.py`：新增 `run_definition_from_db`，与 staging 入口同参数/同 envelope。
  - `app/cli/backtest.py`：`--source staging|db`（默认 staging 兼容）+ `--db-path`（source=db 时默认 `<仓库根>/data/valuedashboard.duckdb`；本 worktree 无 data/，**需显式传正式库路径**）；`--staging-dir` 与 db 互斥；参数错误退出码 2。
  - `app/core/backtest/__init__.py` 导出；`staging.py` 两处最小 hook（annual supplement DataFrame/source；`cninfo_report_period_mismatch` 透传）。
- 测试：`tests/regression/test_backtest_db_source.py` 14 passed；既有 `test_backtest_cli_entry.py` + `test_backtest_annual_supplement.py` 9 passed；ruff 6 文件通过。
- 证据：`.planning/2026-12-18-backtest-delivery/engine-db/README.md`、`real_equivalence.json`、`smoke_summary.json`；独立 reviewer 探针 `reviews/probe_d2_equiv.py`。
- 等价性：100 码池两个窗口（2024-only / 2024–2025）DB vs 过滤同码 staging **snapshot_hash、snapshot_manifest、warnings、readers 完全相等**（2024：`68ec9a85…`；2024–2025：`f514147b…`）；5 码 guard 子集 `f371bec4…`；真实 DB 上 guard 逐值生效（如 000007 2018 op → 原报 −52,647,187.93；000513 2024 total_liab → 9,550,079,103.14；600518 2018 → 原报 1,358,770,601.52；000502 2019 total_assets → mismatch=False later_revision 246,871,600.36 保留为 revision）。
- 真实 DB subset smoke：100 码 2024 窗口 15.0s，run_id `bt-e62b85a85cd57e85`；2024–2025 窗口 17.1s，run_id `bt-d800da1f82988168`（small subset → INSUFFICIENT_SAMPLE/FAIL 属预期，不是研究结论）。
- 独立复核（reviewer-data）：D2 **PASS**（独立 hash/审计/CLI 错误路径/真实 DB guard 行为）。

## 4. D3：guard 清洗后重跑 primary / extended（final 数字见 §4.1 / §4.2）

### 4.0 guard 改动（口径）

- `contracts.py`：`FinancialObservation` 新增 `cninfo_report_period_mismatch: bool | None = None`（NaN/字符串归一）。
- `staging.py`：financial loader 传该列（缺列→None，fail-closed）。
- `fundamentals.py`：
  - 任意 `observation_kind` 的年末 `first_disclosure_status='later_revision'`：仅当 `cninfo_report_period_mismatch is False` 保留 revision 优先（T1）；True/None → `QUARANTINE_MISMATCH_RESTATEMENT`（回退 original/first；保留 quarantine 清单；C4 certified 可恢复）。
  - `annual_l_latest_allowed`（L）：`later_revision` 且 mismatch is False 允许（L 描述取最终已验证更正版）；True/None 排除。
  - `annual_quarantine_reason` 早于 annual/quarterly 分支且只作用年末（`_is_year_end_report`）；C4 早退不受 proxy 限制。
- 为什么补这个洞：staging 里 `later_revision` annual 34,909 行 = mismatch F 26,131 / **T 7,571** / NULL 1,207，quarterly 2,069 行；旧 run 的 revision=4,032 全部是 `later_revision` winners。补丁前 cutoff 模拟：primary 9 窗有 17,768 个 later_revision winners（全窗口），其中待隔离 **1,657 个 target+prev / 411 个 target-year**（annual NULL 898+T 378，quarterly NULL 92+T 289）；改值 6,442 / 缺失 7,284 / 同值 4,042。补丁后 target-year A/B revision 预期 ≈ 4,026−411 = **3,615**。
- 测试：`tests/regression/test_backtest_pit_financial_guard.py` **24 passed**；ruff 4 文件通过。
- 已知残余（披露，不阻塞）：`original_confirmed×correction/restated` 无 mismatch 门（当前 0 行）；quarterly `first_observed_later_comparative×first_observed`（年 0 行）/`cninfo_unverified×first_observed`（annual 15 行 fallback）；真重述（600518 型 `not_applicable_later_version×restatement`，mismatch=T）仍按 fail-safe 隔离保留、待 C4 认证账本恢复；**T1 未采用未认证真重述**；C4 loader 未接。
- 与参考文档的关系：文档场景一对真重述本应「公告日≤模拟日取最晚版本」；本轮 fail-safe 更保守（未认证重述不进 T1，原报优先）；已验证的 `mismatch=False` later_revision 真更正按文档保留。这是「差不多、可复核、不冒充可信」的近似口径。

### 4.1 final primary（2016–2024 九窗；`--source db` 正式库）

- 运行：22:14:00 起，22:32:36 落盘（18.6 min；峰值 WorkingSet 18.95GB；EXIT 0）。命令：`backtest run --source db --db-path D:\Mr.Q\掌控经济\value-dashboard\data\valuedashboard.duckdb --definition <primary walkforward 定义> --stock-codes known_codes_full.json --output .planning/.../runs/primary-guard-db.json`。stdout 保存 `runs/primary-guard-db.log`；run JSON `runs/primary-guard-db.json` + 摘要 `runs/primary-guard-db.summary.json`。
- run 身份：`run_id=bt-a6d230f50db6e4e8`；`snapshot_hash=f5b99d5b692f6348c6db40cd926ae9b738344e8f7c1cb157214676fcb571050c`；`result_hash=a6d230f50db6e4e8ea5cc310b94bcf5b322a282fb366b2b35fa3d47016dd6328`；`config_hash=e2d7b708…`（同旧 run 定义）。
- 数据源：stdout `data_source.kind=backtest_duckdb`、`layout=backtest-duckdb`、`db_path=正式库`、`schema=backtest`、`schema_version=backtest-schema-v1`、`imported_at=2026-12-18T13:45:09.887091+00:00`、`source_staging_name=sina6-terminals`、`hash_verified=true`（stage=import）。
- **verdict：CERTIFIED（9/9 窗口 CERTIFIED）；overall CERTIFIED；reason_codes=[]**。计数合计：A 1,947 / B 29,339 / U 74 / E 4,737（旧 54→baseline 59→final 74 U；A 1,953→1,947；B 29,353→29,339；E 不变）。
- 窗口明细（比例小数；positive_X/halved_B/delisted_B 如下表；A 组的 halved/delisted 精确值见 evidence）：

| formation | A | B | U | E | verdict | lift | density_A | density_B | median_A | median_B | positive_A | positive_B | halved_B | delisted_B |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 2016-05-03 | 115 | 2227 | 2 | 500 | CERTIFIED | 1.0860 | 0.4174 | 0.3826 | 0.0516 | 0.0541 | 0.6087 | 0.6111 | 0.0009 | 0.0013 |
| 2017-05-02 | 138 | 2403 | 2 | 663 | CERTIFIED | 2.6621 | 0.2609 | 0.0886 | -0.0566 | -0.2158 | 0.4493 | 0.1977 | 0.0287 | 0.0000 |
| 2018-05-02 | 166 | 2731 | 4 | 612 | CERTIFIED | 1.2868 | 0.3133 | 0.2392 | -0.0874 | -0.1214 | 0.3193 | 0.2432 | 0.0234 | 0.0007 |
| 2019-05-06 | 204 | 3147 | 2 | 257 | CERTIFIED | 1.5142 | 0.5490 | 0.3505 | 0.1459 | -0.0298 | 0.6422 | 0.4573 | 0.0064 | 0.0003 |
| 2020-05-06 | 225 | 3098 | 56 | 455 | CERTIFIED | 1.7081 | 0.3467 | 0.1925 | 0.1436 | 0.0194 | 0.6400 | 0.5300 | 0.0081 | 0.0010 |
| 2021-05-06 | 268 | 3293 | 4 | 725 | CERTIFIED | 0.5948 | 0.4701 | 0.8165 | -0.0925 | 0.1375 | 0.3731 | 0.7077 | 0.0046 | 0.0009 |
| 2022-05-05 | 314 | 3732 | 3 | 665 | CERTIFIED | 0.8327 | 0.6433 | 0.7835 | 0.1580 | 0.2249 | 0.7325 | 0.8618 | 0.0008 | 0.0016 |
| 2023-05-04 | 293 | 4189 | 0 | 491 | CERTIFIED | 1.2811 | 0.4198 | 0.3212 | -0.1465 | -0.1861 | 0.2662 | 0.1746 | 0.0186 | 0.0005 |
| 2024-05-06 | 224 | 4519 | 1 | 369 | CERTIFIED | 0.4839 | 0.2377 | 0.5037 | -0.0531 | 0.0993 | 0.3946 | 0.6778 | 0.0013 | 0.0013 |

> 注：表内比例均为小数（0.4174 = 41.74%）；`halved_B`/`delisted_B` 为 B 组；A 组同项及所有精确值见 `docs/evidence/evidence-backtest-delivery-2026-12-18.json`（`primary_final_guard.cohorts`）。

- 聚合（9 窗）：lift 中位 **1.281119**（=旧 1.2811189；baseline 1.279959）；AB 密度比中位 1.306827；A 密度中位 **0.417391**（旧 0.408696），B 密度中位 0.350493；A 中位回报中位 **−0.053098**（=旧），B 中位回报中位 0.019400；A 密度胜 B **6/9**，A 中位回报胜 B **5/9**。
- 样本内 6 窗：lift 中位 1.400495；A 密度中位 0.382029 vs B 0.294843；A 中位 −0.2516% vs B −0.5214%；密度胜 5/6、中位胜 4/6。
- **样本外 3 窗（2021/2022/2024，post-selection 结构划分，非前瞻预注册）：lift 中位 0.832679 < 1；A 密度 41.98% vs B 50.37%；A 中位 −5.31% vs B +9.93%；A 仅在 1/3 窗胜出 → 仍然反向，NO ALPHA。**
- annual source totals：original_annual **267,114** / revision **3,615** / later_comparative **28,349** / baostock_original_derived **4,447**。target-year revision 分窗 **755/571/514/469/394/524/372/9/7（合计 3,615）**，与 reviewer 的补丁前模拟预期（4,026−411）**逐窗一致**；audit 无 later_revision mismatch T/None 残余被选中（独立复核）。
- 审计要点：`lookahead_guard` 通过；`entry_policy`/`exit_policy` 等 opt-in 执行假设与旧 run 相同；`delisted_entries` 等见 evidence。U 74 中 2020 窗 56 个（历史已知缺口）；全部窗仍满足 max_u_ratio 5% 与每组成员不可证实比 ≤1%（否则不会 CERTIFIED）。
- 证据：`runs/primary-guard-db.json` + `.summary.json` + `.log`；`diff/diff_primary_old_vs_final.*`、`diff/diff_primary_baseline_vs_final.*`；`docs/evidence/evidence-backtest-delivery-2026-12-18.json`。

### 4.2 final extended（2016–2025 十窗；`--source db` 正式库）

- 运行：22:32:41 起，22:52:05 落盘（19.4 min；峰值 WorkingSet 19.0GB；EXIT 0）。命令同 primary，改用 extended 定义与 `runs/extended-guard-db.json`；stdout 存 `runs/extended-guard-db.log`，数据源同为 `backtest-duckdb` / 正式库 / `backtest-schema-v1` / `imported_at=2026-12-18T13:45:09.887091+00:00` / `hash_verified=true`（stage=import）。
- run 身份：`run_id=bt-76a83db3c2c8f1e0`；`snapshot_hash=21e65fa5b4334c909f7c1a3a2df7a9642e53823adc13ffa2afdef3fafe011fd9`；`result_hash=76a83db3c2c8f1e0345f2743232d9ddbc9d1c2c9f8d370ff7388ccadff199d2e`；`config_hash=3ef5159e…`。
- **verdict：CERTIFIED（10/10 窗口 CERTIFIED）；overall CERTIFIED；reason_codes=[]**。计数合计：A 2,121 / B 33,953 / U 132 / E 5,037（= 2016–2024 九窗 same as primary + 2025 窗 174/4,614/58/300）。
- 2016–2024 九窗与 §4.1 **逐窗完全相同**（A/B/U/E、verdict、lift、密度、中位回报、positive/halved/delisted 全同；diff 可证）。新增的 2025-05-06 窗：

| formation | A | B | U | E | verdict | lift | density_A | density_B | median_A | median_B | positive_A | positive_B | halved_B | delisted_B |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 2025-05-06 | 174 | 4614 | 58 | 300 | CERTIFIED | 0.7968 | 0.3642 | 0.4605 | 0.1309 | 0.2043 | 0.6647 | 0.7990 | 0.0002 | 0.0002 |

- 聚合（10 窗）：lift 中位 **1.183540**（旧 1.172682）；AB 密度比中位 1.198818（旧 1.187308）；A 密度中位 **0.390777**（旧 0.386429），B 密度中位 0.366568（旧 0.366565）；A 中位回报中位 **−0.000750**（旧 −0.004275）；B 中位回报中位 0.036742（旧 0.036733）；A 密度胜 B **6/10**，A 中位回报胜 B **5/10**（与旧同）。
- 样本内 6 窗：lift 中位 1.400495（旧 1.407899）；A 密度 0.382029 vs B 0.294843；A 中位 −0.2516% vs B −0.5214%；密度胜 5/6、中位胜 4/6。
- **样本外 4 窗（含 2025 新增窗，post-selection 结构划分、非前瞻预注册）：lift 中位 0.814720 < 1（旧 0.815495）；A 密度 39.20% vs B 48.21%；A 中位 +3.89% vs B +15.18%；A 仅在 1/4 窗胜出 → 仍然反向，NO ALPHA。**
- annual source totals：original_annual **310,028** / revision **3,615** / later_comparative **33,193** / baostock_original_derived **4,447**（合计 351,283；旧 351,681→−398）。revison 分窗 = primary 九窗的 755/571/514/469/394/524/372/9/7 + 2025 窗 0 = 3,615；同样无 later_revision mismatch T/None 残余（独立复核）。
- 证据：`runs/extended-guard-db.json` + `.summary.json` + `.log`；`diff/diff_extended_old_vs_final.*`；`docs/evidence/evidence-backtest-delivery-2026-12-18.json`。

### 4.3 旧 run → final 的差异（以及 hash 链）

- **hash 链**：旧 primary `3d3edc27…`（guard 前，sina5 actions sha 734557d0…）→ baseline `44fc3da9…`（首版 guard，sina6 actions sha 97d2da72…，无 mismatch 字段）→ final `f5b99d5b…`（补丁 guard + 新字段进 canonicalize）。**snapshot 数据计数完全相同**（prices 10,702,667 / financial 4,465,398 / securities 5,481 / industry 302,936 等，`snapshot_counts_diff={}`）；hash 差异来自 actions 数据版本 sina5→sina6 与新增观测字段，**不是数据漂移**；config_hash 与旧相同。
- **old → final（旧 9/9 证书 → 补丁后 final；diff 混合首版 guard + later_revision 残差 + actions 数据版本，不等于单独补丁效果）**：
  - 计数合计：A 1,953→1,947；B 29,353→29,339；U 54→74；E 4,737 不变。
  - 24 个 cohort-entry（24 只不同股票）分组变化：**A→B 1、A→U 8、B→A 3、B→U 12**（20 只新增 U：A 8、B 12）；20 只转 U entry 的收益/时点字段由值→None（return_status PROVABLE→None、gross_return 等 20 条）；仍在 A/B 的 entry `gross_return` 无数值变化（diff 每窗 `gross return changed`=0）。
  - 2,484 只股票 matched_conditions 实际值变化（3,497 个 cohort-entry 字段计数）；3,282 只 annual source 变化。
  - annual source totals：original 200,475→267,114（+66,639）；later_comparative 94,980→28,349（−66,631）；revision 4,032→3,615（−417）；baostock 4,436→4,447（+11）。transitions：later_comparative→original_annual 66,577、revision→original_annual 5、revision→later_comparative 3。
  - 聚合：lift 中位 1.2811189→1.281119（基本不变）；ab_density_ratio 1.306827 不变；density_A 中位 0.408696→0.417391；density_B 0.350381→0.350493；median_return_A −0.053098 不变；median_return_B 0.019382→0.019400；windows 6/9 与 5/9 不变；verdict 9/9 CERTIFIED 不变。
  - OOS：lift 0.834230→0.832679；A 密度 41.98% 不变；B 密度 50.35%→50.37%；A 中位 −5.31% 不变；B 中位 +9.90%→+9.93%；A 胜 1/3 不变。**OOS 反向不变 → 无 alpha。**
- **baseline → final（隔离 later_revision 补丁残差；同一首版 guard + 同 sina6 数据）**：U 59→74（+15：A→U 6、B→U 9）；15 只新增 U；91 只 matched_conditions 变化；325 只 annual source 变化（见 diff）；audit revision 4,030→3,615（−415 = 411 target+prev residual + 4 U 结构）；residual 411 中 405 无 eligible 替代→字段缺失、3 回退 original、3 回退 later；aggregate lift 1.279959→1.281119、density_A 0.413793→0.417391、ab_density_ratio 1.302253→1.306827、median_return_A 不变、median_return_B 0.019400 不变；9/9 CERTIFIED、U max 1.66%（<5%）。
- **extended old → final（旧 extended 与 final 用同一 sina6 actions、同定义；旧 snapshot a5462158… vs final 21e65fa5… 仅因新增 mismatch 字段；纯 guard 版本差异）**：
  - 计数合计：A 2,127→2,121；B 33,967→33,953；U 112→132；E 5,037 不变；**2025 窗 174/4,614/58/300 完全不变**；2016–2024 九窗的变化与 primary old→final 相同（24 个 entry 改分组：A→B 1、A→U 8、B→A 3、B→U 12；20 只新增 U）。
  - matched_conditions 实际值变化 3,651 个 cohort-entry 字段计数（变化集中在 2016–2024；**2025 窗 counts/metrics/group_stats 与旧完全相同**，`changed=false`）。
  - annual source totals：original 238,255→310,028（+71,773）；later_comparative 104,958→33,193（−71,765）；revision 4,032→3,615（−417）；baostock 4,436→4,447（+11）。transitions：later_comparative→original_annual 71,696、revision→original_annual 5、revision→later_comparative 3。
  - 聚合：lift 中位 1.172682→1.183540；ab_density_ratio 1.187308→1.198818；density_A 中位 0.386429→0.390777；density_B 0.366565→0.366568；median_return_A −0.004275→−0.000750；median_return_B 0.036733→0.036742；windows 6/10 与 5/10 不变；10/10 CERTIFIED 不变。
  - OOS：lift 0.815495→0.814720；A 密度 39.20% 不变；B 密度 48.20%→48.21%；A 中位 +3.89% 不变；B 中位 +15.16%→+15.18%；A 胜 1/4 不变。**OOS 反向不变 → 无 alpha。**
- **数据源等价性披露**：本轮**未做全量 DB vs staging 双跑**（同一时间只允许一个 full-market run；DB 全量单跑 18.6–19.4min）。等价依据：D1 已核 11 表 DB 行数/列类型/sha 与 staging parquet 全等、旧 main 未动；160 码单窗 DB vs staging 的 `run_id/snapshot_hash(e81c6f55…)/result_hash/config_hash/payload/annual sources` 全等；100 码两窗 snapshot/readers 全等；DB full primary/extended 实跑正常。不声称做过全量双跑。
- 证据：`diff/diff_primary_old_vs_final.{json,md}`、`diff/diff_primary_baseline_vs_final.{json,md}`、`diff/diff_extended_old_vs_final.{json,md}`、`diff/primary_affected_summary.json`、`diff/guard_provenance.json`、`diff/diff_summary.md`。

### 4.4 证书口径

- 旧 primary 9/9、extended 10/10 CERTIFIED 是 guard 前历史（acknowledged 审计后冻结/撤回）；**不再作为当前有效证书引用**。
- 本轮 final 的 verdict/reason_codes 以实际 run 为准（见 §4.1/§4.2）；无论结果为何，都**不是策略 alpha / 前瞻 OOS / 实盘证据**；OOS 聚合在旧 run 就反向，本轮如实呈现。
- 数据准入的 `CERTIFIED` 是引擎数据/样本门禁的判定，不等于「数据官方认证」。

## 5. D4：5 年持有近似 A/B 回测（exploratory）

- 定义：`app/resources/backtest/exploratory_quality_compounder_stock_longhold_5y.json`（新，tracked）：
  - 规则与 primary 相同：ROE≥15%、OCF/净利≥0.80、资产负债率≤0.60、净利率≥10%；eligible（非 ST、非停牌、上市≥1 年）。
  - formation：annual，2016-01-01..2020-12-31 → 5 个 cohort（2016-05-03、2017-05-02、2018-05-02、2019-05-06、2020-05-06）；
  - `holding_days=1250`（≈250 交易日/年×5；基础 exit=entry+1249 交易日收盘 → **2021-06-22..2025-07-01**，约 5.13–5.15 自然年；实际 exit 因停牌顺延到 **2021-06-22..2025-08-19**：46 条停牌顺延、max defer 209 交易日、entry delay 24 条 max 85、max effective holding 1459 交易日、无 terminal extension；均落在 2016–2026 数据窗）；
  - 基准 000300；`good_outcome=beat_benchmark`；阈值/执行 opt-in 同 primary（entry defer 5/entry suspension 90/exit defer 500/action bridge/settle suspended through delisting）；**无 walk_forward → 预期 PARTIAL/exploratory**；不重选规则（rule 复用冻结 v1 证据）；`run_ablation=false`。
- 运行：22:52:10 起，23:12:45 落盘（20.5 min；EXIT 0）；`--source db`（stdout `data_source`: backtest_duckdb / hash_verified=true / stage=import）；run `.planning/.../longhold/longhold-5y-run.json`（40,598,490B，sha256 `906416540cce0ab4a149f074363bde1d8d10b5e70148219751ec935899752673`）+ `longhold-5y-summary.json` + `.log`。
- 身份：`run_id=bt-fae446f0d17ac5a8`；`snapshot_hash=21e65fa5b4334c909f7c1a3a2df7a9642e53823adc13ffa2afdef3fafe011fd9`（同 extended 数据窗：2,914 交易日/2016–2026）；`result_hash=fae446f0d17ac5a8b6128f93237d62e7e7357b1c67e28ee2a71d72e7c3c7210d`；`config_hash=e8197806591595b2ddf67fb83d79746952439bdf54bcb918fad4f4df8956defe`；`lookahead_guard=true`、`pit_only=true`、`latest_restated_used=false`。
- **verdict：PARTIAL；overall PARTIAL；5/5 窗均 PARTIAL；reason_codes=[`no_walk_forward_split`, `return_unprovable_ratio_above_threshold`]**（不是数据门禁 CERTIFIED；不是 OOS/alpha）。`held_out=false`、`walk_forward=None`、`rule_selected_on=None`、`selection_verified=false`、`in_sample_summary.available=false`、`oos_summary.available=false`。
- 计数合计：**A 848 / B 13,606 / U 66 / E 2,487**。逐窗（A/B 中位回报为小数；halved/delisted 同时给 A/B/B）：

| formation | A | B | U | E | verdict | lift | density_A | density_B | median_A | median_B | positive_A | positive_B | halved_A | halved_B | delisted_B | B_unprovable |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 2016-05-03 | 115 | 2227 | 2 | 500 | PARTIAL | 2.3914 | 0.2783 | 0.1078 | 0.0750 | -0.2899 | 0.5217 | 0.2870 | 0.1478 | 0.2704 | 0.0175 | 2.51% |
| 2017-05-02 | 138 | 2403 | 2 | 663 | PARTIAL | 1.8373 | 0.3285 | 0.1700 | -0.0025 | -0.2528 | 0.4964 | 0.3195 | 0.2044 | 0.2127 | 0.0187 | 2.58% |
| 2018-05-02 | 166 | 2731 | 4 | 612 | PARTIAL | 1.1864 | 0.4909 | 0.4090 | 0.1416 | 0.0255 | 0.6061 | 0.5174 | 0.0606 | 0.0865 | 0.0223 | 3.04% |
| 2019-05-06 | 204 | 3147 | 2 | 257 | PARTIAL | 1.2037 | 0.4950 | 0.4057 | 0.0426 | -0.0650 | 0.5347 | 0.4420 | 0.0990 | 0.1292 | 0.0308 | 3.81% |
| 2020-05-06 | 225 | 3098 | 56 | 455 | PARTIAL | 0.6962 | 0.4107 | 0.6034 | -0.0092 | 0.2801 | 0.4866 | 0.7052 | 0.1429 | 0.0436 | 0.0345 | 3.65% |

- 聚合（5 窗）：**lift 中位 1.203701**（A 密度中位 41.07% vs B 40.57%，几乎持平）；AB 密度比中位 1.220289；A 中位回报中位 **+4.26%** vs B **−6.50%**；A 密度胜 B **4/5**、A 中位胜 B **4/5**；**2020 窗反向**（lift 0.6962；A 密度 41.07% vs B 60.34%；A 中位 −0.92% vs B +28.01%）；逐窗 A 中位回报为 +7.50% / −0.25% / +14.16% / +4.26% / −0.92%（2016/2018/2019 为正，2017/2020 为负）。annual source totals：original 121,360 / revision 2,703 / later_comparative 11,627 / baostock 3,077。
- **为什么 PARTIAL（关键缺口，必须一起读）**：A+B 共 14,454 entries，**UNPROVABLE 439 = 3.04%**（A 5、B 434；B 组逐窗不可证实率 2.51%/2.58%/3.04%/3.81%/3.65%，全部 >1% 阈值 → `return_unprovable_ratio_above_threshold`）。原因：`delist_settlement_missing` **317**、`action_events_partial` 85、`price_tail_missing` 28、`action_events_unresolved_or_skipped` 9。**B 组退市 entries 349 只中仅 25 只 settled、324 只未 settled/unresolved**（audit：delisted_entries 352 = B349+A3；settled 25；unresolved 317；A 的 3 只退市也全未 settled）。因此 median/positive/halved 只在 PROVABLE 子样本（B 约 96–97.5%）上计算，**暴雷/腰斩统计会低估 B 的退市风险**；5 年持有跨 2021–2025 退市/结算缺口是 D4 最大质量短板。**不能把 lift 1.20 / A 中位 +4.26% 当作“有效 alpha”。**
- 其他边界：5 个 cohort 的 5 年持有期互相重叠（`cohort_overlap_warning`），**不是 5 次独立 iid 滚动试验**；`benchmark` 为 000300 官方总回报（TR）；`good_outcome=beat_benchmark`（持有期累计总回报 > 基准）如 §5 边界所述；**不称 OOS/alpha/可信**。
- 边界（必须随结果一起读）：这是文档要求的「历史分组、持有 5 年、密度/lift/中位回报/暴雷率、多周期滚动（5 个年度 cohort）、包含退市」的**近似**实现：
  - **好企业/好结果标尺**用 `good_outcome=beat_benchmark`——持有期累计总回报跑赢 000300 同期总回报（`event_study.py:261-276`），**不是**文档举例的「年化 12% / 超额 30% / ROE≥15」事后标尺；文档的「密度」在这里是 A/B 两组「跑赢基准」的比例，lift=A 密度/基准密度。
  - A/B 分组只用 4 条公司质量条件（ROE/OCF 转化/负债率/净利率），**不含行业四维筛选**（行业四维在 §6 单独给出，尚未与个股规则合成一个联合筛选；这是下一步，不是本轮承诺）。
  - **未做** 10 年持有、跨市场样本外、逐指标消融、TTM 对齐、交易成本/滑点/冲击成本的精细建模（引擎执行假设为 opt-in 固定公告对价/顺延等，见 README 历史段）。没有 data-dredge 调阈值；结论如实报告，不粉饰。
- 证据：`.planning/2026-12-18-backtest-delivery/longhold/`（run JSON、摘要、说明）；`docs/evidence/evidence-backtest-delivery-2026-12-18.json`。

## 6. D5：行业历史量化指标 + 行业筛选 CLI（研究用近似）

- 代码：`scripts/industry_screen.py`（新）+ `tests/regression/test_industry_screen.py`（62 passed；ruff PASS；RG 门禁通过）。
- 入口示例见 §8。默认 artifact：`.planning/2026-12-18-backtest-delivery/industry/industry_history.json`（`schema_version=industry_history_v1`；SHA256 `f9485f41454690477c2aef8c9d635622e5b3e295a9f8b1b987217286b238ae96`）；CSV 133 行。
- 数据源：正式库 `backtest.*` 只读（`from_backtest_db`，layout=backtest-duckdb，imported_at 2026-12-18T13:45:09Z，manifest hash_verified=true）；L 描述路径 + original-first guard；`data_snapshot_hash=48ab64bf7e91bcd23edd79acc08e63530c7f07bfe490ed434cc9468d798c92ac`（7 期一致）。
- 口径：目标年 target_year = as_of 年份 −1；as_of 2019-05-06…2025-05-06；`taxonomy`：target 2018–2023 = `csrc_2012`（L1），target 2024 = `capco_association`（L1；跨 taxonomy 断点，2024 与之前不可严格同比）；hurdle=0.10 after_tax，lookback=5，L1。
- 指标（16 个，复用 `industry_panel.py::compute_industry_panel`，不另写公式）：ROIC 中位（当年 / 5y / 经营口径 5y）、ROIC>hurdle 占比、利润波动率、亏损年数、CR3/CR5/HHI、龙头前3稳定性、CapEx/OCF、FCF/净利、PE/PB 中位、PE/PB 分位。
- 覆盖：target 2018–2024 × 19 行业 × 16 指标 = **2,128 格：1,958 ok（92.0%）/ 170 null（8.0%，全带 null_reason，不填 0）**；逐年 ok/304：288/285/276/277/273/279/280。上市 as-of 3,626→5,414；映射成员 3,626→5,173；行业未知 0/0/42/80/184/241/241。
- 指标 ok/133：ROIC 中位 122、5y 114、经营 5y 122、hurdle 122、利润波动 91、亏损年数 133、CR3 126、CR5 124、HHI 132、龙头 126、CapEx/OCF 126、FCF/净利 108、PE 127、PB 131、PE 分位 126、PB 分位 128。
- **关键局限（必须随结论一起读）**：
  1. **非官方认证 PIT**：行业标签全部 `certified=0/pit_verified=0`，`available_at` 依据法定披露日或年报可见代理；未逐份官方核验。
  2. **行业分类是「最新标签回填」**（L latest-restated，非逐期 as-of 历史成员）：同一 taxonomy 各年基本用同一套最新标签（2018 有 104 只更早标签、2023 有 79 只 2022-12-31、2024 有 8 只 2024-09-30），不是动态历史行业成员。
  3. **ROIC 有效覆盖低**：目标年 n_effective / 映射成员 2018 723/3,626=19.9% → 2024 1,515/5,173=29.3%；5y 股票-年 15–21%；hurdle share 分母为 n_effective 而非全体。目标年财务有效覆盖 2018 51.0% → 2024 81.6%（2018–2019 约半成员缺目标年年度期末观测 → null）。ROIC/capex/fcf 使用 `not_mapped` 派生输入（interest_bearing_debt/capex，来自非 PIT L-only 账本）；本入口**只用于行业层面研究/筛选**，不进入回测/认证/alpha。
  4. PE/PB 用最新总股本 + 5 个年末点；CR/HHI 是上市公司披露营收代理，不是全行业真实份额。
  5. **未覆盖（不造数）**：行业个股长期收益中位数/正收益比例（5/10 年）、10 年日频 PE/PB 分位、10 年龙头稳定、10 年利润波动、全行业份额、TTM 对齐、逐期 as-of 动态行业成员。详见 artifact `not_covered` 与 `industry/industry_history_report.md`。
- 旧 L 对照（仅计数，未复用旧值）：旧 pre-fix（ROIC/capex/fcf 0 ok）、旧 nonpitfix（guard 前、非 PIT，ROIC 18/5y 17/growth 13）、新 2024（guard+DB，ROIC 18/5y 16/growth 10）；**旧 nonpitfix artifact 不得当当前有效**。
- 说明性小疵（非阻塞，独立复核 nit）：artifact 各年 run details 的 `annual_metric_value_policy` 字段沿用 P/T1 键名（`asof_revision_then_original_annual_then_later_comparative`），而 L 实际走 `l_descriptive` / original-first（`provenance.engine.guard` 已记录）；以 provenance + 本报告 §4.0/§6 为准，不按该字符串误读为 T1 PIT 口径。
- 复核：`reviews/review-result-final.md` — **D5 PASS**（provenance/独立复算 4 行业 14 值/CLI/信任边界/局限披露全核）；**D4 PASS**（结论=PARTIAL/exploratory，非 alpha：run sha、exit 范围、A/B/U/E、density/lift/median/positive/halved/delisted/unprovable、双理由、退市结算缺口、重叠警示、good_outcome 边界 0 mismatch）；最终红队 **PASS**（must-fix 0；复核中修 4 处事实笔误后收口）。D1/D2/D3 独立复核见 `reviews/review-data-final.md`：**D1 PASS / D2 PASS / D3 PASS / guard PASS，零阻塞 must-fix**。

## 7. D6：文档 / 提交 / 推送

- 更新 `docs/STATUS.md` 当前裁决（旧行逐字归档至 `docs/reports/215_STATUS_HISTORY_ARCHIVE_2026-12-18.md`）；`app/resources/backtest/README.md` 顶部新增当前状态与 `--source db` / 5y / 行业入口；`docs/runbooks/ops-knowledge-base.md` 增 §67；本报告 `reports/214`；证据 `docs/evidence/evidence-backtest-delivery-2026-12-18.json`。
- 提交（本地，已提交，均按显式路径 `git add`，pre-commit RG1–RG10 + ruff 通过）：`78708d1` feat(backtest) 入库+DB入口；`3797f25` fix(backtest) guard+L+longhold 定义；`1b36cc7` feat(industry) 行业 CLI；本 docs 提交见 `git log -1`。commit hook 按设计跳过 scripts/ 的存量 ruff 范围，Lead 另对全部改动 `.py` 跑 ruff `All checks passed!`；`check_rework_guards.py` 10 组通过。
- **Push：失败 / 未上远程（如实）** — 2026-12-18 23:20 前后 `git push origin audit-backtest-data-readiness` 报 `fatal: unable to access 'https://github.com/bootition/value_dashboard.git/': Failed to connect to github.com:443 over proxy 127.0.0.1 after ~2s: Could not connect to server`（本机 `127.0.0.1:10808` 代理端口未开；`git ls-remote origin HEAD` 同样失败；试 `-c http.proxy=` 仍失败）。当前状态：**提交在本地（`audit-backtest-data-readiness`，HEAD 含本 docs 提交）但未上远程**；开启代理后在该 worktree 执行 `git push origin audit-backtest-data-readiness` 即可。**未宣称已推送。**
- 旧报告 `reports/211`（就绪度审查，NOT BACKTEST READY）已被本报告取代（front-matter 标 `superseded` / `superseded-by: reports/214`）；`reports/212` 是实施规格，仍作背景资料保留（approved）。

## 8. 复现命令（worktree 根）

```powershell
# 0) 验证正式库 backtest schema（只读）
uv run --locked python scripts/import_backtest_db.py --verify-only `
  --db-path "D:\Mr.Q\掌控经济\value-dashboard\data\valuedashboard.duckdb"

# 1) primary（2016–2024）guard 版，从正式库跑到文件
uv run --locked python -m app.cli.main backtest run --source db `
  --db-path "D:\Mr.Q\掌控经济\value-dashboard\data\valuedashboard.duckdb" `
  --definition app/resources/backtest/exploratory_quality_compounder_stock_walkforward_2022_2024_exec_bridge_exitdefer_entrysusp_dedup_suspbridge_exitdefer500_settlethroughdelisting.json `
  --stock-codes .planning/2026-12-17-backtest-completion/status-only/known_codes_full.json `
  --output .planning/2026-12-18-backtest-delivery/runs/primary-guard-db.json

# 2) extended（2016–2025）guard 版
uv run --locked python -m app.cli.main backtest run --source db `
  --db-path "D:\Mr.Q\掌控经济\value-dashboard\data\valuedashboard.duckdb" `
  --definition app/resources/backtest/exploratory_quality_compounder_stock_extendedholdout2025_exec_bridge_exitdefer_entrysusp_dedup_suspbridge_exitdefer500_settlethroughdelisting.json `
  --stock-codes .planning/2026-12-17-backtest-completion/status-only/known_codes_full.json `
  --output .planning/2026-12-18-backtest-delivery/runs/extended-guard-db.json

# 3) 5 年持有近似 A/B
uv run --locked python -m app.cli.main backtest run --source db `
  --db-path "D:\Mr.Q\掌控经济\value-dashboard\data\valuedashboard.duckdb" `
  --definition app/resources/backtest/exploratory_quality_compounder_stock_longhold_5y.json `
  --stock-codes .planning/2026-12-17-backtest-completion/status-only/known_codes_full.json `
  --output .planning/2026-12-18-backtest-delivery/longhold/longhold-5y-run.json

# 4) 行业历史指标：读 artifact（研究用近似）
uv run --locked python scripts/industry_screen.py --year 2024
uv run --locked python scripts/industry_screen.py --metric roic_nopat_median --top 5 --year 2024
uv run --locked python scripts/industry_screen.py --industry 制造业
# 重算（读正式库，写 planning artifact，约 16min，内存峰值 ~18GB）
uv run --locked python scripts/industry_screen.py --build --source db `
  --db-path "D:\Mr.Q\掌控经济\value-dashboard\data\valuedashboard.duckdb"

# 5) 定向测试
uv run --locked python scripts/scoped_pytest.py tests/regression/test_backtest_pit_financial_guard.py tests/regression/test_backtest_db_import.py tests/regression/test_backtest_db_source.py tests/regression/test_industry_screen.py -q
uv run --locked ruff check app/core/backtest app/cli/backtest.py scripts/import_backtest_db.py scripts/industry_screen.py tests/regression/test_backtest_db_import.py tests/regression/test_backtest_db_source.py tests/regression/test_industry_screen.py tests/regression/test_backtest_pit_financial_guard.py
```

## 9. 证据索引

- 机器证据：`docs/evidence/evidence-backtest-delivery-2026-12-18.json`（本报告所有硬数字的来源）。
- planning 细节：`.planning/2026-12-18-backtest-delivery/`：`PLAN.md`、`db-import/NOTES.md`、`engine-db/README.md`、`runs/`、`diff/`、`longhold/`、`industry/industry_history_report.md`、`reviews/`。
- 独立复核：`.planning/2026-12-18-backtest-delivery/reviews/review-data-prelim.md`、`review-data-final.md`、`review-result-*.md`。
- 旧资料：`docs/reports/211`（就绪度审查，已 `superseded` → reports/214）；`docs/reports/212`、`213`（回测地基/调研，仍 approved 作背景）；`reports/141`、`reports/215` 历史归档。

## 10. 已知未做 / 下一步（不是本轮承诺）

- 行业：逐期 as-of 动态行业成员、行业个股长期收益中位数/正收益比例、10 年日频 PE/PB 分位、10 年龙头稳定/利润波动、全行业真实份额、TTM 对齐；ROIC 认证覆盖。
- 财务：官方 CNINFO 年报 PDF 全市场抽取与 C4 认证账本（PIT certified）；真正的重述版本恢复（600518 型）；`original_confirmed×correction` 等残余门。
- 回测：walk-forward/prospective OOS（2027 仅协议）、10 年持有、跨市场 OOS、消融、交易成本精细建模；16 条无补偿强制退市仍 UNPROVABLE；BSE/B 股/pre2015 等在 declared scope 之外。
- 产品：Web 页面接入（本轮用户选 CLI）；行业/回测结果页与筛选页联动；`backtest.industry_panel_history` 入库（本轮 artifact 在 planning，未写正式库）。
