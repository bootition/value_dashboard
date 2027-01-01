---
title: 三项 P0 闭环、最小备份与磁盘余量硬门禁（2027-01-01）
status: approved
category: reports
created: 2027-01-01
last-reviewed: 2027-01-01
related: reports/224_REWORK_REVIEW_AND_MINIMAL_REPAIR_2026-12-31.md
---

# 三项 P0 闭环、最小备份与磁盘余量硬门禁（2027-01-01）

> 本报告接续 `reports/224` §2.3 的未修项，并记录用户 2027-01-01 的两次裁定：
> 不再把旧“至少留 3 套完整备份”当硬指标；按最小可行清理并收口。
> 224 的审计结论与撤回不失效，本报告只更新其中三项 P0 状态并新增磁盘治理。

## 0. 结论

1. **三项未修产品 P0 已在当前分支闭环**：结果列对象契约（`3c89a8a`）、Web 空库初始化锁与
   冲突不就绪（`541a876`）、`_clean_overrides.py` 导入即删（`690b7a2`）。未合入 `a3a13ba`
   整条；只摘了需要的提交/测试，其余 a3a 项未验收。
2. **C/D 盘爆满的当前主因不是代码，是攒下来的整库副本与旧试验数据**：D 盘上项目约 171 GiB
   （含 D 三份人工整库副本约 87.6 GiB 与旧工作树 `.planning` 约 30.85 GiB）；跨 C/D 的
   5 份人工整库副本合计约 146.5 GiB（D 三份 87.6、C 两份 58.8）。五份副本是开发安全副本，
   **不是**产品自带备份的轮换副本。
3. **旧“至少 3 套备份”要求未做可行性评估**：它来自最初的 PRD 基线，后来被技术文档和代码反复沿用；
   默认备份目录 `data/backup` 不存在，未见本机产品备份产物，没有容量/恢复演练依据。
   2027-01-01 用户裁定：备份只需最小可行——滚动保留最近 **1** 套可用全量备份，不再承诺 3 套或
   未实现的增量链。已保留 C 盘最新一份（只读打开验证 105 张表、`stock_meta` 6,289 行）；
   经用户授权删除其余 4 份旧开发副本，D/C 的可用余量从告急回到约 90.6/92.9 GiB（自检口径，
   原始字节与文件清单见 `docs/evidence/evidence-p0-disk-minimal-2027-01-01.json`）。
4. **防复发从“只记着清”改为有执行器**：`session_preflight` 新增 C/D 卷余量硬门禁
   （<15 GB BLOCK、<30 GB WARN，探测失败也 BLOCK）；`scoped_pytest` 与 `s1-pytest.ps1` 同源先查；
   修好 `s1-pytest.ps1` 被 TAB 写坏的自动清扫路径、`scoped_pytest` 静默吞清理失败与 `--include-legacy`
   死选项；总 `%TEMP%` 也纳入预算。规则折进 AGENTS W6 与 KB，不新增规则编号。
5. **边界**：未跑全量 S1、未写正式库/重建、未启动 Web、未做恢复演练；旧工作树 `.planning`、
   保留的 C 盘最新一份备份、`C:\VD-c3-scratch`、个人/非项目数据均未动；4 份旧开发副本删除后，
   指向它们的旧证据只作历史，不再能回退到那些时点。

## 1. 三项 P0 闭环（对应 `reports/224` §2.3）

| 项 | 当前行为 | 来源/提交 | 验证 |
|---|---|---|---|
| A 结果列对象契约 | Web 保存/运行、CLI、历史结果导出和前端加载统一规范化 `ResultColumn` 对象；不再把 dict 塞进 set/`dict.fromkeys` | 摘 `a3a13ba` 的 `7852b54` → `3c89a8a`；7 文件 +777/−35 | 后端 8 文件 **93 passed**；前端组件 3 passed；前端 `npm run test` 退出 0（vitest 组件 39 文件 256 passed；另含 typecheck 与根级单测脚本）；改动文件 ESLint 通过 |
| B Web 空库初始化 | 空库初始化包进与 CLI 共用的 `exclusive_update`；外部持锁不调用初始化；`initialization_error` 在两处刷新后仍保持 `ready=false` | 摘 `32cf704` → `541a876`；3 文件 +300/−15 | 5 文件 **26 passed**（含单写者/外部锁两个反向测试 + 启动维护/预热/更新门禁） |
| C `_clean_overrides.py` | import 不开库、不删数据；默认 dry-run；`--execute` + `--confirm DELETE_PENDING_OVERRIDES`；共享锁 + `BEGIN IMMEDIATE` + 备份读回校验后再按 id 删除 | 摘 `424dae2` → `690b7a2`；另移植 `f6f3571` 的 7 条行为测试到独立文件 | 3 文件 **15 passed**；ruff 通过 |

