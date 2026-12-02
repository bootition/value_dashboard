# =============================================================================
#  scripts/register_watchdog_task.ps1
#
#  注册 Windows 计划任务 "ValueDashboard-Watchdog"：每 5 分钟跑一次
#  scripts/watch_service.py（外部服务守护，见 docs/runbooks/service-watchdog.md）。
#
#  为什么要有外部守护：reports/199 §1 —— 2026-12-01 22:59:38 起 Web 进程彻底停止
#  写日志，75 分钟无人发现；应用内的 start_log_watchdog() 只能证明"应用还愿意
#  说话"，应用自己死了就没人报。所以判活必须来自进程外。
#
#  用法（普通用户 PowerShell 即可，不必管理员）：
#      pwsh -NoProfile -File scripts/register_watchdog_task.ps1            # 安装/覆盖
#      pwsh -NoProfile -File scripts/register_watchdog_task.ps1 -DryRun    # 只打印，不注册
#      pwsh -NoProfile -File scripts/register_watchdog_task.ps1 -Unregister
#
#  本文件刻意保持 **ASCII-only**：Windows PowerShell 5.1 按 OEM 代码页读取无 BOM 的
#  .ps1，中文在这里会变成乱码甚至破坏解析。中文说明放在 runbook 里。
# =============================================================================
[CmdletBinding()]
param(
    # Override the interpreter explicitly (e.g. a release venv).
    [string]$PythonPath = '',
    # Remove the scheduled task instead of registering it.
    [switch]$Unregister,
    # Print the resolved task definition and exit without touching Task Scheduler.
    [switch]$DryRun,
    # Repetition interval in minutes (spec default: 5).
    [int]$IntervalMinutes = 5,
    # Task name (overridable so the registration path itself can be smoke-tested
    # under a throwaway name without clobbering the real task).
    [string]$TaskName = 'ValueDashboard-Watchdog'
)

$ErrorActionPreference = 'Stop'

$TaskDescription = 'External watchdog for the Value Dashboard web service: health, log heartbeat, update progress (read-only, every 5 min).'
$WatchScript     = Join-Path $PSScriptRoot 'watch_service.py'
$RepoRoot        = (Resolve-Path -LiteralPath (Split-Path -Parent $PSScriptRoot)).Path

function Write-Step {
    param([string]$Message)
    Write-Host "[watchdog-task] $Message"
}

# -----------------------------------------------------------------------------
# 0) Unregister path (idempotent: missing task is not an error)
# -----------------------------------------------------------------------------
if ($Unregister) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -eq $existing) {
        Write-Step "task '$TaskName' is not registered; nothing to do."
        exit 0
    }
    if ($DryRun) {
        Write-Step "[dry-run] would unregister '$TaskName'."
        exit 0
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Step "unregistered '$TaskName'."
    exit 0
}

# -----------------------------------------------------------------------------
# 1) Sanity checks BEFORE touching Task Scheduler
# -----------------------------------------------------------------------------
foreach ($command in @('Register-ScheduledTask', 'New-ScheduledTaskTrigger', 'New-ScheduledTaskAction')) {
    if (-not (Get-Command $command -ErrorAction SilentlyContinue)) {
        throw "$command is unavailable. Use Windows 8/Server 2012 or newer with PowerShell 5.1+."
    }
}

if (-not (Test-Path -LiteralPath $WatchScript -PathType Leaf)) {
    throw "watchdog script not found: $WatchScript"
}

if ([string]::IsNullOrWhiteSpace($PythonPath)) {
    # Prefer pythonw.exe: a scheduled task fires every 5 minutes, and python.exe
    # would flash a console window on every run. pythonw keeps the run silent;
    # all evidence still lands in data/logs/watchdog.log and in the exit code.
    $candidates = @(
        (Join-Path $RepoRoot '.venv\Scripts\pythonw.exe'),
        (Join-Path $RepoRoot '.venv\Scripts\python.exe')
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            $PythonPath = $candidate
            break
        }
    }
    if ([string]::IsNullOrWhiteSpace($PythonPath)) {
        $onPath = Get-Command python.exe -ErrorAction SilentlyContinue
        if ($null -eq $onPath) {
            throw "no python interpreter found (looked for .venv\Scripts\python[w].exe and python.exe on PATH). Pass -PythonPath explicitly."
        }
        $PythonPath = $onPath.Source
    }
}

