---
title: 更新流水线六项修复（价格守卫改合并 / retry 解耦 / 状态提升 / qfq 门禁 / 内存配额 / 日志与 lineage）
status: approved
category: reports
created: 2026-11-30
last-reviewed: 2026-11-30
audit-method: reports/197 审计结论 → 5 个并行 worker 定点修复 → 定向回归 324 例 + 正式库只读集成验证
---

# 更新流水线六项修复（2026-11-30）

> 依据 `reports/197` 的审计结论，用户要求"全部都改"。六项全部落地，逐项给出改法、验证与**没做的事**。

## 0. 一页结论

| # | 问题（reports/197） | 改法 | 验证 |
|---|---|---|---|
| 1 | Web 进程峰值 7.4 GB，`duckdb_memory_limit=8GB` 是直接原因 | 配置 8GB → **3GB** | 实测峰值 7,805 → 3,525 MB（-55%），耗时 +6% |
| 2 | 15:38 收盘后启动时 qfq 未发布 → 重算队列被截断丢 3,431 只 | 到期判据加 **raw+qfq 双表覆盖率 ≥95%** 门禁 | 7 个新用例 + 正式库集成（当前应 False，实测 False） |
| 3a | 3 只 1994 年老股"源侧历史更短"→ 主路径必然失败 | 守卫**降级为 upsert 合并**（保留更早历史） | 7 例 + 逐股/批量两条路径都覆盖 |
| 3b | 3 只失败 → 整轮重跑 66.8 分钟 | **retry-only 快路径**（只跑重试 + 必要指标重算） | 8 例（含"其它步骤调用计数必须为 0"） |
| 4 | 重试 3/3 成功，整轮仍记 partial、`last_success_at` 停在 11-28 | 重试补完 → **状态提升为 success** | 8 例 + 真 controller 断言 `last_success_at` 被写 |
| 5 | 日志 5.2 MB 里运营日志仅 0.2% | 子进程降噪 + CLI 报告压缩 + 锁消息单行化 | 22,125 行 → 48 行（同形报告实测） |
| 6 | lineage 单条查询峰值 7,121 MB（物化 2,500 万行） | 拆成 3 条**流式聚合** | 7 个值与改造前逐字相等；8GB 档 7,131 → 4,680 MB、3.98s → 2.92s |

## 1. 逐项细节

### 1.1 价格历史守卫：从"抛错"改为"合并"（`app/core/update.py`）
`_assert_price_full_replace_safe` 由 `-> None` 改为 `-> bool`：

| 情形 | 旧行为 | 新行为 |
|---|---|---|
| 远端行数 < 本地 × 0.5（疑似截断/坏响应） | ValueError | **仍然 ValueError**（fail-closed 不放宽） |
| `trade_date` 全空 | ValueError | 仍然 ValueError |
| **源侧历史起点晚于本地最早日期** | ValueError → 进 retry → 整轮重跑 | **返回 False + WARNING，降级为 upsert 合并** |
| 其它 | 整段替换 | 整段替换（不变） |

逐股路径与批量路径都按返回值决定 `full_replace`，**只有 True 才 DELETE**。
`update.py` 5215 行（棘轮上限 5226，仍绿）。

### 1.2 retry-only 快路径（`app/core/update_parts/flow.py`）
判据：`retry_tasks` 非空 ∧ `new_trading_days == 0` ∧ 本地价格已达目标交易日（复用现成函数与字段）。
命中时只跑 `retries` + 其要求的指标重算，其余步骤 `skipped/reason=retry_only_cycle`，
`report["retry_only"]=True`。判据任何异常 → 回落正常路径（只提速，不决定"要不要更新"）。
`max_stocks>0`（有界更新）不吃快路径。

### 1.3 状态提升（`flow.py`，在 `aggregate_job_status` 之前）
`prices` 为 partial/failed ∧ `retries.still_failing==0` ∧ `succeeded>0` →
`prices.status="success"`、原始状态存 `status_before_retry_promotion`、`promoted_after_retry=True`。
`last_success_at` 的唯一写点在 `app/core/auto_update.py:428`，条件恰为 `status == "success"`，
因此提升后（以及 retry-only 成功后）这条都会更新 —— 实测由 `AutoUpdateController` 真写库断言。

### 1.4 到期判据的 raw+qfq 覆盖率门禁（`app/web/main.py`）
顺序不变：写锁持有 → 非 enabled/paused → **`retry_list` 有到期任务（直接 True，不受门禁影响）** →
目标交易日 → 覆盖率门禁 → 旧判据兜底。覆盖率查询只来回一次 DuckDB。
三条兜底：分母为 0 / 查询异常 / **本地时间 ≥21:30**（防止源侧整天不发 qfq 把更新永久卡死）。

