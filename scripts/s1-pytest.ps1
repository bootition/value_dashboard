[CmdletBinding()]
param(
    [switch]$PolicyOnly,

    [string]$EvidenceDir = "docs/evidence/evidence-s1",

    # Position 0 显式声明: 首个位置参数必须进入 PytestArgs。
    # 此前未声明 Position，PowerShell 会把首个位置参数（如
    # tests/regression/test_x.py）误绑到 $EvidenceDir，导致证据目录
    # 创建在 tests/regression 下并触发 "Cannot create ... already exists"。
    [Parameter(Position = 0, ValueFromRemainingArguments = $true)]
    [string[]]$PytestArgs,

    # 2026-11-15（reports/125）：默认**无论成功失败都清理运行根目录**。
    # 排障需要保留时显式加 -KeepRunRoot（保留路径会打印到 stderr，便于手动清理）。
    [switch]$KeepRunRoot
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
# 2026-08-14 红队 P2 门禁：S1 依赖 .NET Core API（如
# [System.IO.Path]::IsPathFullyQualified），Windows PowerShell 5.1 会中途
# 报"方法不存在"；入口处显式要求 PowerShell 7+。
if ($PSVersionTable.PSVersion.Major -lt 7) {
    throw "PowerShell 7+ is required to run S1 gates, got $($PSVersionTable.PSVersion)"
}
if ($null -eq $PytestArgs) { $PytestArgs = @() }

$projectRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
$preflightScript = Join-Path $PSScriptRoot "s1-path-preflight.ps1"
$pwshExe = (Get-Command pwsh -ErrorAction Stop).Source
$runId = [Guid]::NewGuid().ToString("N")
$evidenceRoot = if ([System.IO.Path]::IsPathFullyQualified($EvidenceDir)) {
    [System.IO.Path]::GetFullPath($EvidenceDir)
}
else {
    [System.IO.Path]::GetFullPath((Join-Path $projectRoot $EvidenceDir))
}
$runDir = Join-Path $evidenceRoot $runId
$runRoot = Join-Path ([System.IO.Path]::GetTempPath()) "vd-s1-$runId"

# 2027-01-01（reports/225）：全量 S1 前的卷级硬余量门禁。
# D 只剩约 3 GB 时旧脚本仍会启动；磁盘探测/空间不足时必须在建任何运行根前拒绝。
$diskGatePython = Join-Path $projectRoot ".venv\Scripts\python.exe"
$diskGateScript = Join-Path $PSScriptRoot "session_preflight.py"
if (-not (Test-Path -LiteralPath $diskGatePython) -or -not (Test-Path -LiteralPath $diskGateScript)) {
    [Console]::Error.WriteLine("[disk-gate] 缺 .venv Python 或 session_preflight.py；未知不等于安全，拒绝启动全量 S1。")
    exit 2
}
$s1RequiredBytes = 30GB
$diskGateOutput = @(& $diskGatePython $diskGateScript --disk-only --json --require-bytes $s1RequiredBytes 2>&1)
$diskGateExit = $LASTEXITCODE
if ($diskGateExit -ne 0) {
    [Console]::Error.WriteLine("[disk-gate] 磁盘余量不足或探测失败（exit=$diskGateExit），拒绝启动全量 S1：")
    $diskGateOutput | ForEach-Object { try { [Console]::Error.WriteLine($_) } catch {} }
    exit 2
}

# 2026-11-19 留证加固（本会话实测的缺陷）：一次 27 分钟的全量回归跑出了
# `1864 passed / 3 skipped / 0 failed / 27:09`，跑完之后 $runDir 里**只有数据库指纹**，
# passed/failed 计数一个都没有 —— 那个数字只能靠人手抄进 docs/evidence/*.json
# （本轮就是这么干的，还专门写了 provenance 说明"这是手抄的"）。
# **一次无法事后复核的验证等于不可复现**，"我跑过、全绿"这种结论不能靠记忆。
# 所以：① pytest 的 stdout/stderr 一律落盘到本轮证据目录（Tee-Object：控制台照旧可见）；
# ② 从日志尾部的 pytest summary 行解析出结构化计数写 pytest-summary.json（成功失败都写）。
$pytestStdoutLog = Join-Path $runDir "pytest-stdout.log"
$pytestStderrLog = Join-Path $runDir "pytest-stderr.log"
$pytestSummaryPath = Join-Path $runDir "pytest-summary.json"

# 2026-11-15（reports/125）**临时目录泄漏修复**：
# 原实现只在 pytestExit == 0 时删除 $runRoot，于是"测试失败 / 被中断 / delta-98-99"
# 都会把整个运行根目录永久留在 %TEMP%（每个测试还各拷一份 10–30MB 的库快照，
# 单轮可达 20GB+）。C 盘曾因此被 40 多个 vd-s1-* 目录占掉 100GB+。
# 现在两道保险：① 启动时清扫超过 24h 的 vd-s1-* 残留；② finally 里无条件清理本轮。
function Remove-StaleS1RunRoots {
    param([string]$TempRoot, [int]$MaxAgeHours = 24)

    try {
        if (-not (Test-Path -LiteralPath $TempRoot)) { return }
        $cutoff = (Get-Date).AddHours(-$MaxAgeHours)
        $stale = Get-ChildItem -LiteralPath $TempRoot -Directory -Filter "vd-s1-*" -ErrorAction SilentlyContinue |
            Where-Object { $_.LastWriteTime -lt $cutoff -and $_.Name -ne (Split-Path -Leaf $runRoot) }
        foreach ($dir in $stale) {
            try {
                # 2026-11-16（reports/127）：陈旧目录里的哨兵是**上一轮**的随机 token，不可能
                # 等于本轮的 $ownershipSentinel；套用 Assert-SafeRunTreeForCleanup 的精确相等
                # 校验会 100% 抛 "sentinel does not match" 并被下面的 catch 吞掉 —— 清扫永久空转，
                # 硬杀/断电遗留的目录照样无限累积。改用结构校验（仍要求哨兵文件存在且非空）。
                Assert-OwnedStaleS1RunRoot -Path $dir.FullName
                Remove-Item -LiteralPath $dir.FullName -Recurse -Force -ErrorAction Stop
            }
            catch {
                try { [Console]::Error.WriteLine("[WARN] 无法清理残留运行根 $($dir.FullName): $($_.Exception.Message)") } catch {}
            }
        }
    }
    catch {}
}
function Invoke-TempHygiene {
    <#
    跑全量前顺手回收"我们造的、旧的、没在跑的"临时根（reports/149）。

    为什么放在这里：%TEMP% 曾涨到 107 GB，导致全量回归报 50 个
    "No space left on device" —— 症状像代码坏了。手搓的运行根（mktemp -d +
    --basetemp）跑完不删，只靠"记得清"必然复发。
    在每次全量开跑前自动回收，就把"清不清"从人的记性里拿掉了。
    清扫失败必须显式留痕（不能静默吞掉）；测试结果与清理状态分开报告。
    #>
    try {
        $python = Join-Path $projectRoot ".venv\Scripts\python.exe"
        if (-not (Test-Path -LiteralPath $python)) {
            [Console]::Error.WriteLine("[WARN] 缺 .venv Python：temp_hygiene 未执行（不是清理成功）")
            return
        }
        $hygiene = Join-Path $projectRoot "scripts\temp_hygiene.py"
        if (-not (Test-Path -LiteralPath $hygiene)) {
            [Console]::Error.WriteLine("[WARN] 缺 temp_hygiene.py：自动清扫未执行（不是清理成功）")
            return
        }
        # 只清"有主的"（带 .vd-scratch-owner 或 vd-scoped-/vd-run- 前缀）且空闲超过 2 小时
        $hygieneOutput = @(& $python $hygiene --older-than-minutes 120 --execute 2>&1)
        $hygieneExit = $LASTEXITCODE
        $hygieneOutput | ForEach-Object { try { [Console]::Error.WriteLine($_) } catch {} }
        if ($hygieneExit -ne 0) {
            [Console]::Error.WriteLine("[WARN] temp_hygiene 退出码 $hygieneExit；自动清扫未确认成功")
        }
    }
    catch {
        try { [Console]::Error.WriteLine("[WARN] temp_hygiene 调用失败：$($_.Exception.Message)") } catch {}
    }
}
Invoke-TempHygiene
$savedEnvironment = @{}
foreach ($name in @(
    "VD_ENV", "VD_TEST_RUN_ROOT", "VD_DUCKDB_PATH", "VD_SQLITE_PATH", "VD_TEST_EVIDENCE_ROOT",
    "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "PYTHONPATH", "PYTHONHOME"
)) {
    $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable($name)
}

function Test-PathEqual {
    param([string]$Left, [string]$Right)

    return [string]::Equals(
        [System.IO.Path]::TrimEndingDirectorySeparator([System.IO.Path]::GetFullPath($Left)),
        [System.IO.Path]::TrimEndingDirectorySeparator([System.IO.Path]::GetFullPath($Right)),
        [System.StringComparison]::OrdinalIgnoreCase
    )
}

function Assert-NoReparsePoint {
    param([string]$Path)

    $cursor = [System.IO.Path]::GetFullPath($Path)
    while ($true) {
        $item = Get-Item -LiteralPath $cursor -Force
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Reparse point is forbidden in path ancestry: $cursor"
        }
        $parent = [System.IO.Directory]::GetParent($cursor)
        if ($null -eq $parent) {
            break
        }
        $cursor = $parent.FullName
    }
}

