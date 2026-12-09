<#
.SYNOPSIS
    Register, inspect, or remove the windowless Windows Task Scheduler job for Feishu AI Avatar.

.DESCRIPTION
    Registers a per-user Windows Task Scheduler job (`FeishuAIAvatarDaemon`) that starts at
    user logon without Administrator privileges and runs `scripts\feishu_inbox_daemon.py`
    via `pythonw.exe` (no console window) with UTF-8 mode enabled and automatic restart policy.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\register-windows-task.ps1 -Install
    powershell -ExecutionPolicy Bypass -File deploy\register-windows-task.ps1 -Status
    powershell -ExecutionPolicy Bypass -File deploy\register-windows-task.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [switch]$Install,
    [switch]$Uninstall,
    [switch]$Status,
    [string]$TaskName = "FeishuAIAvatarDaemon",
    [string]$PythonPath = "",
    [string]$StateDir = "",
    [switch]$NoStart,
    [switch]$UseSchtasks
)

$ErrorActionPreference = "Stop"

$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DaemonScript = Join-Path $RepoDir "scripts\feishu_inbox_daemon.py"

if ([string]::IsNullOrWhiteSpace($StateDir)) {
    if (-not [string]::IsNullOrWhiteSpace($env:FEISHU_AVATAR_STATE_DIR)) {
        $StateDir = $env:FEISHU_AVATAR_STATE_DIR
    } else {
        $StateDir = Join-Path $env:USERPROFILE ".config\feishu-ai-avatar"
    }
}
$LogFile = Join-Path $StateDir "daemon.log"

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
    Write-Host "[WARN] Detected elevated Administrator PowerShell! Please run this script from a standard (non-admin) PowerShell window."
    Write-Host "[WARN] Starting the daemon or LarkAgentX from an Administrator terminal can create elevated orphan processes that standard-user CIM queries cannot inspect or stop."
}

function Invoke-Schtasks {
    param(
        [string[]]$Arguments,
        [switch]$Silent
    )
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        if ($Silent) {
            & $SchtasksBin @Arguments 2>&1 | Out-Null
        } else {
            & $SchtasksBin @Arguments | ForEach-Object { [Console]::Out.WriteLine([string]$_) }
        }
        return [int]$LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevPref
    }
}

function Resolve-PythonWindowless {
    param([string]$ExplicitPath)

    $basePy = $ExplicitPath
    if ([string]::IsNullOrWhiteSpace($basePy)) {
        $pyCmd = Get-Command python -ErrorAction SilentlyContinue
        if ($pyCmd) {
            $basePy = $pyCmd.Source
        } else {
            $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
            if ($pyLauncher) {
                $prevPref = $ErrorActionPreference
                $ErrorActionPreference = "Continue"
                try {
                    $detected = & py -3 -c "import sys; print(sys.executable)" 2>$null
                    if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($detected)) {
                        $basePy = $detected.Trim()
                    }
                } finally {
                    $ErrorActionPreference = $prevPref
                }
            }
        }
    }

    if ([string]::IsNullOrWhiteSpace($basePy) -or -not (Test-Path $basePy)) {
        throw "Python 3.10+ executable not found. Pass -PythonPath <path-to-python.exe> or add Python to PATH."
    }

    $pyDir = Split-Path -Parent $basePy
    $pythonw = Join-Path $pyDir "pythonw.exe"
    if (Test-Path $pythonw) {
        return $pythonw
    }
    Write-Warning "pythonw.exe not found next to $basePy; falling back to $basePy."
    return $basePy
}

function Show-Usage {
    Write-Host "Usage:"
    Write-Host "  powershell -ExecutionPolicy Bypass -File deploy\register-windows-task.ps1 -Install"
    Write-Host "  powershell -ExecutionPolicy Bypass -File deploy\register-windows-task.ps1 -Status"
    Write-Host "  powershell -ExecutionPolicy Bypass -File deploy\register-windows-task.ps1 -Uninstall"
}

if (-not ($Install -or $Uninstall -or $Status)) {
    Show-Usage
    exit 0
}

$hasScheduledTasksCmdlet = (-not $UseSchtasks) -and [bool](Get-Command Register-ScheduledTask -ErrorAction SilentlyContinue)
$SchtasksBin = if (-not [string]::IsNullOrWhiteSpace($env:FEISHU_AVATAR_SCHTASKS_BIN)) {
    $env:FEISHU_AVATAR_SCHTASKS_BIN
} else {
    "schtasks.exe"
}

if ($Status) {
    Write-Host "=== Feishu AI Avatar Windows Task Status ($TaskName) ==="
    if ($hasScheduledTasksCmdlet) {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if (-not $task) {
            Write-Host "[INFO] Task '$TaskName' is not registered."
            exit 1
        }
        $info = Get-ScheduledTaskInfo -TaskName $TaskName
        Write-Host ("TaskName       : {0}" -f $task.TaskName)
        Write-Host ("State          : {0}" -f $task.State)
        Write-Host ("LastRunTime    : {0}" -f $info.LastRunTime)
        Write-Host ("LastTaskResult : {0}" -f $info.LastTaskResult)
        Write-Host ("LogFile        : {0}" -f $LogFile)
        if ($task.Actions.Count -gt 0) {
            Write-Host ("Execute        : {0} {1}" -f $task.Actions[0].Execute, $task.Actions[0].Arguments)
        }
        exit 0
    } else {
        $queryExitCode = Invoke-Schtasks -Arguments @("/Query", "/TN", $TaskName, "/V", "/FO", "LIST")
        exit $queryExitCode
    }
}

