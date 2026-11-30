---
title: 2026-11-30 自动更新日志审计（两轮 partial、3 只老股卡主路径、月度业务概览 80 分钟、内存峰值 7.4GB 的真正来源）
status: approved
category: reports
created: 2026-11-30
last-reviewed: 2026-11-30
audit-method: data/logs 全量取证 + 只读探针复现（probe_*）+ memory_limit 梯度实验 + API 交叉核对
---

# 2026-11-30 自动更新日志审计

> 用户要求「看看今天的更新做的怎么样，有没有问题，仔细排查清楚」。结论：**数据最终是对的，但过程很贵、状态记账不准、日志 99.8% 是噪音、内存峰值是配置选出来的而不是算法必需**。

## 0. 一句话结论

| 维度 | 结论 |
|---|---|
| 数据结果 | ✅ 正确。raw/qfq/snapshot 全部到 2026-11-30（5,575 只有效口径），`ready=True`，`hash_mismatch_rows=0`，`revenue_yoy` 空 0，5,581 只指标全部当日重算 |
| 过程 | ❌ **跑了两轮共 214.5 分钟**（147.7 + 66.8），两轮都记 `partial`；`last_success_at` 停在 **2026-11-28** |
| 根因 1 | 3 只 1994 年老股在主路径**必然失败**，只有 retry 路径能成 → 失败入队 → 调度器**整轮重跑** 67 分钟只为 3 只股票 |
| 根因 2 | 收盘后 15:38 就启动，此时 **qfq 尚未发布**（qfq 未到 5,434 只）→ 全市场 qfq 滞后 → 重算队列被 2,000 上限截断，丢弃 3,431 只 |
| 成本大头 | **月度业务概览扫描 80 分钟**（8,822 请求 × 0.5s 全局限速），比价格阶段（51 分钟）还贵 |
| 日志 | ❌ 5.2 MB / 72,867 行里**真正的运营日志只有约 115 行（0.2%）**；上一轮的降噪只覆盖了 Web 进程，子进程没生效 |
| 内存 | ❌ 峰值 7,395 MB **不是算法必需**：同一条查询把 `memory_limit` 从 8GB 降到 3GB，峰值 7.8GB → 3.5GB，耗时只 +6% |

## 1. 今天到底跑了什么

| 轮次 | 起 | 止 | 时长 | 结果 |
|---|---|---|---|---|
| 第 1 轮 | 15:38:38 | 18:06:19 | **147.7 min** | `partial`（价格失败 3 只） |
| 第 2 轮 | 18:08:38 | 19:15:27 | **66.8 min** | `partial`（末尾重试 3/3 成功，但状态没改） |

第 1 轮的时间去向：

| 阶段 | 耗时 | 说明 |
|---|---|---|
| 价格抓取 + 落库 | **51 min** | 含 15 只"新除权事件 → qfq 全历史重拉" |
| **业务概览（company_profile + business_breakdown）** | **80 min** | 4,417 只 × 2 请求 = 8,822 请求，`eastmoney_f10` 0.5s 全局限速 |
| 股票全集 + 元数据 | 2 min | |
| 补采 + indicator_ext | 2 min | |
| 技术指标重算 | 9 min | 2,000 只（被上限截断） |
| ETF 行情等 | 3 min | |

> 业务概览是**月度任务**（`config/default.yaml: business_overview_refresh_interval_days: 30`），今天正好到期，所以撞在一起。

## 2. 三只老股：守卫是对的，路径是错的

```
[WARNING] 价格全历史批量事务失败（5 只），已整批回滚，回退逐股事务:
          600801 price_daily_qfq full replace would drop history before 1994-12-12
          (local earliest 1994-01-03); keeping old data
```

| 代码 | 本地 qfq 最早 | 源侧（腾讯）最早 | 结果 |
|---|---|---|---|
| 600801 华新水泥 | 1994-01-03 | 1994-12-12 | 主路径拒绝，retry 成功 |
| 600838 上海九百 | 1994-02-24 | 1995-01-27 / 1995-02-06 | 同上 |
| 600826 兰生股份 | 1994-02-04 | 1994-12-13 / 1994-12-14 | 同上 |