function Assert-SafeRunTreeForCleanup {
    param([string]$Path, [string]$SentinelValue)

    $expectedParent = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
    if (-not (Test-PathEqual -Left ([System.IO.Path]::GetDirectoryName($Path)) -Right $expectedParent)) {
        throw "Refusing cleanup outside the system temp directory: $Path"
    }
    if ([System.IO.Path]::GetFileName($Path) -notmatch "^vd-s1-[0-9a-f]{32}$") {
        throw "Refusing cleanup of an unowned run-root name: $Path"
    }
    Assert-NoReparsePoint -Path $Path
    foreach ($item in (Get-ChildItem -LiteralPath $Path -Force -Recurse -ErrorAction Stop)) {
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Refusing cleanup because the run tree contains a reparse point: $($item.FullName)"
        }
    }
    $sentinelPath = Join-Path $Path ".vd-s1-owned"
    if (-not (Test-Path -LiteralPath $sentinelPath -PathType Leaf)) {
        throw "Refusing cleanup because the ownership sentinel is missing: $Path"
    }
    if ((Get-Content -LiteralPath $sentinelPath -Raw) -ne $SentinelValue) {
        throw "Refusing cleanup because the ownership sentinel does not match: $Path"
    }
}

function Assert-OwnedStaleS1RunRoot {
    # 2026-11-16（reports/127）：校验"这是本 wrapper 之前某轮遗留的运行根"。
    # 与 Assert-SafeRunTreeForCleanup 的唯一差别：不要求哨兵内容等于**本轮**的随机 token
    # （陈旧目录不可能持有本轮的 token），只要求哨兵文件存在且非空，其余防误删约束全保留：
    # 必须是 %TEMP% 直接子项、名字必须匹配 ^vd-s1-[0-9a-f]{32}$、整棵树不得含重解析点。
    param([string]$Path)

    $expectedParent = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
    if (-not (Test-PathEqual -Left ([System.IO.Path]::GetDirectoryName($Path)) -Right $expectedParent)) {
        throw "Refusing cleanup outside the system temp directory: $Path"
    }
    if ([System.IO.Path]::GetFileName($Path) -notmatch "^vd-s1-[0-9a-f]{32}$") {
        throw "Refusing cleanup of an unowned run-root name: $Path"
    }
    Assert-NoReparsePoint -Path $Path
    foreach ($item in (Get-ChildItem -LiteralPath $Path -Force -Recurse -ErrorAction Stop)) {
        if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Refusing cleanup because the run tree contains a reparse point: $($item.FullName)"
        }
    }
    $sentinelPath = Join-Path $Path ".vd-s1-owned"
    if (-not (Test-Path -LiteralPath $sentinelPath -PathType Leaf)) {
        throw "Refusing cleanup because the ownership sentinel is missing: $Path"
    }
    $sentinelValue = Get-Content -LiteralPath $sentinelPath -Raw -ErrorAction Stop
    if ([string]::IsNullOrWhiteSpace($sentinelValue)) {
        throw "Refusing cleanup because the ownership sentinel is empty: $Path"
    }
}

