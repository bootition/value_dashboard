// 计划任务用的"无窗口启动器"（2026-12-02，reports/203）。
//
// 事故：`ValueDashboard-Watchdog` 每 5 分钟以 `.venv\Scripts\pythonw.exe` 跑一次。
// 但 uv 生成的 venv 里 `pythonw.exe` 与 `python.exe` 是同一个 47,104 字节的
// trampoline 存根（sha256 相同），**是控制台子系统**；而本机把 Windows Terminal
// 设成了默认终端应用 —— 于是每 5 分钟系统就拉起一个**可见的 "Terminal" 窗口**
// 来承载这个控制台（25ms 采样实录：21:21:11 / 21:26:11 各一个
// CASCADIA_HOSTING_WINDOW_CLASS + PseudoConsoleWindow，属主 pythonw）。
//
// 修法：把这个程序编译成 **Windows GUI 子系统**（`csc /target:winexe`），
// 由它用 `CreateNoWindow = true` 拉起 python。GUI 子系统自身没有控制台，
// 子进程也不申请可见控制台 —— 计划任务再跑多少次都不会有窗口。
//
// 编译（一次性，成品放到仓库外，不污染工作区）：
//   $out = "$env:LOCALAPPDATA\vd-watchdog\vd-watchdog.exe"
//   New-Item -ItemType Directory -Force (Split-Path $out) | Out-Null
//   & "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /target:winexe `
//       /out:$out scripts\watchdog_launcher.cs
//
// 用法：vd-watchdog.exe <python.exe> <watch_service.py> [日志路径]
using System;
using System.Diagnostics;
using System.IO;
using System.Text;

internal static class WatchdogLauncher
{
    private static int Main(string[] args)
    {
        if (args.Length < 2) return 2;
        string python = args[0];
        string script = args[1];
        string log = args.Length >= 3
            ? args[2]
            : Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "vd-watchdog", "last-run.log");
        if (!File.Exists(python) || !File.Exists(script)) return 3;

        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(log));
        }
        catch { }

        int rc = -1;
        try
        {
            var psi = new ProcessStartInfo(python, "\"" + script + "\"")
            {
                UseShellExecute = false,
                CreateNoWindow = true,          // ← 关键：不给子进程可见控制台
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                WorkingDirectory = Path.GetDirectoryName(Path.GetDirectoryName(script)),
            };
            var buffer = new StringBuilder();
            using (var p = new Process())
            {
                p.StartInfo = psi;
                p.OutputDataReceived += delegate(object s, DataReceivedEventArgs e)
                { if (e.Data != null) buffer.AppendLine(e.Data); };
                p.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e)
                { if (e.Data != null) buffer.AppendLine(e.Data); };
                p.Start();
                p.BeginOutputReadLine();
                p.BeginErrorReadLine();
                p.WaitForExit(600000);
                if (!p.HasExited) { try { p.Kill(); } catch { } }
                rc = p.HasExited ? p.ExitCode : -9;
            }
            Write(log, buffer.ToString(), rc);
        }
        catch (Exception ex)
        {
            Write(log, "launcher error: " + ex.Message, -1);
            return 4;
        }
        return rc;
    }

    private static void Write(string log, string body, int rc)
    {
        try
        {
            var fi = new FileInfo(log);
            if (fi.Exists && fi.Length > 2 * 1024 * 1024) fi.Delete();
            File.AppendAllText(
                log,
                "=== " + DateTime.Now.ToString("s") + " rc=" + rc + Environment.NewLine
                + body + Environment.NewLine);
        }
        catch { }
    }
}