总定向验证（P0 + 磁盘/清理/备份/配置，共 21 文件）**212 passed**，68.86s；
`reports/224` §2.3 的三个 P0 不再处于“本分支未修”。

## 2. 磁盘事故：谁占了空间、怎么处理

### 2.1 2027-01-01 实测与清理

- 清理前快照（删 4 份前）：C 可用约 63.5 GiB、D 可用约 3.0 GiB；更早 00:42 取证为 C 61.2 GiB /
  D 3.04 GiB。旧版 `session_preflight` **没有卷余量检查**，只查自有 `%TEMP%` 根，D 只剩 3 GiB
  也不会因 D 余量拦截；新门禁装上后清理前 `--disk-only` 返回 **BLOCK / exit 2**（实跑）。
- 五份人工整库副本是**开发安全副本**：D 的 `PRE-BACKTEST-20261218`、`PRE-INDUSTRY-PANEL-20261229-065612`、
  `PRE-OFFICIAL-CANDIDATE-20261229-081015` 和 C 的 `PRE-OFFICIAL-CANDIDATE-20261229-153443`、
  `PRE-OFFICIAL-CERTIFIED-20261231-063702`。合计约 146.5 GiB，远大于代码本身。
- 用户裁定“按最小方案办”后：先只读打开 C 的 `PRE-OFFICIAL-CERTIFIED-20261231-063702.duckdb`
  验证可查询（105 张表、`stock_meta` 6,289 行），保留它；删除其余 4 份旧开发副本。
  实际释放 C 约 29.4 GiB、D 约 87.6 GiB（字节级前后值见 evidence）。
- 未动：旧的 `audit-backtest-data-readiness/.planning` 19.76 GiB 与 `us-market-data/.planning` 11.09 GiB、
  主 `.planning` 的已交付数据包/维护备份、`C:\VD-c3-scratch`、`额外资料`、个人/游戏数据、用户 D 盘其他目录。

### 2.2 为什么之前反复爆、写了规则仍复发

- 规则并非没写：`reports/149` 的 107 GiB 临时根事故确实写进了 AGENTS W6，并落地
  `scoped_pytest`/`temp_hygiene`/preflight 临时预算。**但 W6 只管 `%TEMP%` 自有运行根**，
  不检查 C/D 整个卷还剩多少；也不管整库副本和工作树 `.planning`。
- 执行层有空转：`s1-pytest.ps1` 的自动清扫路径在源码里变成
  `"scripts<TAB>emp_hygiene.py"`（实为 TAB 字符，`Test-Path` 为假，`catch {}` 静默吞），全量开跑前的
  自动清扫是 no-op；`scoped_pytest` 用 `rmtree(ignore_errors=True)`，只读文件留下也被报成已删除；
  解析出来的 `--include-legacy` 从未传给 prune。
- 增长点换了：11 月是测试临时根，12-17/18 变成两棵旧工作树的 `.planning`（30.85 GiB）和
  12-18/29 的三张整库副本（87.6 GiB），同期正式库只增约 1 GiB。**旧规则只防旧症状，因此再犯。**
- 旧“三套备份”还制造了错误前提：把开发副本当产品备份、把历史上“没评估过的目标”当不可动的门槛，
  让清理建议更保守。该要求已按用户裁定停止沿用。

## 3. 备份与磁盘的最小可行规则（用户 2027-01-01 裁定）

1. **产品自带备份**：只滚动保留最近 **1** 套可用全量备份；危险操作前可临时另留一份当前状态，
   验证成功后轮换；不再要求 3 套同留，也不再保留未实现的“每套可带增量链”承诺。
   代码 `app/core/backup/manager.py::FULL_BACKUP_RETENTION = 1`，轮换查询按 `created_at DESC, id DESC`
   取最新——同一秒内连续创建两份时，不靠时间并列误删新备份（首轮测试抓到的真实缺陷）。
   创建全量备份前，`BackupManager` 还会按目标卷检查峰值余量（2×当前库 + 10%且至少 1 GiB 安全余量 +
   目标目录已有 zip）；不足直接返回 error、不创建备份目录。反向测试在 `test_backup_recovery.py`。
2. **开发用整库副本**：与产品备份分开管理，同样只保留最新一份经核对可用的；旧副本清理按用户授权并留
   证据；不再按“3 代同堂”囤积。产品备份与开发副本不是同一对象，不能互相引用。
