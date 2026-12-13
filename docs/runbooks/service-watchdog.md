---
title: 外部服务守护（ValueDashboard-Watchdog）运行手册
status: approved
category: runbooks
created: 2026-12-02
last-reviewed: 2026-12-13
---

# 外部服务守护（ValueDashboard-Watchdog）运行手册

> 事故背景：`reports/199` §1 —— 2026-12-01 22:59:38 起 Web 进程**彻底停止写日志**，
> 75 分钟无人发现；2026-12-02 更新子进程 16:35:09 起跑、45 分钟+ 才收尾，期间
> `/api/health` 一直 503。
> 应用内已有 `start_log_watchdog()`（每 5 分钟写 `[heartbeat]`，见 `app/core/log_setup.py`），
> 但它**跑在应用进程里**：应用自己死了就没人报。所以判活必须来自**进程外**——
> 这就是本手册的对象：`scripts/watch_service.py` + 计划任务 `ValueDashboard-Watchdog`。

## 0. 一句话

计划任务每 **5 分钟**拉起一次 `scripts/watch_service.py`（单次、零依赖、**只读**），
有任何 FAIL 或报告持久化失败就以**退出码 1** 结束；每次结论追加一行 JSON 到
`data/logs/watchdog.log`，并原子替换供 Web 读取的 `data/logs/watchdog-latest.json`。

## 1. 安装 / 卸载 / 验证

```powershell
# 安装（幂等：重复跑＝覆盖，不会堆出第二个任务）
pwsh -NoProfile -File scripts/register_watchdog_task.ps1

# 只想看看会注册成什么样，不碰任务计划程序
pwsh -NoProfile -File scripts/register_watchdog_task.ps1 -DryRun

# 卸载
pwsh -NoProfile -File scripts/register_watchdog_task.ps1 -Unregister

# 立刻跑一次 + 看结果（LastTaskResult: 0=无 FAIL，1=有 FAIL）
Start-ScheduledTask -TaskName ValueDashboard-Watchdog
Get-ScheduledTaskInfo -TaskName ValueDashboard-Watchdog
```

手动体检（不经过计划任务，直接看人话）：

```bash
.venv/Scripts/python.exe scripts/watch_service.py            # 一行一项 + SUMMARY
.venv/Scripts/python.exe scripts/watch_service.py --json     # 结构化，给告警接入用
.venv/Scripts/python.exe scripts/watch_service.py --help     # 全部参数与默认值
```

退出码：**无 FAIL 且报告写入成功 → 0；有 FAIL 或任一报告写入失败 → 1**。
WARN 单独出现时不影响退出码，但会进入 latest 的 `issues`，使 `health=degraded`。

### 注册脚本里几个刻意的选择

| 选择 | 为什么 |
|---|---|
| 解释器默认 `.venv\Scripts\pythonw.exe` | 每 5 分钟跑一次，`python.exe` 会闪黑窗；`pythonw` 无窗口，证据落在 `watchdog.log`、`watchdog-latest.json` 与 `LastTaskResult`。要调试输出就 `-PythonPath .venv\Scripts\python.exe` |
| 触发 `-Once -At (Get-Date)` + `-RepetitionInterval 5min` + `-RepetitionDuration [TimeSpan]::MaxValue` | "从注册时刻开始、5 分钟一次、永不结束" 的标准写法 |
| `MaxValue` 失败自动降级 `3650 天 → 30 天` | **本机 Win10 实测**：`MaxValue` 被任务计划程序拒绝——`任务 XML 包含格式不正确或超出范围的值。(10,42):Duration:P99999999DT23H59M59S`。降级后 `Repetition = PT5M / P3650D`，语义等价于"一直重复"；**重跑一次安装脚本即续期** |
| `-RunLevel Limited` + 当前用户 Interactive | 守护是只读体检，不需要提权；只在用户登录时跑（个人研究工具的取舍，见 §7） |
| `-ExecutionTimeLimit 10 分钟` + `MultipleInstances IgnoreNew` | 守护自己卡住时被杀掉，且不会堆出第二个实例（真实教训：`reports/149` 那次是"没人删"把盘写满） |
| 工作目录 = 仓库根 | 脚本里的相对默认路径（`data/logs/...`）才对得上 |
| `.ps1` 保持 ASCII-only | Windows PowerShell 5.1 按 OEM 代码页读取无 BOM 的 `.ps1`，中文会变乱码甚至破坏解析（`start.bat` 出于同样理由只写 ASCII）。中文说明就放本手册 |

