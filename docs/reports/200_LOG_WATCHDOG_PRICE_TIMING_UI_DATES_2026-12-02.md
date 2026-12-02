---
title: 12-01 审计三项问题的修复（日志链路守护 / 价格阶段分段计时+轮转阈值 / 状态页日期兜底）
status: approved
category: reports
created: 2026-12-02
last-reviewed: 2026-12-02
audit-method: reports/199 结论 → 3 个并行 worker 定点修复 → 定向回归 221 例 + 前端 253 例 + 事故复现 → 服务重启验证
---

# 12-01 审计三项问题的修复（2026-12-02）

> 依据 `reports/199` 的三个问题，用户要求"查出问题就赶紧修，不用等"。三项全部落地并已在运行中的服务上验证。

## 0. 一页结论

| # | 问题（reports/199） | 修法 | 验证 |
|---|---|---|---|
| 1 | Web 进程 22:59:38 后**彻底停止写日志**（服务正常，75 分钟 0 字节） | ①`start_log_watchdog()`：5 分钟心跳 + 写后校验 + 失效自动切 `app-fallback.log`；②摘掉 `release_memory()` 调用点（时间上唯一嫌疑，且永远 `checkpoint_skipped`） | 子进程事故复现（关掉 fd 2）→ start.log 冻结、fallback 正常记录并留 `[日志链路失效]`；服务已重启，日志/心跳正常 |
| 2 | 价格吞吐三日连续下滑 4.80→3.33→2.60 req/s（上限 5.00），瓶颈无法归因 | ①价格阶段**分段计时**（抓取/写库/排队·限速），结束时打一行拆解；②归档热表轮转阈值 5GB/100k → **2GB/40k**（假设驱动、可回滚） | 9 个新用例；实跑输出见 §2 |
| 3 | 状态页横幅「价格截至 —」，API 却是对的 | ①`_lightweight_summary` 用一条 SQL 补四个真实日期；②`readiness.checking=True` 消矛盾；③前端三级兜底，**不再显示 `—`** | 5 个新用例 + 前端 253 例 + 重新构建 |

## 1. 问题 1：日志链路守护

### 机制
`app/core/log_setup.py::start_log_watchdog(start_log_path, interval=300, fallback_path=None)`（`run_server()` 启动）：

1. 记录 `start.log` 字节数 `before`；
2. `logger.info("[heartbeat] pid=%s threads=%s 运行中")`，**写完遍历 root handlers 显式 `flush()`**（逐个 try/except）；
3. 再取 `after`：**`after <= before` 即判定"stderr→文件 这条链路已死"** →
   - 给 root 挂 `RotatingFileHandler(data/logs/app-fallback.log, 20MB × 2)`；
   - 留 `[日志链路失效] … before=… after=… 请检查 fd 2 是否被关闭`；
   - 心跳改由兜底文件承接，之后每 30 分钟最多复报一次。

线程名 `vd-log-watchdog`、daemon、幂等、全 try/except —— 守护线程出错绝不影响主服务。

### 为什么还要摘掉 `release_memory()`
22:59:38 最后一行正是它的日志；隔离复现（`gc → CHECKPOINT → gc`）**不复现**，所以它是"未经证实的时间嫌疑"。
而它在 Web 进程里**永远只能 `checkpoint_skipped`**（持只读连接时拿不到写锁），实际只剩一次 `gc.collect()`，
收益≈0。于是：**调用点删除**（换成 `gc.collect()` + 注释说明二分意图），**方法本身保留**供手动使用。
若下次更新日志仍中断，嫌疑即被排除，可随时装回。

### 事故复现（证明修法真的有效）
子进程 `2>>start.log` 后 `os.close(2)` 指向 devnull：
- 修复前行为：`start.log` **冻结在 411 字节 / 4 行**；
- 修复后：`app-fallback.log` 严格 UTF-8 可解码，含 **1 条 `[日志链路失效]` + 6 条 `[heartbeat]`**，进程存活。
反向验证：把"显式 flush"摘掉，心跳用例立刻翻转为"误判链路死并装 fallback" —— 证明用例能失败、不是空跑。

