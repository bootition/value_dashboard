---
title: 2026-12-02 二轮复查：qfq 配额自锁（48% 市场停更 5 小时）+ 三处结构性卡死风险 + 两处"监控在骗人"
status: approved
category: reports
created: 2026-12-02
last-reviewed: 2026-12-02
audit-method: 静态锁审计（.planning/audit-stall-20261202.md）+ 两轮实跑更新 + 生产数据核对
---

# 2026-12-02 二轮复查（用户要求"检查两遍"）

> 第一遍：静态审计 + 代码走查；第二遍：实跑今天的更新并逐项核对产出的数据与日志。
> 结果是**又抓到 5 个问题**，其中"qfq 配额自锁"让 **48% 的市场数据停更 5 小时而所有信号都是绿的**。

## 0. 本轮新发现（按严重度）

| # | 问题 | 影响 | 状态 |
|---|---|---|---|
| 1 | **qfq 追平配额"当天封死"自锁** | 2,701 只（48% 市场）qfq 停在 12-01，指标基于旧复权价，**持续 5 小时**，而更新报 `success`、外部守护 8/8 OK | ✅ 已修（冷却期） |
| 2 | 更新子进程 `process.wait()` **无上限**且整个包在锁里 | 子进程一挂死 → 调度器永久失效 + 全程零日志 | ✅ 已修（心跳 + 2.5h 强杀 + 锁范围收缩 + `child-stall` 判据） |
| 3 | **16 条 `async def` 路由里跑同步 DuckDB** | 冷缓存/撞写锁时事件循环被占，**全站假死**（含 `/api/health`） | ✅ 已修（全部改 `def` + AST 规则钉死） |
| 4 | `content_epoch.bump()` 在 `.duckdb.write.lock` 块内 | 与 `exclusive_update → write_connection` 构成**有界环**（偶发 5s 卡顿 + 假失败） | ✅ 已修（移出锁块，fail-open） |
| 5 | pandas 噪音过滤器**从未生效 + 耗时拆解口径是假的** | 日志 87% 是噪音；"抓取 99%"是各线程累加、"限速 0%"恒为 0 | ✅ 已修 |

## 1. 问题 1（最严重）：qfq 配额自锁

### 现场证据链
1. **19:31 直连腾讯**抽验 5 只滞后的股票（000001/000002/000006/000007/000008）：
   源侧 qfq 末根**已经是 2026-12-02**，而库里 qfq 只到 12-01。
2. 更新日志却写：`所有非停牌股票价格已是最新，无需更新（其中 2701 只源侧 qfq 滞后，本交易日已尝试满，本轮不重扫）`
   —— 把"我们不再试了"说成了"源侧没发布"。
3. 判据（`defer_qfq_source_lag`）只认"同一 `(raw, qfq)` 水位 + 同一交易日 + 次数 ≥ `price_qfq_catchup_max_attempts`(2)"；
   而**水位只有成功落库才会前进**，落库又被"已尝试满"挡住 → **自锁**。头两轮（15:31 / 16:35，
   源侧还没发）就把配额用光，之后整天不再重试。

### 修法（`19d7bcd`）
- 尝试记录加 `at` 时间戳（`_attempt_stamp`），`load_qfq_catchup_attempts` **原样带回**
  （旧实现只挑 `raw/qfq/date/n`，会把时间戳丢掉 —— 这正是本轮 6 个测试红的暴露点）；
- `defer_qfq_source_lag` 配额用尽后再看冷却期：`age < cooldown` 才延迟，否则放行重试；
- 无 `at` 的历史记录按"已过期"处理；新旋钮 `price_qfq_catchup_cooldown_minutes: 60`。

### 实跑验证（19:44:16 → 20:04:58，20.7 分钟）
```
[增量] 价格更新完成: 成功 2383, 失败 0
[增量] qfq 追平记账: deferred_qfq_source_lag_count=0, 裁决明细={'cooldown_expired': 2383}
[增量] 2383 只技术指标已完成重算，移出待重算名单
增量更新完成: success
```
数据核对（只读）：

| 指标 | 修复前 | 修复后 |
|---|---|---|
| `price_daily_qfq` 覆盖 12-02 | **2,871**（51.4%） | **5,572**（100%） |
| raw 有 12-02 而 qfq 没有 | 2,701 | **0** |
| `indicator_snapshot` 到 12-02 | 2,871 | **5,571** |

## 2. 问题 2：更新子进程 `wait()` 无上限