## 2. 9 项检查：看什么、为什么、阈值在哪

| # | 检查 | 判据 | 阈值参数（默认） |
|---|---|---|---|
| 1 | `health` | `GET http://127.0.0.1:8765/api/health`，超时 10s。**200=OK / 503=WARN / 连不上或超时=FAIL** | `--health-url`、`--health-timeout 10` |
| 2 | `heartbeat` | **两份日志里最新的一条** `[heartbeat]`（`start.log`，链路断了则看兜底 `app-fallback.log`）距今 **> 12 分钟 → FAIL**（说明应用内日志守护也停了）；一行心跳都没有 → FAIL | `--heartbeat-stale-min 12` |
| 3 | `fallback-log` | `data/logs/app-fallback.log` **存在 → WARN**，附末 5 行；并判读心跳落在哪份文件（在 `start.log`＝主链路已恢复，在兜底＝主链路仍不可用） | 无 |
| 4 | `update-cycle` | 最后一次 `开始增量更新` 晚于最后一次 `增量更新完成` = **运行中**；已跑 **> 240 分钟 → FAIL**（卡死/长跑），否则 OK 并报已跑时长 | `--max-cycle-min 240` |
| 5 | `update-progress` | 更新运行中时，`data/logs/auto-update-child.log` 的 **mtime 距今 > 20 分钟 → FAIL**（有进程但没进展——最难发现的那种卡死） | `--progress-stale-min 20` |
| 6 | `child-stall` | **更新锁还在**（`data/.value-dashboard.update.lock` 或 `data/.locks/db-write.lease.json`，且属主 PID 活着）**且** `auto-update-child.log` 的 **mtime 距今 > 25 分钟 → FAIL**。文案直读："更新子进程在跑但 25 分钟没有任何输出" | `--child-stall-min 25` |
| 7 | `disk` | `data/` 所在盘剩余 **< 10 GB → WARN** | `--min-free-gb 10` |
| 8 | `process` | `--pid` 指定，或用 `GetExtendedTcpTable` 反查 8765 端口的 LISTENING PID、`OpenProcess` 查存活（纯 ctypes，不起子进程）；PID 不存在 → FAIL | `--pid`、`--port 8765` |
| 9 | `log-stall` | 两份日志（`start.log` / `app-fallback.log`）里**最新**的那份 mtime 距今 **> 15 分钟 → WARN**（日志停摆的旁证） | `--log-stall-min 15` |

**`child-stall` 与 `update-progress` 的分工**（2026-12-02 audit H1）：

- `update-progress` 先看**日志文本**——最后一次"开始增量更新"之后有没有
  "增量更新完成"——再叠 mtime；子进程的文案一改口径，或者卡在还没写"开始"之前，
  这条判据就失效。
- `child-stall` 只看两件硬事实：**更新锁还在**（属主 PID 活着，等价于 app 侧的
  `update_lock_active`）与 **`auto-update-child.log` 的 mtime**，一行日志都不解析。
  它抓的是"锁在、进程活着、但再也不输出"——父进程 `process.wait()` 永不返回的那种卡死。
  锁文件是崩溃残留（属主 PID 已死）时**不算**在跑，避免强杀后 TTL 租约残留造成两小时假红。
- 锁文件只做 `stat` + 读 pid，**不打开 `data/` 下的任何库**（守护的只读边界不变）。

**第 9 项为什么单独存在**：`heartbeat` 看的是"心跳行的时间戳"，`log-stall` 看的是
**文件本身还写不写**。两者覆盖的故障面不同——旧构建没有心跳行、或者日志链路整条死掉时，
`log-stall` 还能说话。它刻意只给 WARN：同一个事件不要被算两次 FAIL（FAIL 留给 `heartbeat`）。

**证据口径**：每项都带可复核的 evidence（路径、时间戳、毫秒/分钟数、返回体、末 5 行等），
`--json` 里能直接看到；人话模式把它压进同一行。

## 3. 我们**故意**把 503 当 WARN 的理由

