---
title: 2026-12-04 "一下子闪出十几个终端窗口"的根因：ProcessPoolExecutor 的 12 个 worker 各自拿到控制台
status: approved
category: reports
created: 2026-12-04
last-reviewed: 2026-12-04
audit-method: 25ms 窗口枚举采样（EnumWindows + IsWindowVisible + GetAncestor）+ DETACHED 父进程复现 + 补丁前后对照
---

# "一下子闪出十几个终端窗口"的根因（2026-12-04）

## 0. 结论

| 项 | 内容 |
|---|---|
| 现象 | 屏幕上**同时**出现 6～20 个 "Terminal" 窗口，几秒到几分钟后一起消失 |
| 真凶 | `app/core/statistics.py::rebuild_incremental` 的 `ProcessPoolExecutor(max_workers=12)` |
| 机制 | Windows 的 `multiprocessing` spawn 走 `_winapi.CreateProcess(..., creationflags=0, ...)`；而**更新子进程本身是 DETACHED（无控制台）** → 每个 worker 都被 Windows **新分配一个控制台** → 本机默认终端 = Windows Terminal → **一个 worker 一个可见 Terminal 窗口**，worker 结束窗口随之关闭 |
| 实测证据 | 25ms 采样：`14:16:23.857~24.429` 共 **6 个** `CASCADIA_HOSTING_WINDOW_CLASS` + **6 个** `PseudoConsoleWindow`（属主 `python`），与"6 worker"完全对应 |

## 1. 为什么这次特别难查

- 窗口是**批量、瞬时**的：只在统计域重建的几十秒内存在，采样粒度不够就只看到"闪一下"；
- 与"每分钟一次"的计划任务不同，它**没有固定周期**（统计域只在指纹变化时才重建）；
- 前几轮的三个来源（`start.bat` 僵尸窗口、`bsk` 守护、`Watchdog` 计划任务）都已修掉，所以这次是**新的一类**：进程池。

## 2. 复现（决定性）

用**无控制台的父进程**（模拟真实更新子进程）建 6 worker 池：

| 配置 | 可见 Terminal 窗口 |
|---|---|
| 不干预（线上形态） | **6 个**（watcher 实录 `14:16:23`） |
| 给 spawn 补 `CREATE_NO_WINDOW` | **0 个** |

## 3. 修法

`app/core/statistics.py` 新增 `spawn_workers_without_console()`（上下文管理器）：
在 Windows 上把 `multiprocessing.popen_spawn_win32._winapi.CreateProcess` 临时换成
"给 creationflags 按位或 `CREATE_NO_WINDOW`" 的版本，退出时还原。
`ProcessPoolExecutor(...)` 的创建包在该上下文里。

- **控制台对象照建，但永不显示窗口** —— 这正是我们要的语义（worker 需要 stdio 管道，不需要窗口）；
- 非 Windows 平台是 no-op；
- 退出时一定还原原函数，不影响进程内其它 spawn。

## 4. 验证

| 项 | 结果 |
|---|---|
| 单元测试 `test_pool_no_console_window.py` | **3 passed**（补丁/还原/flags 按位或/非 Windows no-op/结构断言） |
| 真实代码路径探针（6 worker，DETACHED 父进程） | 峰值可见 Terminal 窗口 **0**（补丁前同规模 **6**） |
| 基线（不跑池时） | 0 |

## 5. 教训（KB §62）

1. **"无控制台父进程"是个放大器**：任何以默认 flags 创建的控制台子进程（git、进程池 worker、netstat…）
   都会被 Windows 新分配控制台，在这台机器上就是可见的 Terminal 窗口。
2. 所以判据不能只盯"我们自己的进程"：**凡是 spawn 都要显式声明控制台策略**
   （`DETACHED_PROCESS` / `CREATE_NO_WINDOW`），并用 AST 规则钉住；
   而 `multiprocessing` 这条路径没有 creationflags 参数，只能打补丁 —— 已做成受控上下文。
3. **观测手段要够快**：25ms 的 `EnumWindows` 采样才能抓住"批量瞬时窗口"；
   `conhost` 计数与 `MainWindowHandle` 都会骗人。