审计（`.planning/audit-stall-20261202.md` H1）：`main.py:208` `process.wait()` 无 timeout，
且 `_auto_update_spawn_lock` 把整个 `wait()` 包住 → 子进程挂死时：锁不释放、调度器永久失效、
`_auto_update_child_active` 永久 True（trigger 恒 `already_running`）、**全程零日志**。

修法（`37fa627`）：心跳每 120s 一行 `更新子进程运行中: pid=… 已运行 …s（上限 9000s）`；
超 2.5h 强杀（`kill()` + `wait(30)`，returncode=-9）；`_active` 在 `finally` 无条件复位；
锁只包 `Popen`。外部守护加 `child-stall`：更新锁属主活着但子进程日志 mtime > 25 分钟不动 → FAIL。
强杀后的收尾走 `recover_interrupted_auto_update(expected_owner_pid=…)`，只在已 reap 时回收，
**绝不删活锁**（死 pid 的残锁由 PID 存活过滤，不会挡下一轮）。

## 3. 问题 3：`async def` 里跑同步 DuckDB（全站假死）

审计 D2：`_ttl_cache` 在 per-key 锁内跑 factory，调用方是 `index_dashboard` 7 条 +
`etf_strategy` 9 条 `async def`，而全仓**没有 DuckDB statement timeout** → 冷缓存时事件循环被占死，
`/api/health` 一起超时（外部守护会误判"服务挂了"）。

修法：全部改 `def`（FastAPI 自动丢线程池），连同此前手改的 4 条共 **20 条**；
`test_no_blocking_endpoints.py` 升级为 **AST 扫描式**（无 `await` + 命中 DB 调用即失败，白名单为空），
对 HEAD 旧版可命中 16 条，规则有区分力。

## 4. 问题 4：`content_epoch.bump()` 在写锁内（有界环）

`duckdb_store.py` 的 `bump()` 内部是 SQLite `BEGIN IMMEDIATE`(5s)，原在 `.duckdb.write.lock` 块内；
反向路径 `exclusive_update → write_connection` 遍布 `scripts/` → 互等满超时（偶发 5s 卡顿 + 假失败）。
修法：移到**锁释放之后**、成功提交后推进一次；`bump` 返回 None 或抛错只 WARNING（fail-open）。

## 5. 问题 5：两处"监控在骗人"

### 5.1 pandas 噪音过滤器从未生效
过滤器写的是 `"A value is being set on a copy of a slice"`，而 pandas 2.3.3 实际抛的是
**`"\nA value is trying to be set on a copy of a slice from a DataFrame."`** ——
既多了 `trying to be`，**开头还有一个换行**，前缀匹配永远命中不了。
实测一轮更新 stderr 1,103 行里 **960 行（87%）**就是它。修法：`r"\s*A value is (?:being|trying to be) set on a copy of a slice"`
+ 三条过滤器叠加（message 前缀 / FutureWarning×module=akshare.* / pandas 已在 `sys.modules` 时按 category），仍不主动 import pandas。

**验证轮实测**（20:10，85 秒）：stderr **1,103 → 144 行（-87%）**，pandas 噪音 **960 → 0**，httpx **0**。

### 5.2 价格耗时拆解百分比是假的
原输出 `总 2388.4s = 抓取 64202.0s (99%) + 写库 585.1s (1%) + 排队/限速 0.0s (0%)` ——
抓取是**各线程累加**（27 线程并发）不可比，"排队/限速"结构上恒为 0（等待本来就含在抓取区间里）。
修法：`base._wait_rate_limit` 累计**实际睡掉的**限速秒数（限速行为未改）；`prices_step` 存区间并集，
输出改为 `总 = 抓取(墙钟) + 写库(墙钟) - 重叠 + 其它`，限速等待单列并**显式标注重叠**。
实跑新格式：
```
总 1138.1s = 抓取(墙钟) 963.4s/85% + 写库(墙钟) 633.2s/56% - 抓取×写库重叠 460.4s/40% + 其它 1.9s/0%；其中限速等待 …（已含在抓取区间内）
```

## 6. 两遍检查都做了什么

| 遍 | 内容 | 产出 |
|---|---|---|
| 第一遍（静态） | 锁清单（线程锁/文件锁/DB 锁）+ 无超时阻塞调用清单 + `async def` 扫描 + pytest 卡死复现尝试 | `.planning/audit-stall-20261202.md`（405 行）；发现 H1/H2/D2/F7 四条结构性风险 |
| 第二遍（实跑） | 19:31 一轮（发现 qfq 卡住）→ 19:44 一轮（验证冷却期修复，2,383 只回补）→ 20:10 验证轮（85s，噪音 -87%） | 数据 2,871→5,572 覆盖；日志 1,103→144 行 |