更新子进程启动后会持有 DuckDB 写锁；此时 Web 进程的 `SELECT 1` 探针读不到连接，
`/api/health` 只能抛 503（`app/web/main.py::health_check`）。2026-12-02 那次 45 分钟的更新
**全程 503，但服务进程一直活着**——只有读接口降级，这是**已知行为，不是服务死了**。

把它当 FAIL 的代价是具体的：

1. 每次更新期间每 5 分钟一次**假告警**，人很快就学会无视；
2. 配合 `--fix` 会**每 5 分钟重启一次服务**，直接打断正在跑的更新——比故障更糟。

所以约定是：

- **503 = WARN**：进日志，人知道"在更新"；
- **连不上 / 超时 = FAIL**：这才是"服务死了"；
- 想判"更新是不是卡住"，用 `update-cycle`（跑太久）、`update-progress`（日志文本没进展）
  和 `child-stall`（锁还在 + 日志 mtime 停更），**不要**用 health 状态码来判断。

### 3.1 兜底日志与心跳的关系（2026-12-02 17:27 现场）

当晚 17:27:28 应用内的 `start_log_watchdog()` 判定"链路失效"（`before=after=4329755`）
并装了 `app-fallback.log`；**但 `start.log` 之后又继续正常写**——也就是说那是一次瞬时的
字节数未增长，属于**假阳性**。这给外部守护留下两个坑，本脚本按下面的方式绕开：

- `fallback-log` 存在只说明"**死过**"，不说明"**还没恢复**"。所以 WARN 里会顺带判读心跳落在
  哪份文件：仍在 `start.log` → "主链路看起来已恢复"；已在兜底 → "主链路仍不可用"。
- `heartbeat` / `log-stall` 都按"两份日志里最新的那份"判定。否则一旦应用装了兜底 handler
  且心跳改落兜底，死盯 `start.log` 会让一个活得好好的进程**永久 FAIL**（狼来了）。

另外实测：兜底文件里目前只有 `WARNING`/`ERROR` 行，没有 `[heartbeat]`（心跳是 `INFO`）。
所以当真出现"日志链路彻底死掉"时，`heartbeat` 会正常 FAIL——这正是我们要的真阳性。

## 4. 阈值怎么调

一次性覆盖（排查时最常用，不改任何文件）：

```bash
# 正在跑长更新，临时放宽
.venv/Scripts/python.exe scripts/watch_service.py --max-cycle-min 600 --progress-stale-min 40

# 只连一下 health
.venv/Scripts/python.exe scripts/watch_service.py --health-only
```

永久改：改 `scripts/watch_service.py` 里对应参数的 `default=`（单一来源），或在计划任务的
Action 参数后追加 `--max-cycle-min 600` 之类（`-DryRun` 会打印出实际的参数）。

阈值怎么选：

| 参数 | 依据 |
|---|---|
| `--heartbeat-stale-min 12` | 心跳每 5 分钟一行，12 分钟＝**漏 2 拍**才算死（避免一次 GC/停顿就报警） |
| `--progress-stale-min 20` | 正常更新的子进程日志是秒级/分钟级在动；20 分钟不动基本只剩"卡住" |
| `--child-stall-min 25` | 更新锁在 = 有写窗口；子进程日志 25 分钟一个字节不写，已远超正常阶段间隔。父进程侧 `process.wait()` 的硬上限是 **9000s（2.5h）**，到点会强杀——本判据比它早 2 小时报警，给人留出介入时间 |
| `--max-cycle-min 240` | 历史整轮增量更新最长约 45–60 分钟（`reports` 里 16:35→17:20 那次 45.5 分钟），4 小时＝明显异常 |
| `--log-stall-min 15` | 心跳 5 分钟一行，3 拍不写才 WARN |
| `--min-free-gb 10` | 磁盘满会先炸恢复流程（见 `reports/149`），10 GB 是留给人反应的时间 |

## 5. `watchdog.log` 与 `watchdog-latest.json` 在哪、长什么样

### 5.1 追加流水：`watchdog.log`

- 位置：**`data/logs/watchdog.log`**（一行一个 JSON）。
- 字段：`ts`（结论时间）、`action`（`null` / `restart` / `restart-failed`）、`detail`、
  `summary`（ok/warn/fail/total）、`checks`（9 项的 OK/WARN/FAIL 一览）、`messages`（每项一句话）。