- **写库守卫行为正确**：它宁可失败也不肯把 1994 年的老历史覆盖掉。实测三只现在 `qfq_min` 仍是 1994-01-03 / 02-04 / 02-24，**历史没丢**。
- **问题在调度**：这 3 只 → `retry_list` → `auto_update_is_due()` 看到"有到期重试"返回 True → **整轮重跑**。第 2 轮末尾 `重试 3 个失败任务 → 重试成功并落库 ×3 → 重试完成: 成功 3, 仍失败 0`，但整轮状态仍写 `partial`，`last_success_at` 不更新。

**建议**（按性价比）：
1. 主路径对这些"源侧历史更短"的股票直接走 **merge（保留旧历史 + 追加新行）** 而不是 fail→retry，一趟内完成；
2. `retry_tasks>0` 时**不要整轮重跑**，只执行 retry 步骤（价格域的重试与全流程解耦）；
3. retry 全部成功后把整轮状态从 `partial` 提升为 `success`（并更新 `last_success_at`）。

## 3. 收盘后启动太早：qfq 没发布就开始算

- 15:38（收盘后 38 分钟）启动时：`raw 未到 3 只 / **qfq 未到 5,434 只**`；
- 于是 `qfq_catchup_attempts_marked=5,431`，`待重算名单新增 5,431`；
- **`技术指标待重算名单超过上限 2000，丢弃最早的 3,431 只（请检查 qfq 源滞后）`**；
- 第 1 轮只重算 2,000 只；到 19:05 源侧 qfq 才追上（`qfq 未到 3 只`），第 2 轮重算 5,429 只才补齐。

**如果没有第 2 轮，剩下 3,431 只的指标会停留在旧复权价上，且不会自愈到下一个交易日。**

**建议**：`auto_update_is_due()` 的判据从"raw 到没到"改成"**raw 和 qfq 都到**"（或等到 ≥95% 股票当日 qfq 落地再启动）。现在它只看 `MAX(price_daily_raw.trade_date)`。

## 4. 日志：5.2 MB 里 99.8% 是噪音

| 类别 | 行数 | 占比 |
|---|---|---|
| 续行 / JSON 明细（业务概览逐股结果整块 `json.dumps(indent=2)`） | 44,468 | **61.0%** |
| 适配器逐请求 INFO（除 httpx） | 17,914 | 24.6% |
| httpx 逐请求 INFO | 8,890 | 12.2% |
| pandas 副本警告 | 1,152 | 1.6% |
| **其它 app 日志（真正有用的）** | **115** | **0.2%** |

上一轮降噪的**覆盖缺口**（我的锅）：

| 项 | 状态 | 原因 |
|---|---|---|
| 价格逐请求 INFO → DEBUG | ✅ 已生效（今日 0 行） | 改在 `adapters/manager.py`，子进程也走 |
| httpx INFO → WARNING | ❌ 未生效（8,890 行） | `silence_known_noise()` 只在 `app/web/main.py::run_server()` 调，**子进程 `app.cli.main` 没调** |
| pandas 副本警告 | ❌ 未生效（288 条） | 同上 |
| 业务概览逐股 JSON 整块 echo | ❌ 上一轮**没发现** | CLI 末尾把整个 report `json.dumps(indent=2)` 打进 stdout → 而 stdout 就是这个日志文件 |
| `File is already open in … (PID x)` | ❌ 噪音 | `_is_external_file_lock` 把 DuckDB 原文打进 start.log，属重试路径 |

## 5. 内存：真正元凶是 lineage 大查询，而峰值是「配置选出来的」

上一轮我判断是 `_archive_hash_mismatch_rows` 把 BLOB 拉回 Python —— **今天证伪**：

```
unverified rows (integrity_verified=FALSE) = 0     ← 那条查询扫 0 行
```

