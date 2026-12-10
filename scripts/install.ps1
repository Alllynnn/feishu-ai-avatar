<#
.SYNOPSIS
    Feishu AI Avatar — Windows One-Click Installer, Setup & Verification Script.

.DESCRIPTION
    Checks Python 3.10+ and optional dependencies (`lark-cli`, `ffmpeg`), compiles all Python
    scripts, optionally runs `scripts\setup.py`, runs the unit test suite, executes `--doctor`,
    and optionally registers the windowless Task Scheduler job (`FeishuAIAvatarDaemon`).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\install.ps1
    powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -RunSetup -RegisterTask
    powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -SkipTests
#>
[CmdletBinding()]
param(
    [switch]$RunSetup,
    [switch]$RegisterTask,
    [switch]$SkipTests,
    [switch]$DoctorOnly,
    [string]$PythonBin = "",
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$SetupArgs
)

$ErrorActionPreference = "Stop"

# Enforce UTF-8 output in PowerShell console
try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
} catch {
    # Ignore in non-interactive hosts
}
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

Write-Host "============================================================"
Write-Host "  Feishu AI Avatar — Windows Installer & Bootstrap"
Write-Host "  Repo: $RepoDir"
Write-Host "============================================================"

function Test-IsAdministrator {
    try {
        $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = New-Object System.Security.Principal.WindowsPrincipal($identity)
        return $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch {
        return $false
    }
}

if (Test-IsAdministrator) {
    Write-Host "[WARN] Detected elevated Administrator PowerShell! Please run Feishu AI Avatar in a standard (non-admin) PowerShell window."
    Write-Host "[WARN] Running as Administrator can leave elevated LarkAgentX / daemon processes whose CommandLine cannot be inspected or stopped by standard-user CIM queries."
}

function Invoke-NativeCommand {
    param(
        [string]$Executable,
        [string[]]$Arguments
    )
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $Executable @Arguments | ForEach-Object { [Console]::Out.WriteLine([string]$_) }
        return [int]$LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevPref
    }
}

function Find-Python310Plus {
    param([string]$Preferred)

    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($Preferred)) {
        $candidates += $Preferred
    }
    foreach ($name in @("python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) {
            $candidates += $cmd.Source
        }
    }
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        $prevPref = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $detected = & py -3 -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($detected)) {
                $candidates += $detected.Trim()
            }
        } finally {
            $ErrorActionPreference = $prevPref
        }
    }

    foreach ($cand in ($candidates | Select-Object -Unique)) {
        if (-not (Test-Path $cand)) { continue }
        $prevPref = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $verStr = & $cand -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')" 2>$null
            if ($LASTEXITCODE -ne 0) { continue }
            & $cand -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) {
                return @{ Path = $cand; Version = $verStr.Trim() }
            }
        } finally {
            $ErrorActionPreference = $prevPref
        }
    }
    return $null
}

$pyInfo = Find-Python310Plus -Preferred $PythonBin
if (-not $pyInfo) {
    [Console]::Error.WriteLine("[ERROR] Python 3.10+ not found. Install Python 3.10+ from https://www.python.org/downloads/windows/ and ensure 'Add Python to PATH' is enabled.")
    exit 1
}

$PyExe = $pyInfo.Path
Write-Host ("[INFO] Detected Python {0} ({1})" -f $pyInfo.Version, $PyExe)

$pythonw = Join-Path (Split-Path -Parent $PyExe) "pythonw.exe"
if (Test-Path $pythonw) {
    Write-Host "[INFO] Found pythonw.exe (windowless background runner): $pythonw"
} else {
    Write-Host "[WARN] pythonw.exe not found next to $PyExe (background task will fall back to python.exe)."
}

# Check optional dependencies
$larkCli = $null
foreach ($name in @("lark-cli.exe", "lark-cli.cmd", "lark-cli")) {
    $c = Get-Command $name -ErrorAction SilentlyContinue
    if ($c) { $larkCli = $c.Source; break }
}
if (-not $larkCli -and $env:APPDATA) {
    $npmLark = Join-Path $env:APPDATA "npm\lark-cli.cmd"
    if (Test-Path $npmLark) { $larkCli = $npmLark }
}
if ($larkCli) {
    Write-Host "[INFO] Official lark-cli found: $larkCli"
} else {
    Write-Host "[WARN] Official lark-cli not found (optional; needed for Feishu Bot cards & OpenAPI replies)."
}

$ffmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue
if ($ffmpeg) {
    Write-Host "[INFO] ffmpeg found: $($ffmpeg.Source)"
} else {
    Write-Host "[WARN] ffmpeg not found (optional; needed only if multimodal audio/video gating is enabled)."
}

if ($DoctorOnly) {
    Write-Host ""
    $docOnlyRc = Invoke-NativeCommand -Executable $PyExe -Arguments @((Join-Path $RepoDir "scripts\setup.py"), "--doctor")
    exit $docOnlyRc
}

# 1. Syntax check across all Python scripts
Write-Host ""
Write-Host "[INFO] Running Python syntax check..."
$pyFiles = Get-ChildItem -Path (Join-Path $RepoDir "scripts") -Filter "*.py" | ForEach-Object { $_.FullName }
$compileRc = Invoke-NativeCommand -Executable $PyExe -Arguments (@("-m", "py_compile") + $pyFiles)
if ($compileRc -ne 0) {
    [Console]::Error.WriteLine("[ERROR] Syntax check failed (exit code $compileRc).")
    exit $compileRc
}
Write-Host "[OK]   All scripts compiled cleanly."

# 2. Optional interactive/CLI setup wizard
if ($RunSetup -or ($SetupArgs -and $SetupArgs.Count -gt 0)) {
    Write-Host ""
    Write-Host "[INFO] Running setup wizard..."
    $setupInvokeArgs = @((Join-Path $RepoDir "scripts\setup.py"))
    if ($SetupArgs) {
        $setupInvokeArgs += $SetupArgs
    }
    $setupRc = Invoke-NativeCommand -Executable $PyExe -Arguments $setupInvokeArgs
    if ($setupRc -ne 0) {
        [Console]::Error.WriteLine("[ERROR] setup.py exited with code $setupRc.")
        exit $setupRc
    }
}

# 3. Unit tests
if (-not $SkipTests) {
    Write-Host ""
    Write-Host "[INFO] Running unit tests..."
    Push-Location $RepoDir
    try {
        $testRc = Invoke-NativeCommand -Executable $PyExe -Arguments @("-m", "unittest", "discover", "-s", "tests", "-v")
        if ($testRc -ne 0) {
            [Console]::Error.WriteLine("[ERROR] Unit tests failed with exit code $testRc.")
            exit $testRc
        }
    } finally {
        Pop-Location
    }
    Write-Host "[OK]   All unit tests passed."
}

# 4. Environment doctor
Write-Host ""
Write-Host "[INFO] Running doctor check..."
$doctorRc = Invoke-NativeCommand -Executable $PyExe -Arguments @((Join-Path $RepoDir "scripts\setup.py"), "--doctor")
if ($doctorRc -ne 0) {
    Write-Host "[WARN] Doctor reported items to configure (run with -RunSetup to initialize config.json)."
}

# 5. Optional Task Scheduler registration
if ($RegisterTask) {
    Write-Host ""
    Write-Host "[INFO] Registering Windows Task Scheduler background daemon..."
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & (Join-Path $RepoDir "deploy\register-windows-task.ps1") -Install -PythonPath $PyExe
        $taskRc = [int]$LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevPref
    }
    if ($taskRc -ne 0) {
        [Console]::Error.WriteLine("[ERROR] Failed to register Windows scheduled task (exit code $taskRc).")
        exit $taskRc
    }
}

Write-Host ""
Write-Host "Next steps:"
Write-Host "  1. Initialize config (if not done): powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -RunSetup"
Write-Host "  2. Verify environment            : python scripts\setup.py --doctor"
Write-Host "  3. Foreground dry-run            : python scripts\feishu_inbox_daemon.py"
Write-Host "  4. Windowless auto-start daemon  : powershell -ExecutionPolicy Bypass -File deploy\register-windows-task.ps1 -Install"
exit 0