- 自截断：**超过 5 MB 时只保留最后 1000 行**（`--watchdog-log-max-bytes` /
  `--watchdog-log-keep-lines`）——守护自己不能把盘写满。
- 纯观察不落盘：`--no-write-log` 同时关闭这份流水和下面的 latest 快照。

```bash
tail -n 3 data/logs/watchdog.log                       # 最近三次结论
grep -c '"fail": 0' data/logs/watchdog.log             # 健康的次数
grep -v '"fail": 0' data/logs/watchdog.log | tail -5   # 有 FAIL 的几次
```

### 5.2 最新事实：`watchdog-latest.json`

- 默认位置：**`data/logs/watchdog-latest.json`**。隔离测试可用
  **`VD_WATCHDOG_LATEST_PATH`** 覆盖；测试不得省掉隔离路径而写正式日志。
- 默认每轮完整检查后，先在同目录写随机 `*.tmp` 文件，`flush + fsync` 关闭后再用
  `os.replace` 原子替换。Web 不会读到半份 JSON；失败时清理临时文件并保留上一份。
- `--health-only` 只做单项临时排查，**不覆盖**完整 latest：否则未检查的八项会被伪装成健康。
- 完整 schema 如下；顶层只有这六个字段，`schema_version=1` 的读取方不得另猜字段含义：

| 字段 | 契约 |
|---|---|
| `schema_version` | 固定整数 `1` |
| `check_at` | 本轮检查时间，格式 `YYYY-MM-DD HH:MM:SS`，本地 naive；Web 按 Asia/Shanghai 解释 |
| `health` | 任一 WARN/FAIL 都是 **`degraded`**；只有所有已运行检查均 OK 才是 **`healthy`** |
| `issues` | WARN/FAIL 原样列表，每项都有 `name/status/message/evidence`；不是只保留 FAIL |
| `action` | `null` / `restart` / `restart-failed`，对应本轮 `--fix` 结果 |
| `source` | 固定字符串 `watch_service.py` |

```json
{
  "schema_version": 1,
  "check_at": "2026-12-13 12:00:00",
  "health": "degraded",
  "issues": [
    {
      "name": "health",
      "status": "WARN",
      "message": "HTTP 503 更新中/降级（已知行为，不算服务死亡）",
      "evidence": {"http_status": 503}
    }
  ],
  "action": null,
  "source": "watch_service.py"
}
```

**陈旧不是健康**：latest 是“最后一次成功写入的事实”，不是“此刻一定健康”。Web 必须校验
schema、解析与 `check_at` 的新鲜度；缺文件、坏 JSON、未知 schema 或超过当前约定的
15 分钟（三轮计划任务）都要显式返回 `unknown/stale/error`，**不得拿旧 `healthy` 或
`last_success_at` 冒充当前健康**。展示使用固定降级区域即可，不新增侵入式弹窗。

latest 写失败时，脚本向 stderr 打 `FAIL persistence`、JSON 输出增加
`persistence_errors`、流水条目增加 `latest_report_error`，并以退出码 1 告警；原九项检查的
状态和计数不被篡改。因为上一份 latest 会被保留，Web 的陈旧判定是最后一道防线。

## 6. `--fix`（默认关闭）

- 只有当 `health` 为 **FAIL（连不上）** 时才动作：用 `start.bat` 以 detached 方式拉起服务，
  并在 `watchdog.log` 与完整 latest 快照记 `action=restart`；拉起失败记
  `action=restart-failed`，详细原因仍在流水的 `detail`。
- **503 永不触发**（理由见 §3）；其它检查项再红也不触发（进程都在，重启只会打断更新）。
- 幂等性靠 `start.bat` 自己：它启动前会先探 health，服务已在时只开浏览器，不会起第二个实例。
- 目前计划任务里**没有**启用（先只报告）。要启用就在 Action 参数后加 `--fix`，再 `-DryRun` 确认。

## 7. 现场实录（2026-12-02 只读跑，不重启、不写库）

**17:24 —— 全绿的一次**