真正的内存来源（只读探针逐个 SQL 打点，进程级峰值 7,816 MB）：

| SQL | 耗时 | WS 前 → 后 | Δ |
|---|---|---|---|
| **lineage 大查询**（`valid_hashes` + `batch_hash` + `audit_hash`，5 个子查询各扫一遍 2,500 万行 `source_audit`） | **3.75 s** | 613 → 4,990 MB | **+4,377 MB** |
| `minimum_data_readiness` 主查询 | 0.75 s | 85 → 613 MB | +528 MB |
| indicator_ext 空值统计 | 0.13 s | 5,136 → 5,266 MB | +130 MB |
| lineage 第二次（另一条 CTE） | 3.28 s | 5,031 → 5,127 MB | +97 MB |

**关键实验：同一条 lineage 查询，只改 `memory_limit`：**

| memory_limit | 进程峰值 | 耗时 | 结果 |
|---|---|---|---|
| 默认（≈25 GB） | 7,121 MB | 3.74 s | 一致 |
| 4 GB | 3,768 MB | 3.47 s | 一致 |
| 2 GB | 2,378 MB | 3.53 s | 一致 |
| **1 GB** | **1,497 MB** | 4.42 s | 一致 |

全量 `build_data_quality_status`（含上面所有检查）：

| memory_limit | 峰值 | 耗时 | ready |
|---|---|---|---|
| 默认 | **7,805 MB** | 8.9 s | true |
| 3 GB | **3,525 MB** | 9.4 s | true |
| 2 GB | **2,598 MB** | 9.2 s | true |

**结论：`duckdb_memory_limit: 8GB` 是 Web 进程峰值 7.4 GB 的直接原因。降到 3GB 峰值减半、耗时只 +6%。**
`config/default.yaml` 里"4GB 在启动维护与普通请求并发时已实测 OOM"的注释来自 `executemany` 时代（KB D19，已修），**不再适用于现在**。

## 6. 其它发现

1. `release_memory()` 生效了（日志：`更新后内存归还: gc=66 回收对象, checkpoint=skipped`），但**拿不到写锁 → 只做了 gc**，CHECKPOINT 没跑。
2. **调度器触发的第二轮不做 post_update 预热**（只有主维护线程那条路径做）→ `screening_readiness_cache` 停在 18:07，而 `indicator_snapshot_fingerprint` 已到 19:08；好在读取时会校验指纹，不命中就重算（自愈但慢）。
3. 资产体检：110 findings（P1 4 / P2 46；`NULL_REASON_MISSING` 59、`FIELD_COVERAGE_LOW` 35、`ZERO_REFERENCE_ASSET` 14、`STATIC_TABLE_STALE` 2），属存量项，与本轮更新无关。
4. `corporate_action_dividend_lineage` 缺 129 只 = 从未分红/无公司行动的新股，正常披露，不阻断。

## 7. 证据索引

| 结论 | 证据 |
|---|---|
| 两轮时长与 partial | `data/logs/start.log`（15:38:37 / 18:06:52 / 18:08:37 / 19:16:01）+ `auto-update-child.log` 的 `增量更新完成: partial` |
| 3 只老股失败与 retry 成功 | `auto-update-child.log` 行 32–36、65273–65276、`重试成功并落库` ×3 |
| qfq 未到 5,434 / 重算上限丢弃 3,431 | `auto-update-child.log` 16:29:54、16:29:54.9 |
| 业务概览 80 分钟 | 16:43–18:05 区间 26,592 行全部是 `eastmoney_f10` 的 company_profile/business_breakdown + httpx |
| 日志构成 | `.planning/2026-11-28-update-and-perf-review/` 分类脚本输出 |
| 内存归因与梯度实验 | `probe_dq_sections.py`、`probe_lineage_compare.py`、`probe_data_quality_mem.py`（同目录） |
| 未验证行 = 0 | 只读探针 `SELECT COUNT(*) … integrity_verified=FALSE` → 0 |