function Write-InnerPostFingerprint {
    param(
        [Parameter(Mandatory = $true)][string]$EvidenceDir,
        [Parameter(Mandatory = $true)]$AfterEvidence
    )

    # 内层 post 证据与 wrapper after 捕获是同一时刻的同一份数据；直接复用，
    # 避免 conftest 再哈希一遍 19GB 正式库（2026-10-20 提速）。
    $map = [ordered]@{
        formal_duckdb = "valuedashboard.duckdb"
        formal_sqlite = "valuedashboard.sqlite"
        duckdb_wal = "valuedashboard.duckdb.wal"
        sqlite_wal = "valuedashboard.sqlite-wal"
        sqlite_shm = "valuedashboard.sqlite-shm"
    }
    $files = [ordered]@{}
    foreach ($key in $map.Keys) {
        $entry = $AfterEvidence.files.$key
        if ($null -eq $entry) { continue }
        $files[$map[$key]] = [ordered]@{
            exists = [bool]$entry.exists
            length = $entry.length
            sha256 = $entry.sha256
        }
    }
    $payload = [ordered]@{
        schema_version = 1
        phase = "post"
        timestamp_epoch = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000
        formal_data_root = (Join-Path $projectRoot "data")
        files = $files
        source = "wrapper-after-evidence"
    }
    Write-NewUtf8File `
        -Path (Join-Path $EvidenceDir "inner-formal-fingerprint-post.json") `
        -Content ($payload | ConvertTo-Json -Depth 12)
}

function Compare-FormalState {
    param(
        [Parameter(Mandatory = $true)]$Before,
        [Parameter(Mandatory = $true)]$After,
        [Parameter(Mandatory = $true)][string]$OutputDirectory,
        [string]$FilePrefix = "",
        # 2026-10-20 提速：cleanup 之后的复核对只比元数据（存在性/长度/mtime），
        # 不再为 19GB 正式库做第二次内容哈希。
        [switch]$MetadataOnly
    )

    $fileFields = if ($MetadataOnly) { @("exists", "length") } else { @("exists", "length", "sha256") }
    $treeFields = if ($MetadataOnly) { @("exists", "length", "mtime") } else { @("exists", "length", "mtime", "sha256") }
    $differences = @()
    $keys = @("formal_duckdb", "formal_sqlite", "duckdb_wal", "sqlite_wal", "sqlite_shm")
    foreach ($key in $keys) {
        $beforeFile = $Before.files.$key
        $afterFile = $After.files.$key
        foreach ($field in $fileFields) {
            if ($beforeFile.$field -ne $afterFile.$field) {
                $differences += [ordered]@{
                    file = $key
                    field = $field
                    before = $beforeFile.$field
                    after = $afterFile.$field
                }
            }
        }
    }
    # 2026-08-14 红队 P2 门禁：整棵 data/ 树对比（具名文件之外的
    # CSV/日志/锁等同样不得变化）。2026-08-14 P3：备份/归档目录条目
    # 只含 exists/length/mtime（sha256=null，见 preflight 内容排除），
    # 对比字段相应扩展到 mtime。
    $beforeTree = $Before.tree
    $afterTree = $After.tree
    $treeRelPaths = @($beforeTree.Keys + $afterTree.Keys) | Sort-Object -Unique
    foreach ($rel in $treeRelPaths) {
        foreach ($field in $treeFields) {
            $beforeValue = if ($beforeTree.Contains($rel)) { $beforeTree[$rel][$field] } else { $null }
            $afterValue = if ($afterTree.Contains($rel)) { $afterTree[$rel][$field] } else { $null }
            if ($beforeValue -ne $afterValue) {
                $differences += [ordered]@{
                    file = "data/$rel"
                    field = $field
                    before = $beforeValue
                    after = $afterValue
                }
            }
        }
    }

    $result = [ordered]@{
        schema_version = 1
        compared_at = [DateTimeOffset]::Now.ToString("o")
        delta_detected = ($differences.Count -gt 0)
        before = [ordered]@{}
        after = [ordered]@{}
        files = [ordered]@{}
        differences = $differences
    }
    foreach ($key in $keys) {
        $result.before[$key] = $Before.files.$key
        $result.after[$key] = $After.files.$key
        $result.files[$key] = [ordered]@{
            before = $Before.files.$key
            after = $After.files.$key
            match = -not ($differences | Where-Object { $_.file -eq $key })
        }
    }

    $fileName = if ($differences.Count -gt 0) {
        "${FilePrefix}delta-report.json"
    }
    else {
        "${FilePrefix}hash-evidence.json"
    }
    try {
        Write-NewUtf8File `
            -Path (Join-Path $OutputDirectory $fileName) `
            -Content ($result | ConvertTo-Json -Depth 12)
    }
    catch {
        if ($differences.Count -eq 0) { throw }
        try {
            [Console]::Error.WriteLine(
                "Formal delta detected but evidence write failed: $($_.Exception.Message)"
            )
        }
        catch {}
    }
    return ($differences.Count -gt 0)
}