3. **实际变更**：`docs/decisions/01_PRODUCT_REQUIREMENTS_V1.md` §18.3/§20.4/§24、
   `docs/runbooks/ops-backup-restore.md` 已按最小可行修订；历史技术文档保留原“3 套+增量链”字样作追溯，
   不再作为现行需求。`config/default.yaml` 与打包副本同步，`keep_full_backups` 仍是已移除的无人读键。
4. **风险与取舍**：只留 C 盘最新一份意味着放弃更早回滚点（回测前、行业面板前、两次候选前）。
   这是用户确认的最小方案；若日后再要回退到那些时点，只能重跑对应数据/重建，不能再靠旧副本。

## 4. 已落地的磁盘防爆控制

- `session_preflight.py`：新增 `collect_disk_usage`/`check_disk_headroom`，检查 C、D 真实余量；
  BLOCK<15 GB、WARN<30 GB；探测失败/读数不可用一律 BLOCK（未知≠安全）；支持 `--require-bytes`
  声明大额任务所需余量、`--disk-only` 给包装器调用。总 `%TEMP%` 超 15 GB WARN、超 25 GB BLOCK；
  自有运行根仍按 5/15 GB。
- `scoped_pytest.py`：建根前先查运行卷余量（不足不建根、不启动 pytest、返回 2）；清理改用
  `temp_hygiene._force_rmtree` 并核验根不存在，失败返回 2 并明确记 “清理失败”，不再假报已删；
  跑后再查卷余量；`--include-legacy` 真传给 prune。
- `s1-pytest.ps1`：自动清扫路径修为真实 `scripts\temp_hygiene.py`；失败不再被 `catch {}` 吞掉；
  脚本顶层开跑前调用同源磁盘门禁并声明 30 GB 余量，不足或探测失败不创建 `vd-s1-*`/不跑测试；
  清理状态与测试结果分开输出。
- 规则与知识：AGENTS W6 原处补硬门禁/最小备份并保留 299 行；`docs/skills/multi-agent-safe-session/SKILL.md`、
  KB §65（C-DISKHEAD/C-BACKUPMIN/C-CLEANFAIL）、CODE_MAP 的 `_clean_overrides` 反例说明同步更新。
  没有新增规则编号，也没有新增一套独立的磁盘管理系统。

## 5. 验证与未做边界

- 定向回归（21 文件）**212 passed**，68.86s；前端 `npm run test` 退出 0（其中 vitest 组件 39 文件 256 passed，53.25s；另含 typecheck 与根级单测脚本）；
  ruff 对改动 Python 通过；`s1-pytest.ps1` PowerShell 语法解析 0 错误；RG1–RG10 通过。
- 清理后实际 `session_preflight` 的磁盘项：C/D 均 PASS（提交后干净树结果与原始字节见 evidence）；
  清理前新门禁 D=3 GiB 返回 BLOCK（见 evidence 与 `.planning` 留档）。
- **未做**：全量 S1、正式库写入/整库重建、Web 启动、浏览器 E2E、恢复演练、新用户计时。
  因此不能宣称全量回归/恢复链已验收；本报告只声称上述定向验证和实际清理结果。
- 数据侧仍按 `reports/224` 与并发 221：C3 全表 HOLD、全表 C4 未签、`000530` 潜在回归未解决；
  本分支不代验收、不写库。`a3a13ba` 整条仍未合入；历史技术文档中的 3 套/增量链字样只是历史。

## 6. 依据与复算

- 需求与运行手册：`docs/decisions/01_PRODUCT_REQUIREMENTS_V1.md` §18.3、§20.4、§24；
  `docs/runbooks/ops-backup-restore.md`；历史文档 `docs/decisions/02_TECH_CONSTRAINTS.md`、
  `03_TECH_PLAN_V1.md`、`reports/05` 保留旧要求作追溯。
- 取证：`.planning/2027-01-01-p0-disk/disk-audit.md`、`p0-recon.md`（本机会话记录，不随仓库分发）；
  机器记录值（清理文件清单、前后字节、门禁阈值、测试日志与复核输出）：`docs/evidence/evidence-p0-disk-minimal-2027-01-01.json`。
- 代码提交：P0 `3c89a8a`、`541a876`、`690b7a2`；磁盘门禁 `2a7f779`；最小备份 `a26fe9f`；
  备份入口峰值余量守卫 `7424596`；
  本报告与规则回写见后续 docs 提交。
