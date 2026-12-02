---
title: 2026-12-02 值守事故与五项修复（外部守护 / health 语义 / qfq 退避 / 启动门禁 / 日志守护自愈）
status: approved
category: reports
created: 2026-12-02
last-reviewed: 2026-12-02
audit-method: 主控 5 分钟级巡检 + 6 个子 agent 并行修复 + 生产重启验证 + 计划任务实跑
---

# 2026-12-02 值守事故与五项修复

> 用户要求"派子代理去干活、你定时监督"，并指出"现在进程卡死运行一天你都不知道"。
> 本次把"发现异常"从靠人看变成**应用内自检 + 外部计划任务**双层机制。

## 0. 今天真正发生了什么（巡检实录）

| 时间 | 事件 |
|---|---|
| 10:00:57 | 为上线日志守护重启服务 → 10:01:54 无条件起了一轮更新，**13.9 分钟**（`价格更新完成: 成功 2`，其余全是外围全流程） |
| 15:31:59 → 16:24:31 | 收盘后首轮更新，52.5 分钟，`partial`（qfq 尚未发布） |
| 16:29:49 → 16:29:55 | **retry-only 快路径 6 秒**收掉 1 只重试（reports/200 的修复生效） |
| 16:35:09 → 17:20:42 | **又一个整轮 45.6 分钟**：重抓 5,430 只 raw+qfq，qfq 覆盖率一分没涨（源侧没发布） |
| 17:20 → 18:37 | 每 5 分钟一轮短周期，累计跑到**第 14 轮**；qfq 覆盖率停在 **2,871 / 5,572（51%）** |
| 17:58 / 更新期间 | `/api/health` 返回 **503** —— "正在正常更新"与"进程挂了"无法区分 |
| 17:20–18:37 | 我派的 4 个子 agent 里有 3 个**卡在 pytest 上 40+ 分钟**（无输出、无文件改动），被巡检发现后强制终止 |
| 17:27:28 | 应用内日志守护**误报**一次"链路失效"（按文件字节数判定），装上兜底 handler 后再不卸载 → 双写两份日志 |

## 1. 五项修复

### 1.1 外部服务守护（新增，回答"卡死一天没人知道"）
- `scripts/watch_service.py`：**零依赖 8 项只读体检** ——
  `health`（200=OK、503=WARN、连不上=FAIL）· `heartbeat`（>12 min FAIL）·
  `fallback-log`（存在=WARN）· `update-cycle`（运行中 >240 min FAIL）·
  `update-progress`（**更新中但子进程日志 >20 min 不动 = FAIL**，最难发现的那种卡死）·
  `disk`（<10 GB WARN）· `process`（8765 反查 PID）· `log-stall`（两份日志都 >15 min 不动 WARN）。
  一行一条 + `--json` + 追加 `data/logs/watchdog.log`（>5 MB 自截断留 1000 行）+ `--fix`（默认关，仅 health 连不上时重启）。
- `scripts/register_watchdog_task.ps1`：注册 Windows 计划任务 **每 5 分钟**跑一次（幂等；本机 Win10 拒绝 `TimeSpan::MaxValue`，自动降级 `P3650D`；`-DryRun`/`-Unregister`）。
- `docs/runbooks/service-watchdog.md`：8 项含义、阈值、为什么"503 只记 WARN"。

### 1.2 `/api/health` 语义修正
**进程能应答就 200**；"正在更新/读接口降级"改为
`status="degraded"` + `degraded_reasons=["auto_update_running" | "db_locked" | "readiness_checking"]`
+ `auto_update.elapsed_seconds`。只有"双库探针读不出且没有任何写窗口可解释"才沿用 503。
写窗口内**不做** DuckDB 探针（读连接退避要 5 s，会把健康检查拖成秒级）。