function Write-NewUtf8File {
    param([string]$Path, [string]$Content)

    $encoding = [System.Text.UTF8Encoding]::new($false)
    $stream = [System.IO.File]::Open(
        $Path,
        [System.IO.FileMode]::CreateNew,
        [System.IO.FileAccess]::Write,
        [System.IO.FileShare]::None
    )
    try {
        $writer = [System.IO.StreamWriter]::new($stream, $encoding)
        try { $writer.Write($Content) } finally { $writer.Dispose() }
    }
    finally {
        if ($null -ne $stream) { $stream.Dispose() }
    }
}

function Get-PythonProcessIds {
    return @(
        Get-Process -ErrorAction Stop |
            Where-Object { $_.ProcessName -match "^(python|pythonw|py|pytest)([0-9.]*)?$" } |
            ForEach-Object { $_.Id } |
            Sort-Object
    )
}

function Test-IsRegressionTarget {
    param([string]$Argument)

    if ($Argument.Contains("::") -or [System.IO.Path]::IsPathFullyQualified($Argument)) {
        return $false
    }
    $target = [System.IO.Path]::GetFullPath((Join-Path $projectRoot $Argument))
    $regressionRoot = [System.IO.Path]::GetFullPath((Join-Path $projectRoot "tests\regression"))
    Assert-NoReparsePoint -Path $regressionRoot
    Assert-NoReparsePoint -Path $target
    if ($target -eq $regressionRoot) { return $true }
    return $target.StartsWith(
        $regressionRoot + [System.IO.Path]::DirectorySeparatorChar,
        [System.StringComparison]::OrdinalIgnoreCase
    ) -and (Test-Path -LiteralPath $target)
}

function Restore-Environment {
    foreach ($entry in $savedEnvironment.GetEnumerator()) {
        [Environment]::SetEnvironmentVariable($entry.Key, $entry.Value)
    }
}

function Get-PytestSummaryFromLog {
    param([Parameter(Mandatory = $true)][string]$StdoutLog)

    # 只解析 pytest 自己打的 summary 行（形如
    #   `===== 1864 passed, 3 skipped in 1629.78s (0:27:09) =====`
    #   `1864 passed, 3 skipped in 1629.78s`     （-q）
    #   `===== no tests ran in 0.01s =====`      （全被 skip/deselect 掉）
    #   `===== 1234 tests collected in 0.50s =====`（--collect-only）
    # **解析不到就明说解析不到**：counts 一律 $null + parse_status/parse_error，
    # 绝不把"没解析出来"写成 0 —— `0 failed` 和"不知道"是两回事，混起来就是假绿。
    $summary = [ordered]@{
        parse_status    = "summary_line_not_found"
        parse_error     = $null
        summary_line    = $null
        passed          = $null
        failed          = $null
        skipped         = $null
        errors          = $null
        xfailed         = $null
        xpassed         = $null
        deselected      = $null
        warnings        = $null
        collected       = $null
        duration_seconds = $null
        counters_seen   = @()
    }
    if (-not (Test-Path -LiteralPath $StdoutLog -PathType Leaf)) {
        $summary.parse_status = "stdout_log_missing"
        $summary.parse_error = "pytest stdout 日志不存在：$StdoutLog（pytest 可能根本没启动）"
        return $summary
    }

    $durationPattern = '(?i)\bin\s+([0-9]+(?:\.[0-9]+)?)s\s*(?:\([0-9:]+\)\s*)?=*\s*$'
    $counterPattern = '(?i)\b[0-9]+\s+(?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?)\b'
    $verdictOnlyPattern = '(?i)(no tests ran|tests? collected)'
    # 只扫尾部 400 行：summary 行永远在最后，扫全文件在 27 分钟的日志上纯属浪费。
    $tail = @(Get-Content -LiteralPath $StdoutLog -Tail 400 -ErrorAction Stop)
    $candidates = @(
        $tail | Where-Object {
            ($_ -match $durationPattern) -and
            (($_ -match $counterPattern) -or ($_ -match $verdictOnlyPattern))
        }
    )
    if ($candidates.Count -eq 0) {
        $summary.parse_error = (
            "未在 pytest-stdout.log 尾部 400 行内找到 pytest summary 行。" +
            "判定依据：含 'in <秒>s' 且含 passed/failed/error/skipped/'no tests ran'/'collected'。" +
            "常见原因：pytest 崩溃 / 被中断 / 没跑到 summary 行。"
        )
        return $summary
    }

    $line = [string]$candidates[-1]
    $summary.summary_line = $line.Trim()

    $counters = [ordered]@{}
    foreach ($match in [regex]::Matches($line, '(?i)([0-9]+)\s+(passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?)')) {
        $count = [int]$match.Groups[1].Value
        $name = $match.Groups[2].Value.ToLowerInvariant()
        switch -Regex ($name) {
            '^error' { $name = "errors" }
            '^warning' { $name = "warnings" }
        }
        $counters[$name] = $count
    }
    # pytest 的语义里"没出现的类别计数就是 0"，所以只有**确认在 summary 行**时才补 0。
    foreach ($name in @("passed", "failed", "skipped", "errors", "xfailed", "xpassed", "deselected", "warnings")) {
        $summary[$name] = if ($counters.Contains($name)) { $counters[$name] } else { 0 }
    }
    $summary.counters_seen = @($counters.Keys | ForEach-Object { [string]$_ })

    $collectedMatch = [regex]::Match($line, '(?i)([0-9]+)\s+tests? collected')
    if ($collectedMatch.Success) {
        $summary.collected = [int]$collectedMatch.Groups[1].Value
    }
    $durationMatch = [regex]::Match($line, $durationPattern)
    if ($durationMatch.Success) {
        $summary.duration_seconds = [double]::Parse(
            $durationMatch.Groups[1].Value,
            [System.Globalization.CultureInfo]::InvariantCulture
        )
    }
    $summary.parse_status = "ok"
    return $summary
}