# Hard self-check: the interpreter must exist AND actually run before we register
# a task that would otherwise fail silently every 5 minutes for weeks.
if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw "python interpreter does not exist: $PythonPath"
}
try {
    $version = & $PythonPath --version 2>&1
    if ($LASTEXITCODE -ne 0) { throw "exit code $LASTEXITCODE" }
} catch {
    throw "python interpreter is not runnable ($PythonPath): $($_.Exception.Message)"
}
Write-Step "python  : $PythonPath ($version)"

# -----------------------------------------------------------------------------
# 2) Action / settings / principal
# -----------------------------------------------------------------------------
$scriptArgument = '"{0}"' -f $WatchScript
$action = New-ScheduledTaskAction -Execute $PythonPath -Argument $scriptArgument -WorkingDirectory $RepoRoot

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
    -Priority 6

$currentUser = "$env:USERDOMAIN\$env:USERNAME"

Write-Step "repo    : $RepoRoot"
Write-Step "script  : $WatchScript"
Write-Step "cadence : every $IntervalMinutes minute(s), run level Limited, user $currentUser"

# -----------------------------------------------------------------------------
# 3) Trigger: -Once -At (Get-Date) + repetition, with a MaxValue fallback chain
#
#    [TimeSpan]::MaxValue means "repeat forever", but several Windows 10 builds
#    reject it (Task Scheduler caps the repetition end at 9999-12-31 and some
#    versions fail the whole registration with "the task XML contains a value
#    which is incorrectly formatted or out of range"). We therefore try
#    MaxValue -> 3650 days -> 30 days, and both the trigger creation and the
#    registration are inside the try so a late failure also falls through.
# -----------------------------------------------------------------------------
$interval = New-TimeSpan -Minutes $IntervalMinutes
$durationCandidates = @(
    [TimeSpan]::MaxValue,
    (New-TimeSpan -Days 3650),
    (New-TimeSpan -Days 30)
)

$trigger = $null
$registered = $false
foreach ($duration in $durationCandidates) {
    try {
        $candidate = New-ScheduledTaskTrigger -Once -At (Get-Date) `
            -RepetitionInterval $interval -RepetitionDuration $duration -ErrorAction Stop

        if ($DryRun) {
            $trigger = $candidate
            break
        }

        # Idempotent "overwrite": drop the old definition first so that repeated
        # runs of this script never accumulate or conflict with a stale task.
        $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($null -ne $existing) {
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        }

        try {
            Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $candidate `
                -Settings $settings -User $currentUser -RunLevel Limited `
                -Description $TaskDescription -ErrorAction Stop | Out-Null
        } catch {
            # Some machines reject an explicit -User from a non-elevated shell;
            # fall back to an explicit principal that still pins RunLevel Limited.
            Write-Warning ("-User registration rejected ({0}); retrying with an explicit principal." -f $_.Exception.Message)
            $principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited
            Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $candidate `
                -Settings $settings -Principal $principal `
                -Description $TaskDescription -ErrorAction Stop | Out-Null
        }

        $trigger = $candidate
        $registered = $true
        break
    } catch {
        Write-Warning ("repetition duration '{0}' rejected by this Windows build: {1}" -f $duration, $_.Exception.Message)
    }
}

if ($null -eq $trigger) {
    throw "could not create or register a repeating trigger on this Windows build."
}

# -----------------------------------------------------------------------------
# 4) Report
# -----------------------------------------------------------------------------
$logPath = Join-Path $RepoRoot 'data\logs\watchdog.log'

if ($DryRun) {
    Write-Step '[dry-run] nothing was written to Task Scheduler.'
    Write-Step ("[dry-run] action    : {0} {1}" -f $PythonPath, $scriptArgument)
    Write-Step ("[dry-run] workdir   : {0}" -f $RepoRoot)
    $repetition = ''
    if ($null -ne $trigger.Repetition) { $repetition = $trigger.Repetition.Duration }
    Write-Step ("[dry-run] trigger   : once at (Get-Date), repeat every {0} min for {1}" -f $IntervalMinutes, $repetition)
    Write-Step ("[dry-run] task name : {0} (RunLevel Limited, user {1})" -f $TaskName, $currentUser)
    exit 0
}

if (-not $registered) {
    throw "registration did not complete."
}

Write-Step "registered '$TaskName'."
Write-Step ("verify now : Start-ScheduledTask -TaskName {0}" -f $TaskName)
Write-Step ("status     : Get-ScheduledTaskInfo -TaskName {0}" -f $TaskName)
Write-Step ("evidence   : {0}" -f $logPath)
Write-Step ("remove     : pwsh -NoProfile -File `"{0}`" -Unregister" -f $PSCommandPath)
exit 0