### 1.3 qfq 退避（停止收盘后反复跑整轮）
`auto_update_due_reason()` 把"该跑"拆成 `retry | raw | qfq | ""`：
- `retry`（有到期重试）→ 整轮；`raw`（raw 覆盖不足）→ 整轮；
- **`qfq`（raw 已齐、源侧 qfq 未发布）→ 不起整轮**，调度器按 **15 → 30 → 60 分钟**递增退避重试源侧；
- `""` → 不跑，并把退避状态复位。

证据：修复前 15:31–17:20 两个整轮共 **98 分钟**，qfq 覆盖率从 51% 涨到 51%（**零收益**）。

### 1.4 启动门禁
`_should_run_startup_update()`：旧行为"只要启用就无条件跑一轮"，实测白跑 13.9 分钟。
现在同样走 `auto_update_due_reason()`：`""`/`qfq`/关闭暂停 → 不跑；`raw`/`retry` → 跑；
**判据自身抛异常 → 跑**（宁可多跑一轮，也绝不因为判据出错就不再更新）。

### 1.5 日志守护自愈
心跳带 `seq=<n> at=<ts>` 唯一标记，写完 flush 后**回读文件末尾 256 KB 验证内容**（原按文件字节数判定 → 17:27 误报）；
兜底 handler **可卸载**：恢复后自动摘除并记 `[日志链路恢复] 已卸载兜底 handler`，不再双写两份文件。

## 2. 验证

| 项 | 结果 |
|---|---|
| 新增/扩充测试 5 个文件 | **60 passed** |
| 相关回归 `-k "(auto_update or scheduler or web_composition or release_entrypoint or data_status or summary or prices or price_step or update_prices) and not getsource"` | **140 passed** |
| `scripts/check_rework_guards.py` | 通过（10 组） |
| 前端 `npm run lint` | 无告警 |
| **生产重启**（18:40:08） | 新 PID 159384；`[heartbeat] pid=159384 seq=1 at=…`；`/api/health` → **200** `{"status":"ok","degraded_reasons":[],"auto_update":{"running":false}}` |
| **启动门禁实跑** | `自动更新到期(qfq)：raw=99.8% 已达标，qfq=51.4% 未达标 → 源侧滞后` → `启动时不跑更新子进程` **（不再白跑 13.9 分钟）** |
| **计划任务实跑** | `Start-ScheduledTask` → `LastTaskResult=0`；`watchdog.log` 最新一条 **8/8 OK，fail=0**（health 200 / heartbeat 2.7 min / fallback 不存在 / disk 113.3 GB / process pid=159384） |

## 3. 值守机制现在长什么样

```
每 5 分钟（Windows 计划任务 ValueDashboard-Watchdog）
  └─ scripts/watch_service.py  ── 8 项体检 → data/logs/watchdog.log（一行一 JSON）
       ├─ FAIL: health 连不上 / 心跳 >12min / 更新中超 4h / 更新中日志 >20min 不动 / 进程不在
       └─ WARN: health 503 / app-fallback.log 存在 / 磁盘 <10GB / 两份日志 >15min 不动

应用内（每 5 分钟）
  └─ start_log_watchdog: [heartbeat] pid=… seq=… at=… threads=… → 回读验证 + 失效切盘 + 恢复自愈
```

## 4. 仍然存在的风险（如实记录）

1. **qfq 依赖源侧**：18:41 实测 raw 99.8%、qfq 51.4%，腾讯当天还没发布 qfq。系统会按 15/30/60 分钟退避重试，
   最长 1 小时内会再试；**在那之前 2,700 只的指标仍基于旧复权价**（`warning_codes` 已带 `FIELD_COVERAGE_DROP` 披露）。
2. **`update.duckdb_memory_limit` 仍是 8GB**（子进程预算未实测，见 reports/198 §3）。
3. **子 agent 会卡在长测试上**：今天 3 个 agent 卡了 40+ 分钟（pytest 无输出），是巡检发现后强杀的；
   以后再派任务，工单里要显式给"单条测试命令的 timeout"。
4. **`price_age_days` 等口径**在北京时间 00:00–08:00 与 UTC 不同天，已在代码注释里说明，未改。