function Write-PytestRunEvidence {
    param(
        [Parameter(Mandatory = $true)][string]$RunDir,
        [Parameter(Mandatory = $true)][string]$RunId,
        [Parameter(Mandatory = $true)][string]$StdoutLog,
        [Parameter(Mandatory = $true)][string]$StderrLog,
        [Parameter(Mandatory = $true)][int]$ExitCode,
        [string[]]$TestTargets = @(),
        [string]$PythonExe = "unknown",
        [switch]$PolicyOnly,
        [double]$WallClockSeconds = -1,
        [string]$Stage = "after-pytest"
    )

    $summary = Get-PytestSummaryFromLog -StdoutLog $StdoutLog
    $stdoutBytes = $null
    $stderrBytes = $null
    if (Test-Path -LiteralPath $StdoutLog -PathType Leaf) {
        $stdoutBytes = (Get-Item -LiteralPath $StdoutLog).Length
    }
    if (Test-Path -LiteralPath $StderrLog -PathType Leaf) {
        $stderrBytes = (Get-Item -LiteralPath $StderrLog).Length
    }
    $outcome = if ($ExitCode -eq 0) { "passed" } else { "failed" }
    $wallClock = if ($WallClockSeconds -ge 0) {
        [Math]::Round($WallClockSeconds, 3)
    }
    else {
        $null
    }

    $payload = [ordered]@{
        schema_version    = 1
        kind              = "s1-pytest-summary"
        why               = "27 分钟级的全量回归必须留下 passed/failed 计数；否则结论事后无法复核（=不可复现）"
        generated_at      = [DateTimeOffset]::Now.ToString("o")
        run_id            = $RunId
        written_stage     = $Stage
        policy_only       = [bool]$PolicyOnly
        exit_code         = $ExitCode
        outcome           = $outcome
        passed            = $summary.passed
        failed            = $summary.failed
        skipped           = $summary.skipped
        errors            = $summary.errors
        xfailed           = $summary.xfailed
        xpassed           = $summary.xpassed
        deselected        = $summary.deselected
        warnings          = $summary.warnings
        collected         = $summary.collected
        duration_seconds  = $summary.duration_seconds
        wall_clock_seconds = $wallClock
        summary_line      = $summary.summary_line
        parse_status      = $summary.parse_status
        parse_error       = $summary.parse_error
        counters_seen     = @($summary.counters_seen)
        test_targets      = @($TestTargets)
        python_exe        = $PythonExe
        log_stdout        = [System.IO.Path]::GetFileName($StdoutLog)
        log_stderr        = [System.IO.Path]::GetFileName($StderrLog)
        stdout_log_bytes  = $stdoutBytes
        stderr_log_bytes  = $stderrBytes
    }
    Write-NewUtf8File `
        -Path (Join-Path $RunDir "pytest-summary.json") `
        -Content (($payload | ConvertTo-Json -Depth 6) + [Environment]::NewLine)
    $script:pytestSummaryWritten = $true
}

$finalExit = 97
$beforeCaptured = $false
$beforeParsed = $false
$pythonStarted = $false
$afterCaptured = $false
$delta = $true
$pytestExit = 97
$executionError = $null
$cleanupError = $null
$ownershipSentinel = [Guid]::NewGuid().ToString("N")
$evidenceToken = [Guid]::NewGuid().ToString("N")
$nativePreferenceWasDefined = Test-Path Variable:PSNativeCommandUseErrorActionPreference
if ($nativePreferenceWasDefined) {
    $savedNativePreference = $PSNativeCommandUseErrorActionPreference
}
# 2026-11-19 留证状态（见脚本开头 $pytestStdoutLog 的说明）。
# 先全部初始化到"没发生过"，因为 finally 里的兜底留证要在 StrictMode 下安全读取。
$pytestInvoked = $false
$pytestSummaryWritten = $false
$pytestWallClockSeconds = -1.0
$effectiveArgs = @()
$pythonExe = "unknown"