## 2. 问题 2：价格阶段分段计时 + 轮转阈值

### 计时
`PricePhaseTimer`（`threading.Lock` + float）在 `_run_price_pipeline` 建；抓取在 `fetch_adjust` 内紧包
`adapter_mgr.fetch`，写库紧包 `_persist_price_batch`；步骤结束时（紧跟 `价格更新完成` 那行）输出：

```
[增量] 价格阶段耗时拆解: 总 5338.8s = 抓取 xxxx.xs (xx%) + 写库 yyyy.ys (yy%) + 排队/限速 zzzz.zs (zz%)；
        折算 62.65 只/分（2.09 req/s，上限 5.00）
```
上限从适配器实配速率读（0.2s → 5.00 req/s），读不到回落常量。**只包 IO，不改并发/限速/业务。**

口径边界（不夸大）：抓取段含适配器内部的限速等待，所以"排队/限速"是**下界**；并发>1 时抓取为各线程
之和、可能大于墙钟，差额按 0 收口；适配器抛异常的请求与被 wait 超时遗弃的 future 不计入抓取。

### 轮转阈值
`_RAW_ARCHIVE_ROTATE_BYTES 5GB → 2GB`、`_RAW_ARCHIVE_ROTATE_ROWS 100k → 40k`（31 天不变）。
属**假设驱动、可回滚**：热表 4.83GB 与吞吐下滑同向，但合成实验（PK+20KB BLOB，5k/20k/50k 行）
单行提交 5.4/9.1/6.2 ms **未复现**该机制。下次更新吞吐回升即验证，否则用上面的拆解继续定位。

## 3. 问题 3：状态页日期

- 后端 `_lightweight_dates()`：**一条** SQL 取四个单列 MAX（`price_daily_raw.trade_date` +
  `balance_sheet/income_statement/cash_flow.report_date`），任何异常回落 `{}`（占位摘要绝不 500）；
  `readiness["checking"] = True` 显式置位，消除"ready=True 且 checking=True"的矛盾。
- 前端 `researchableDescription` 三级兜底：完整摘要 `dates` → `price_freshness.price_latest_date`
  → 「正在核对数据：价格与财报报告期统计中…」。**`—` 不再被当作业务事实展示。**

## 4. 验证

| 项 | 结果 |
|---|---|
| `ruff check`（8 个改动/新增 py） | All checks passed |
| 新增/扩充后端测试 3 个文件 | **31 passed** |
| 相关回归 `-k "(prices or price_step or update_prices or data_status or summary or log_setup or web_composition or release_entrypoint or archive or rotate) and not getsource"` | **221 passed** |
| 反返工门禁 RG1–RG10 | 通过 |
| 前端 `npm run lint` / `npm run test` | 无告警 / **253 passed（38 文件）** |
| 前端构建 | `✓ built in 7.51s`，产物 `DataStatusPage-B3BWqVX7.js`，`/api/health` 的 `frontend_build` 已变 |
| 服务重启（12-02 10:00:57） | 启动正常；`日志链路守护已启动：心跳每 300.0s`；启动体检 **1.6s**；`/api/data-status/summary` 返回真实 `dates` |

## 5. 上线后观察清单

| 观察点 | 期望 |
|---|---|
| `data/logs/start.log` | 每 5 分钟一条 `[heartbeat] pid=… threads=…` |
| `data/logs/app-fallback.log` | **不存在**（存在即说明链路死过一次，文件里会有 `[日志链路失效]` 与时间） |
| 下一次更新日志 | 出现 `价格阶段耗时拆解: 总 … = 抓取 … + 写库 … + 排队/限速 …` |
| 价格吞吐 | 若轮转阈值是主因，应从 2.60 回到 4.5+ req/s；否则由拆解行指出真正的段 |
| 状态页横幅 | 任何时候都不再出现「价格截至 —」 |
| 更新收尾 | 不再有 `更新后内存归还` 这一行（调用点已摘），改为 `gc.collect()` |