if ($Uninstall) {
    Write-Host "Removing scheduled task '$TaskName'..."
    if ($hasScheduledTasksCmdlet) {
        $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if (-not $existing) {
            Write-Host "[INFO] Task '$TaskName' does not exist."
            exit 0
        }
        try {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        } catch {
            # Ignore if task is not currently running
        }
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "[OK]   Unregistered task '$TaskName'."
        exit 0
    } else {
        $null = Invoke-Schtasks -Arguments @("/End", "/TN", $TaskName) -Silent
        $deleteExitCode = Invoke-Schtasks -Arguments @("/Delete", "/TN", $TaskName, "/F")
        if ($deleteExitCode -eq 0) {
            Write-Host "[OK]   Deleted task '$TaskName' via schtasks."
            exit 0
        }
        [Console]::Error.WriteLine("[ERROR] Failed to delete task '$TaskName' via schtasks (exit code $deleteExitCode).")
        exit $deleteExitCode
    }
}

if ($Install) {
    if (-not (Test-Path $DaemonScript)) {
        throw "Daemon script not found at $DaemonScript"
    }
    if (-not (Test-Path $StateDir)) {
        New-Item -ItemType Directory -Path $StateDir -Force | Out-Null
    }

    $pythonExe = Resolve-PythonWindowless -ExplicitPath $PythonPath
    $arguments = "-X utf8 -u `"$DaemonScript`" --state-dir `"$StateDir`" --log-file `"$LogFile`""
    $currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

    Write-Host "Registering windowless scheduled task '$TaskName'..."
    Write-Host "  Executable : $pythonExe"
    Write-Host "  Arguments  : $arguments"
    Write-Host "  WorkDir    : $RepoDir"
    Write-Host "  StateDir   : $StateDir"
    Write-Host "  User       : $currentUser (Limited / no Admin required)"
    Write-Host "  LogFile    : $LogFile"

    if ($hasScheduledTasksCmdlet) {
        $action = New-ScheduledTaskAction `
            -Execute $pythonExe `
            -Argument $arguments `
            -WorkingDirectory $RepoDir
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $currentUser
        $principal = New-ScheduledTaskPrincipal `
            -UserId $currentUser `
            -LogonType Interactive `
            -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet `
            -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries `
            -StartWhenAvailable `
            -MultipleInstances IgnoreNew `
            -ExecutionTimeLimit (New-TimeSpan -Days 0) `
            -RestartCount 999 `
            -RestartInterval (New-TimeSpan -Minutes 1)

        Register-ScheduledTask `
            -TaskName $TaskName `
            -Action $action `
            -Trigger $trigger `
            -Principal $principal `
            -Settings $settings `
            -Description "Feishu AI Avatar multi-lane inbox daemon (windowless pythonw.exe)" `
            -Force | Out-Null

        Write-Host "[OK]   Registered scheduled task '$TaskName'."
        if (-not $NoStart) {
            Start-ScheduledTask -TaskName $TaskName
            Write-Host "[OK]   Started task '$TaskName'."
        }
    } else {
        # Use an XML task definition for schtasks.exe to avoid /TR quote-escaping issues on paths with spaces
        $xmlUser = [System.Security.SecurityElement]::Escape($currentUser)
        $xmlCmd = [System.Security.SecurityElement]::Escape($pythonExe)
        $xmlArgs = [System.Security.SecurityElement]::Escape($arguments)
        $xmlWorkDir = [System.Security.SecurityElement]::Escape($RepoDir)
        $taskXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Feishu AI Avatar multi-lane inbox daemon (windowless pythonw.exe)</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>$xmlUser</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$xmlUser</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$xmlCmd</Command>
      <Arguments>$xmlArgs</Arguments>
      <WorkingDirectory>$xmlWorkDir</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@
        $tmpXml = Join-Path ([System.IO.Path]::GetTempPath()) ("feishu-avatar-task-{0}.xml" -f [System.Guid]::NewGuid().ToString("N"))
        $createExitCode = 0
        try {
            [System.IO.File]::WriteAllText($tmpXml, $taskXml, [System.Text.Encoding]::Unicode)
            $createExitCode = Invoke-Schtasks -Arguments @("/Create", "/TN", $TaskName, "/XML", $tmpXml, "/F")
        } finally {
            if (Test-Path $tmpXml) {
                Remove-Item -Path $tmpXml -Force -ErrorAction SilentlyContinue
            }
        }
        if ($createExitCode -ne 0) {
            [Console]::Error.WriteLine("[ERROR] schtasks /Create failed for task '$TaskName' with exit code $createExitCode.")
            exit $createExitCode
        }
        Write-Host "[OK]   Registered scheduled task '$TaskName' via schtasks."
        if (-not $NoStart) {
            $runExitCode = Invoke-Schtasks -Arguments @("/Run", "/TN", $TaskName)
            if ($runExitCode -ne 0) {
                [Console]::Error.WriteLine("[ERROR] schtasks /Run failed for task '$TaskName' with exit code $runExitCode.")
                exit $runExitCode
            }
            Write-Host "[OK]   Started task '$TaskName'."
        }
    }

    Write-Host ""
    Write-Host "Useful commands:"
    Write-Host "  Check status : powershell -ExecutionPolicy Bypass -File deploy\register-windows-task.ps1 -Status"
    Write-Host "  Tail logs    : Get-Content -Path `"$LogFile`" -Encoding UTF8 -Wait"
    Write-Host "  Uninstall    : powershell -ExecutionPolicy Bypass -File deploy\register-windows-task.ps1 -Uninstall"
    exit 0
}