try {
    # 2026-11-15（reports/125）：开跑前先清扫 24h 前的 vd-s1-* 残留（硬杀/断电也不会累积）。
    Remove-StaleS1RunRoots -TempRoot ([System.IO.Path]::GetTempPath()) -MaxAgeHours 24

    if (-not (Test-PathEqual -Left (Get-Location).Path -Right $projectRoot)) {
        throw "S1 pytest wrapper must run from repository root: $projectRoot"
    }
    if (Test-Path Env:VD_FORMAL_ACK) {
        throw "VD_FORMAL_ACK is forbidden in the S1 pytest wrapper"
    }
    if (Test-Path -LiteralPath $runRoot) {
        throw "Generated run root unexpectedly exists: $runRoot"
    }
    if ($PolicyOnly -and $PytestArgs.Count -gt 0) {
        throw "PolicyOnly uses a fixed test target and accepts no PytestArgs"
    }
    if (-not $PolicyOnly) {
        $safeOptions = @("--collect-only", "-q", "--no-header", "-v", "-x")
        foreach ($argument in $PytestArgs) {
            if ($argument.StartsWith("-")) {
                if ($argument -notin $safeOptions) {
                    throw "Caller-supplied pytest option is not allowlisted: $argument"
                }
            }
            elseif (-not (Test-IsRegressionTarget -Argument $argument)) {
                throw "Pytest target must be an existing path under tests/regression: $argument"
            }
        }
    }

    $env:VD_ENV = "test"
    $env:VD_TEST_RUN_ROOT = $runRoot
    $env:VD_DUCKDB_PATH = Join-Path $runRoot "valuedashboard.duckdb"
    $env:VD_SQLITE_PATH = Join-Path $runRoot "valuedashboard.sqlite"
    $env:VD_TEST_EVIDENCE_ROOT = $runDir
    Remove-Item Env:PYTEST_ADDOPTS -ErrorAction SilentlyContinue
    Remove-Item Env:PYTEST_PLUGINS -ErrorAction SilentlyContinue
    Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
    Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue
    $env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = "1"
    if ($nativePreferenceWasDefined) {
        $PSNativeCommandUseErrorActionPreference = $false
    }
    & $pwshExe -NoProfile -File $preflightScript `
        -Phase Before `
        -EvidenceDir $runDir `
        -CaptureName "before" `
        -EvidenceToken $evidenceToken | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Preflight Before failed"
    }
    $beforeCaptured = $true
    # 2026-10-20 提速：把 wrapper 的 before 捕获作为内层证据基线，并声明
    # post 由 wrapper 写出，避免 conftest 重复哈希 19GB 正式库。
    $env:VD_S1_BASELINE_FINGERPRINT = Join-Path $runDir "pre\before-evidence.json"
    $env:VD_S1_WRAPPER_OWNS_POST = (Join-Path $projectRoot "data")

    try {
        try {
            $beforePath = Join-Path $runDir "pre\before-evidence.json"
            $before = Get-Content -LiteralPath $beforePath -Raw | ConvertFrom-Json -AsHashtable
            $beforeParsed = $true

            if ($PolicyOnly) {
                $effectiveArgs = @(
                    "--noconftest", "-v", "--tb=short", "tests/regression/test_path_isolation.py"
                )
            }
            else {
                New-Item -ItemType Directory -Path $runRoot -ErrorAction Stop | Out-Null
                Assert-NoReparsePoint -Path $runRoot
                Write-NewUtf8File `
                    -Path (Join-Path $runRoot ".vd-s1-owned") `
                    -Content $ownershipSentinel
                # 2026-11-19（测试成本审计）：把逐条耗时**永久留痕**。
                # 以前 `--durations` 从没进过 S1：日志里只有"通过/失败/总时长"，
                # 于是"这 30 分钟花在哪"每次都要重新猜、重新实测（本轮审计就为此花了 1 小时）。
                # `$safeOptions` 白名单会拒掉调用方传的 `--durations`，但**内建**这一条是安全的：
                # 它只多打一段报告、不改任何执行语义。
                $effectiveArgs = @(
                    "--basetemp", (Join-Path $runRoot "pytest-tmp"),
                    "--durations=30"
                ) + $PytestArgs
            }

            # 2026-08-14 红队 P3：优先仓库 venv 解释器（与 vd.bat 一致），
            # 避免 PATH 上的系统 Python（曾为 3.14，依赖集不匹配）静默换血。
            $venvPython = Join-Path $projectRoot ".venv\Scripts\python.exe"
            if (Test-Path -LiteralPath $venvPython) {
                $pythonExe = $venvPython
            }
            else {
                $pythonExe = (Get-Command python -ErrorAction Stop).Source
            }
            # 2026-08-14 红队 P2 门禁：freeze 收窄——允许用户无关 python
            # 进程存在，只追踪本次运行新增且存活的进程。
            $pythonProcessesBefore = @(Get-PythonProcessIds)
            $pythonStarted = $true
            $nativeArgs = @("-m", "pytest") + $effectiveArgs
            if ($nativeArgs | Where-Object { $_ -match "\s" }) {
                throw "Whitespace-bearing pytest arguments are forbidden by the process-tree runner"
            }
            # 2026-11-19 留证加固（本会话实测缺陷，详见脚本开头 $pytestStdoutLog 注释）：
            # 原来这里是 `Start-Process -NoNewWindow -Wait` 且**不重定向输出**，
            # 于是 27 分钟的全量回归跑完，$runDir 里只有数据库指纹，passed/failed 计数
            # 一个都没留下（本轮那个 `1864 passed / 3 skipped / 0 failed / 27:09` 只能手抄）。
            # 现在改成"直连 + Tee-Object"：
            #   · stdout → 控制台（照旧可见，逐行输出，不是攒到最后） + pytest-stdout.log
            #   · stderr → pytest-stderr.log，跑完再回显到控制台（保证控制台仍能看到全部输出）
            # 退出码仍取原生进程的 $LASTEXITCODE（不再经 Start-Process 的 ExitCode，语义相同）；
            # freeze 门禁（下面的 python 存活进程检查）**一行未改**；进程树等待由
            # "管道读到 stdout EOF"（子进程继承句柄，孙进程没退出 EOF 不会来）+
            # 存活进程检查共同保证。
            # ⚠️ 注意：stdout 一旦是管道/文件，pytest 就不再认为自己是 TTY
            # （无 ANSI 颜色、无 \r 进度刷新）—— 这是"必须留证"的必然代价，已记入报告。
            $pytestInvoked = $true
            $pytestStopwatch = [System.Diagnostics.Stopwatch]::StartNew()
            try {
                & $pythonExe @nativeArgs 2> $pytestStderrLog |
                    Tee-Object -FilePath $pytestStdoutLog |
                    Out-Host
                if (Test-Path Variable:LASTEXITCODE) {
                    $pytestExit = [int]$LASTEXITCODE
                }
            }
            finally {
                $pytestStopwatch.Stop()
                $pytestWallClockSeconds = $pytestStopwatch.Elapsed.TotalSeconds
            }
            # stderr 单独落盘，跑完补回显：控制台"仍能看到输出"这条不变。
            if (Test-Path -LiteralPath $pytestStderrLog -PathType Leaf) {
                $stderrLength = (Get-Item -LiteralPath $pytestStderrLog).Length
                if ($stderrLength -gt 0) {
                    try {
                        [Console]::Error.WriteLine("--- pytest stderr（已落盘：$pytestStderrLog）---")
                        Get-Content -LiteralPath $pytestStderrLog | Out-Host
                        [Console]::Error.WriteLine("--- pytest stderr 结束 ---")
                    }
                    catch {}
                }
            }
            # 先落证、再做冻结检查：这样即使下面抛错，本轮结论也已经可以事后复核。
            try {
                Write-PytestRunEvidence `
                    -RunDir $runDir `
                    -RunId $runId `
                    -StdoutLog $pytestStdoutLog `
                    -StderrLog $pytestStderrLog `
                    -ExitCode $pytestExit `
                    -TestTargets $effectiveArgs `
                    -PythonExe $pythonExe `
                    -PolicyOnly:$PolicyOnly `
                    -WallClockSeconds $pytestWallClockSeconds `
                    -Stage "after-pytest"
            }
            catch {
                # 留证失败不改退出码（与 Write-InnerPostFingerprint 的既有约定一致），但必须喊出来。
                try {
                    [Console]::Error.WriteLine(
                        "[WARN] pytest-summary.json 写入失败（本轮结论将没有机器可读证据，日志仍在 $runDir）: $($_.Exception.Message)")
                }
                catch {}
            }
            $pythonProcessesAfter = @(Get-PythonProcessIds)
            $survivors = @(
                $pythonProcessesAfter |
                    Where-Object { $_ -notin $pythonProcessesBefore }
            )
            if ($survivors.Count -gt 0) {
                throw "Python/pytest process(es) survived the process-tree wait: $($survivors -join ',')"
            }
        }
        catch {
            $executionError = $_
            $pytestExit = 97
        }
    }
    finally {
        & $pwshExe -NoProfile -File $preflightScript `
            -Phase After `
            -EvidenceDir $runDir `
            -CaptureName "after" `
            -EvidenceToken $evidenceToken | Out-Null
        if ($LASTEXITCODE -eq 0) {
            try {
                $afterPath = Join-Path $runDir "post\after-evidence.json"
                $after = Get-Content -LiteralPath $afterPath -Raw | ConvertFrom-Json -AsHashtable
                if (-not $beforeParsed) {
                    throw "Before evidence could not be parsed"
                }
                try {
                    $delta = Compare-FormalState -Before $before -After $after -OutputDirectory $runDir
                    $afterCaptured = $true
                    try {
                        Write-InnerPostFingerprint -EvidenceDir $runDir -AfterEvidence $after
                    }
                    catch {
                        [Console]::Error.WriteLine(
                            "Inner post fingerprint write failed: $($_.Exception.Message)"
                        )
                    }
                    $newAfterProcesses = @(
                        $after.python_process_ids |
                            Where-Object { $_ -notin $before.python_process_ids }
                    )
                    if ($newAfterProcesses.Count -gt 0) {
                        $executionError = [System.Management.Automation.ErrorRecord]::new(
                            [System.InvalidOperationException]::new(
                                "Process(es) survived into After capture: $($newAfterProcesses -join ',')"
                            ),
                            "S1SurvivingProcess",
                            [System.Management.Automation.ErrorCategory]::ResourceBusy,
                            $newAfterProcesses
                        )
                        $pytestExit = 97
                    }
                }
                catch {
                    throw "Formal-state comparison failed: $($_.Exception.Message)"
                }
            }
            catch {
                $afterCaptured = $false
                $executionError = $_
            }
        }
    }

    if (-not $afterCaptured) {
        $finalExit = 98
    }
    elseif ($delta) {
        $finalExit = 99
        try {
            [Console]::Error.WriteLine("[FATAL] Formal database state changed; see $runDir\delta-report.json")
        }
        catch {}
    }
    else {
        $finalExit = $pytestExit
        if ($PolicyOnly -and (Test-Path -LiteralPath $runRoot)) {
            $finalExit = 96
            $cleanupError = "PolicyOnly created the forbidden run root: $runRoot"
        }
        if (($pytestExit -eq 0) -and (-not $PolicyOnly)) {
            try {
                Assert-SafeRunTreeForCleanup -Path $runRoot -SentinelValue $ownershipSentinel
                Remove-Item -LiteralPath $runRoot -Recurse -Force -ErrorAction Stop
            }
            catch {
                $cleanupError = $_
                $finalExit = 96
            }

            if ($null -eq $cleanupError) {
                try {
                & $pwshExe -NoProfile -File $preflightScript `
                    -Phase After `
                    -EvidenceDir $runDir `
                    -CaptureName "after-cleanup" `
                    -EvidenceToken $evidenceToken `
                    -MetadataOnly | Out-Null
                if ($LASTEXITCODE -ne 0) {
                        throw "Post-cleanup formal-state capture failed"
                }
                    $postCleanupAfter = Get-Content -LiteralPath (Join-Path $runDir "post\after-cleanup-evidence.json") -Raw |
                        ConvertFrom-Json -AsHashtable
                    $postCleanupDelta = Compare-FormalState `
                        -Before $before `
                        -After $postCleanupAfter `
                        -OutputDirectory $runDir `
                        -FilePrefix "post-cleanup-" `
                        -MetadataOnly
                    if ($postCleanupDelta) {
                        $finalExit = 99
                    }
                    $newPostCleanupProcesses = @(
                        $postCleanupAfter.python_process_ids |
                            Where-Object { $_ -notin $before.python_process_ids }
                    )
                    if (($newPostCleanupProcesses.Count -gt 0) -and ($finalExit -ne 99)) {
                        throw "Process(es) survived into post-cleanup capture: $($newPostCleanupProcesses -join ',')"
                    }
                }
                catch {
                    $executionError = $_
                    if ($finalExit -ne 99) {
                        $finalExit = 98
                    }
                }
            }
        }
    }

    if ($null -ne $executionError) {
        [Console]::Error.WriteLine("S1 execution error: $($executionError.Exception.Message)")
    }
    if ($null -ne $cleanupError) {
        $message = if ($cleanupError -is [string]) { $cleanupError } else { $cleanupError.Exception.Message }
        [Console]::Error.WriteLine("S1 cleanup error: $message")
    }
}
catch {
    [Console]::Error.WriteLine("S1 pytest wrapper failed: $($_.Exception.Message)")
    if ($pythonStarted -and $beforeCaptured -and (-not $afterCaptured)) {
        $finalExit = 98
    }
    elseif ($finalExit -eq 97) {
        $finalExit = 97
    }
}
finally {
    # 2026-11-19 兜底留证：正常路径已在 pytest 退出后立即写过 summary；这里覆盖
    # "pytest 确实跑过、但中途抛错"（如存活进程检查、证据写入异常）的情形，
    # 保证不会出现"跑了 27 分钟却什么都没留下"的空档。
    if ((-not $pytestSummaryWritten) -and $pytestInvoked -and (Test-Path -LiteralPath $runDir -PathType Container)) {
        try {
            Write-PytestRunEvidence `
                -RunDir $runDir `
                -RunId $runId `
                -StdoutLog $pytestStdoutLog `
                -StderrLog $pytestStderrLog `
                -ExitCode $pytestExit `
                -TestTargets $effectiveArgs `
                -PythonExe $pythonExe `
                -PolicyOnly:$PolicyOnly `
                -WallClockSeconds $pytestWallClockSeconds `
                -Stage "finally-safety-net"
        }
        catch {
            try {
                [Console]::Error.WriteLine("[WARN] pytest-summary.json 兜底写入失败: $($_.Exception.Message)")
            }
            catch {}
        }
    }
    # 2026-11-15（reports/125）：**无条件**清理本轮运行根目录（除非 -KeepRunRoot）。
    # 之前只有 pytestExit -eq 0 才删，失败/中断就会永久留在 %TEMP%。
    if (-not $KeepRunRoot -and (Test-Path -LiteralPath $runRoot)) {
        try {
            Assert-SafeRunTreeForCleanup -Path $runRoot -SentinelValue $ownershipSentinel
            # 2026-11-16（reports/126）：Windows 上 pytest 刚退出时子进程句柄可能还没
            # 释放，`Remove-Item -Recurse` 会删掉全部内容但**留下空目录**（实测残留
            # 一个 0 字节目录）。这里重试 3 次，每次间隔 2 秒。
            for ($attempt = 1; $attempt -le 3; $attempt++) {
                Remove-Item -LiteralPath $runRoot -Recurse -Force -ErrorAction SilentlyContinue
                if (-not (Test-Path -LiteralPath $runRoot)) { break }
                Start-Sleep -Seconds 2
            }
            if (Test-Path -LiteralPath $runRoot) {
                Remove-Item -LiteralPath $runRoot -Recurse -Force -ErrorAction Stop
            }
        }
        catch {
            try {
                [Console]::Error.WriteLine(
                    "[WARN] 运行根目录清理失败（请手动删除）: $runRoot — $($_.Exception.Message)")
            }
            catch {}
        }
    }
    elseif ($KeepRunRoot -and (Test-Path -LiteralPath $runRoot)) {
        try { [Console]::Error.WriteLine("[INFO] -KeepRunRoot：保留运行根目录 $runRoot") } catch {}
    }
    try {
        Restore-Environment
        if ($nativePreferenceWasDefined) {
            $PSNativeCommandUseErrorActionPreference = $savedNativePreference
        }
    }
    catch {
        try { [Console]::Error.WriteLine("Environment restoration failed: $($_.Exception.Message)") } catch {}
        if (($finalExit -ne 98) -and ($finalExit -ne 99)) {
            $finalExit = 95
        }
    }
}

exit $finalExit
