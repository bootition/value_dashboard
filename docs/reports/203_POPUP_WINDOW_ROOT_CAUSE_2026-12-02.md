---
title: 2026-12-02 "时不时弹一个终端窗口"的最终定位：是我们自己的守护计划任务（pythonw 是控制台子系统 + 默认终端是 Windows Terminal）
status: approved
category: reports
created: 2026-12-02
last-reviewed: 2026-12-02
audit-method: 25ms 窗口枚举采样（EnumWindows + IsWindowVisible）+ PE 子系统解析 + 计划任务动作替换 + 前后对照实测
---

# "时不时弹一个终端窗口"的最终定位（2026-12-02）

> 用户反馈"现在还有不时的弹窗……之前是没有的"。用 25ms 粒度的窗口枚举抓到了真凭实据：
> **是我 18:42 注册的 `ValueDashboard-Watchdog` 计划任务**，每 5 分钟弹一个 **Windows Terminal 窗口**。

## 0. 结论

| 项 | 内容 |
|---|---|
| 真凶 | 计划任务 `ValueDashboard-Watchdog`（每 5 分钟）→ 动作 `.venv\Scripts\pythonw.exe scripts\watch_service.py` |
| 为什么会有窗口 | ① uv 生成的 venv 里 **`pythonw.exe` 与 `python.exe` 是同一个 47,104 字节的控制台子系统 trampoline**（sha256 完全相同）；② 本机**默认终端应用是 Windows Terminal** —— 于是每次运行都拉起一个**可见的 "Terminal" 窗口**来承载这个控制台 |
| 实测证据 | 25ms 采样：`21:06:11 / 21:11:11 / 21:16:11 / 21:21:11 / 21:26:11` 各出现一次 `CASCADIA_HOSTING_WINDOW_CLASS title='Terminal'` + `PseudoConsoleWindow`（属主 `pythonw`），间隔正好 5 分钟 |
| 为什么"之前没有" | 这个任务是我 **2026-12-02 18:42** 才注册的 —— 之前当然没有 |

## 1. 排查过程（为什么前几轮没抓到）

| 轮次 | 方法 | 结果 |
|---|---|---|
| 1 | 进程树 + `.bsk` 目录 | 找到 `bsk`（Tencent BrowserSkill，CodeBuddy 的浏览器自动化守护），每 ~10 分钟自重启；**已换成无窗口启动器**（KB §59），但它**不是**用户说的那个 |
| 2 | `conhost.exe` 进程采样 | 只能证明"分配过控制台"，**不能证明窗口可见**（`CREATE_NO_WINDOW` 也会建 conhost）—— 误导过我一轮 |
| 3 | `Get-Process conhost | MainWindowHandle` | 恒为 0，控制台窗口不归 conhost 的 MainWindow 管 —— 无效 |
| 4 | `EnumWindows` + `IsWindowVisible`（先用已知可见窗口自检通过） | **决定性**：25ms 采样只要"新出现的可见顶层窗口"，一次不漏 |

## 2. 三处修复

### 2.1 计划任务动作换成 GUI 子系统启动器（根治）
新增 `scripts/watchdog_launcher.cs`（95 行，`csc /target:winexe` 编译成 6 KB 的
`%LOCALAPPDATA%\vd-watchdog\vd-watchdog.exe`）：GUI 子系统**自身没有控制台**，
再由它用 `ProcessStartInfo.CreateNoWindow = true` 拉起
`.venv\Scripts\python.exe scripts\watch_service.py`，输出落 `data/logs/watchdog-run.log`。

```
任务动作（前）: D:\...\.venv\Scripts\pythonw.exe  "...\scripts\watch_service.py"
任务动作（后）: C:\Users\...\AppData\Local\vd-watchdog\vd-watchdog.exe
                "D:\...\.venv\Scripts\python.exe" "D:\...\scripts\watch_service.py" "D:\...\data\logs\watchdog-run.log"
```

### 2.2 守护脚本改成"零子进程"
`scripts/watch_service.py` 里原来跑 `netstat -ano` / `tasklist` 反查 PID 与判存活 ——
在"默认终端 = Windows Terminal"的机器上，**任何**新控制台都可能被 WT 接成一个窗口。
现在全部换成纯 ctypes：
- 端口→PID：`GetExtendedTcpTable(TCP_TABLE_OWNER_PID_LISTENER)`；
- PID 存活：`OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `GetExitCodeProcess`。

只剩 `--fix` 的可选重启路径还会起子进程（默认关闭，人工触发）。

### 2.3 更新子进程改成 `DETACHED_PROCESS`
`app/web/main.py::run_auto_update_child` 原来用 `CREATE_NO_WINDOW`（"分配控制台但不显示"）——
同一台机器上仍有被 WT 接走的风险。子进程 stdout/stderr 本来就重定向到 `child_log`、
根本不需要控制台，故改为 `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`：**完全不分配控制台**。

## 3. 验证（前后对照，同一台机器、同一采样器）

| 阶段 | 观察时长 | 覆盖的计划任务次数 | 终端类新窗口 |
|---|---|---|---|
| 修复前 | 13 分钟 | 3 次（21:06 / 21:11 / 21:16） | **3 个**（每次一个 "Terminal"） |
| 修复后（GUI 启动器 + 零子进程） | 12 分钟 | 2 次（21:36 / 21:41） | **0 个** |

同时守护本身没坏：`watchdog.log` 在 21:32:05 / 21:36:11 / 21:41:12 各有记录，
`ok=8 warn=1 fail=0`，任务 `LastTaskResult=0`。

## 4. 回滚与注意

- 回滚到旧动作（会重新闪）：
  `Set-ScheduledTask -TaskName "ValueDashboard-Watchdog" -Action (New-ScheduledTaskAction -Execute "$PWD\.venv\Scripts\pythonw.exe" -Argument "$PWD\scripts\watch_service.py" -WorkingDirectory $PWD)`
- 重新编译启动器（换机器/删了 exe 时）：
  `csc /nologo /target:winexe /out:%LOCALAPPDATA%\vd-watchdog\vd-watchdog.exe scripts\watchdog_launcher.cs`
  （`csc` 在 `C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe`）
- 彻底不要守护：`Unregister-ScheduledTask -TaskName "ValueDashboard-Watchdog" -Confirm:$false`
- ⚠️ **教训**：在这台机器上，"无窗口"不能靠 `pythonw.exe` 的名字 —— uv 的 venv 里它和
  `python.exe` 是同一个控制台子系统存根。要真正无窗口，**启动器必须是 GUI 子系统（winexe）**，
  子进程再用 `CreateNoWindow` / `DETACHED_PROCESS`。

## 5. 今天"弹窗"的完整清单（三个来源，都已处置）

| 来源 | 触发 | 处置 |
|---|---|---|
| `start.bat` 僵尸窗口（标题 "Value Dashboard"） | 我杀进程后 `start.bat` 走到 `pause` | 已清理（KB §57） |
| `bsk`（Tencent BrowserSkill，CodeBuddy 的浏览器守护） | 空闲 600s 自退 → VBS 每 ~10 分钟重启 | 换无窗口启动器（KB §59） |
| **`ValueDashboard-Watchdog` 计划任务** | **每 5 分钟** | **本轮修复（GUI 启动器 + 零子进程 + DETACHED_PROCESS）** |