### 1.5 内存配额（`config/default.yaml` + 打包兜底配置）
`database.duckdb_memory_limit: 8GB → 3GB`，注释改写为实测数据并注明"4GB 会 OOM"来自
`executemany` 时代（KB D19 已修）。`app/resources/config/default.yaml` 用
`scripts/sync_packaged_config.py` 同步（`--check` 逐字节相等）。
**`update.duckdb_memory_limit` 保留 8GB**：更新子进程是写路径，未测过它的峰值，不动。

### 1.6 日志（`app/core/log_setup.py` / `app/cli/main.py` / `app/core/storage/duckdb_store.py`）
- 子进程 `_configure_update_logging()` 也调 `silence_known_noise()`（幂等、不碰 stdout）；
- `_compact_update_report()`：`steps.*.results` → `{count,status_counts,sample_codes}`，其余原样；
  `data update` 与 `data auto-update run`（子进程真跑的那条）都走；
- `_one_line_lock_reason()`：DuckDB 三行锁消息 → 一行摘要，**不再记录持锁进程的绝对路径与 PID**；
- **写连接退避重试仍然每条 WARNING**（`test_writer_connect_retry_visibility.py` 钉住
  2026-11-22"静默卡 52.65s"的教训），只换消息形态。

### 1.7 lineage 流式化（`app/core/data_quality.py`）
`_lineage_counts()` = 3 条流式聚合：

| 查询 | 负责指标 | 关键手法 |
|---|---|---|
| `_LINEAGE_HASH_FORM_SQL` | invalid / legacy | 一次 `COUNT(*) FILTER` 扫描 |
| `_LINEAGE_ORPHAN_BATCH_SQL` | orphan_batch | `ANTI JOIN fetch_batch`（大表恒为探测侧） |
| `_LINEAGE_ARCHIVE_SQL` | audit_gap / empty_payload / batch_gap / legacy_batch | 一趟同时取"正数 payload 哈希集"与"空 payload 哈希集" |

## 2. 验证

| 项 | 结果 |
|---|---|
| `ruff check`（12 个改动/新增文件） | All checks passed |
| 新增/扩充测试 5 个文件 | **35 passed** |
| 相关回归 `-k "(update_structure or auto_update or retry or cli_ or price_ or duckdb or write_lock or read_cache) and not getsource"` | **324 passed** |
| 数据质量域 `-k "data_quality or archive or readiness"` | **218 passed** |
| 反返工门禁 `scripts/check_rework_guards.py` | 通过（10 组） |
| 打包配置一致 `sync_packaged_config.py --check` | 逐字节相等 |
| **正式库只读集成验证** | 7 个 lineage 计数与改造前逐字相等 `[0,676272,0,0,0,0,50]`；`auto_update_is_due()` = **False**（当前数据已完整，不被误触发） |

## 3. 没做的事（如实记录）

1. **`update.duckdb_memory_limit` 仍 8GB**：更新子进程的峰值没有实测数据，写路径不敢盲降。
   验证方法：下次更新时 `python scripts/measure_memory.py --name python --interval 2 --duration 3600`，
   看子进程峰值再决定。
2. **`raw_response_archive.payload`（4.2GB BLOB、单 row group、无索引）是剩余地板**：
   3GB 预算下新实现峰值 ≈3,042 MB，已等于"裸扫该列"的下限（3,065 MB）。
   要再降只能从 schema 侧加"payload 长度列"（写路径维护 `octet_length`），让体检不碰 BLOB 列 ——
   属下一个独立任务（w5 实测：只读 validity 时仅 78 MB）。
3. **retry-only 快路径没有数量阈值**：若某轮出现上千条失败（批量源故障），仍会走快路径逐只重试。
   要不要加 `len(retry_tasks) > N 就回退正常路径`，待观察真实数据后决定。
4. **`test_update_structure.py::test_getsource_sites_match_registry` 在 HEAD 就是红的**
   （`tests/regression/test_floating_blacklist_rules.py:238` 未登记），与本轮无关。

## 4. 上线后怎么确认真的变好了

| 观察点 | 期望 |
|---|---|
| `data/logs/auto-update-child.log` 单轮体积 | 从 ~2.6 MB/轮 降到 ~0.2 MB 量级；`results` 只剩摘要 |
| 子进程日志里 `httpx` / `SettingWithCopyWarning` | 0 行 |
| `start.log` 里的锁消息 | 一行、无 `python.exe (PID …)` |
| 15:30 后首个调度周期 | 若 qfq 未到 95%，日志出现"自动更新到期：… 覆盖率 raw=x% qfq=y%（该跑）" |
| 老股除权触发全历史重拉 | 出现"源侧历史起点…→ 降级为合并写入"，**不再有** `价格落库失败` 与后续整轮重跑 |
| 更新收尾 | `增量更新完成: success`（重试补完会提升），`auto_update_state.last_success_at` 当日 |
| Web 进程 `PeakWorkingSet64` | 期望从 7,395 MB 降到 3,500–4,000 MB 量级 |