```text
# watch_service 2026-12-02 17:24:35  http://127.0.0.1:8765/api/health
OK    health          HTTP 200 status=ok version=0.1.0 build=d40e68c7
OK    heartbeat       最后心跳 3.6 分钟前（阈值 12 分钟）pid=140600
OK    fallback-log    不存在（健康状态）：app-fallback.log
OK    update-cycle    未运行；最近一次更新耗时 45.5 分钟（2026-12-02 16:35:09 → 2026-12-02 17:20:42）
OK    update-progress  更新未在运行，跳过
OK    child-stall     更新锁不存在（或属主已死），没有更新子进程在跑
OK    disk            剩余 113.3 GB（阈值 10 GB）
OK    process         Web 进程存在 pid=140600（端口反查）
OK    log-stall       start.log 3.2 分钟前有写入（阈值 15 分钟）
SUMMARY: ok=9 warn=0 fail=0
```

那次 45.5 分钟的更新在 17:20:42 已收尾，所以判"未运行"；若在 16:35–17:20 之间检查，
`update-cycle` 仍是 OK（45 分钟 < 240），`update-progress` 只在子进程日志**连续 20 分钟
不动**时才 FAIL；`child-stall` 则要求"更新锁还在"且日志 mtime 连续 25 分钟不动，
是给"锁在、进程活着、但 wait() 永不返回"那种卡死准备的更快的一条判据。

**17:33 —— 兜底日志出现后（WARN 是信息，不是故障）**

```text
# watch_service 2026-12-02 17:33:16  http://127.0.0.1:8765/api/health
OK    health            HTTP 200 status=ok version=0.1.0 build=d40e68c7
OK    heartbeat         最后心跳 2.3 分钟前（阈值 12 分钟）pid=140600
WARN  fallback-log      app-fallback.log 存在：stderr→文件链路死过一次，但心跳仍在 start.log：
                        主链路看起来已恢复（重启后该文件不再出现）；末 5 行见证据
OK    update-cycle      未运行；最近一次更新耗时 0.9 分钟（2026-12-02 17:31:47 → 2026-12-02 17:32:43）
OK    update-progress   更新未在运行，跳过
OK    child-stall      更新锁不存在（或属主已死），没有更新子进程在跑
OK    disk              剩余 113.3 GB（阈值 10 GB）
OK    process           Web 进程存在 pid=140600（端口反查）
OK    log-stall         app-fallback.log 0.1 分钟前有写入（阈值 15 分钟）
SUMMARY: ok=8 warn=1 fail=0
```

读法：`app-fallback.log` 是 17:27:28 那次（假阳性）判定留下的，心跳仍在 `start.log`，
所以是"死过一次、已恢复"的 WARN，退出码仍 0；`log-stall` 取最新落点，不会跟着起哄。

## 8. 已知边界（别指望它做更多）

- 只能证明"进程在 + 日志在动 + 接口在答 + 更新有进展"，**不能证明业务口径正确**。
- 计划任务是 Interactive（用户登录才跑）：注销/睡眠期间守护不跑，没有"机器级常驻"。
- 8765 端口若被别的程序占用，`process` 会误判"Web 存在"；用 `--pid` 指定可排除。
- `watchdog.log` 只追加 + 自截断，不做历史归档；需要长期趋势请接外部日志。
- `watchdog-latest.json` 只有最后一次成功写入的完整检查快照；它不替代上面的陈旧/错误判定。
- `/api/health` 503 在更新期间是**正常**的（§3）；要知道更新是否活着，看 `update-progress`
  与 `child-stall`（锁还在 + 子进程日志 mtime 是否停更）。

## 9. 相关文件

| 文件 | 作用 |
|---|---|
| `scripts/watch_service.py` | 9 项检查本体（零依赖、只读、默认不动手） |
| `scripts/register_watchdog_task.ps1` | 注册/卸载/干跑计划任务（幂等、先自检 python 路径） |
| `tests/regression/test_watch_service.py` | 钉住阈值判定、零子进程、latest 原子替换与写失败反例（含 503=WARN、无进展、锁在 + 日志停更、长跑、心跳落兜底） |
| `data/logs/watchdog.log` | 追加式结论流水（一行一 JSON） |
| `data/logs/watchdog-latest.json` | Web 消费的最后一次完整事实快照（原子替换） |
| `app/core/log_setup.py::start_log_watchdog` | 应用内的日志链路守护（写 `[heartbeat]`） |