## 7. 验证汇总

| 项 | 结果 |
|---|---|
| ruff（本次全部改动文件） | All checks passed |
| 新增/更新测试 10 个文件 | **108 passed** |
| 相关回归（index_dashboard/etf_strategy/write_lock/content_epoch/readiness） | **155 passed** |
| qfq 域回归 | **233 passed** |
| 反返工门禁 | 通过（10 组） |
| 生产数据 | raw 5,572 / qfq **5,572**（12-02），qfq 滞后 **0**，指标快照 5,571 |
| 日志噪音 | 1,103 → **144** 行/轮；pandas 0；httpx 0 |

## 8. 遗留项收口（2026-12-02 晚补做）

原来列了三条"留待后续"，用户要求"查出来的问题修复完成没有，没搞赶紧搞"，已全部收口：

| 原遗留 | 结论 | 证据 |
|---|---|---|
| `update.duckdb_memory_limit` 仍 8GB | **实测后决定保持 8GB** | 用 `scripts/measure_memory.py --name python --interval 1` 全程采样一次真实更新（81.9s）：更新子进程 **WS 峰值 4,152 MB / 私有峰值 5,011 MB**。8GB 给 2× 余量；子进程跑完即退，压低预算只会换来 spill 与变慢，收益为负。采样 CSV 在 `.planning/child-mem-*.csv` |
| 仓库没有任何 pytest 超时 | ✅ **已加（零依赖）** | 新增 `tests/support/hang_guard.py`（`threading.Timer` + `faulthandler.dump_traceback(all_threads=True)` + `os._exit(97)`），`tests/conftest.py` 的 `pytest_runtest_protocol` 给每条用例套上；默认 **300s**，`VD_TEST_TIMEOUT=0` 关闭。5 条单元测试（到点开火 / cancel 不开火 / 0 表示关闭 / 默认退出码 97 / 环境变量解析） |
| `baostock_adapter` 持锁跑网络 IO、`duckdb_store` 两条 `continue` 绕过 30s deadline | ✅ **已修** | ①`DuckDBStore._write_lock` 的超时检查移到**循环顶部**（`continue` 再也绕不过），并删掉 except 分支里那份，避免两处漂移；②`BaoStockAdapter` 改用 `_fetch_lock.acquire(timeout=剩余预算)`（默认 120s，`close()` 5s），拿不到就按 deadline 语义返回空结果，`finally` 保证 release。3 条结构断言测试（`tests/regression/test_no_unbounded_waits.py`） |

今天更新轮次总计 **18 轮**（含 4 次手动验证轮）；qfq 修复后同一形态只需一次 ≤60 分钟冷却期的重试即可收敛。

## 9. 巡检发现的第 6 个问题：守护脚本自己的假红（`8c43215`）

20:14 我自己跑 `watch_service.py` 复核时，**同一份报告自相矛盾**：

```
OK    child-stall    更新锁不存在（或属主已死），没有更新子进程在跑
WARN  update-cycle   日志里有一轮没有收尾记录…（改为 WARN 之前是 FAIL）
FAIL  update-progress 更新运行中但日志已 32.0 分钟没动：有进程但没进展
```

原因：我手动跑的三轮更新把日志写到 `manual-update-*.log`，而 `auto-update-child.log` 里
最后一轮（19:39:42 起）在我停服务时被杀掉，**永远不会有"完成"那一行** —— 于是按日志
文案推断"还在跑"。

修法：新增 `_lock_truth()`，**更新锁（属主 PID 存活）才是"是否在运行"的唯一真相**，
日志只用于判断进展/耗时（只 stat + 读 pid 文本 + 问进程存在，绝不打开 DuckDB）：
- `update-cycle`：有"开始"没"完成"但无锁 → **WARN**（"视为已结束（被强杀/崩溃）"）；
- `update-progress`：无锁 → OK 跳过；
- 两条既有用例补上真实更新锁；"无进展"现场会同时点亮 `update-progress` 与 `child-stall`
  —— 断言改为 `fail == 2` 并注明**这是刻意的冗余**（一条看日志、一条看锁+日志）。

修完实测：`SUMMARY: ok=8 warn=1 fail=0`，唯一那条 WARN 是"被强杀那轮缺收尾记录"，
可解释、可行动。
