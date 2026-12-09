# Start the analyzer in a dedicated, invisible MATLAB COM server and stop that
# server once its last figure closes.
#
# Usage (matlab_bridge.hidden_matlab_launch builds this):
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File launch_matlab_hidden.ps1 <command> <logPath> [quiet]
#
#   command  MATLAB code that opens the analyzer.
#   logPath  UTF-16 log; ServerPid/ServerHostPid lines let a caller stop exactly
#            this server if this script is killed.
#   quiet    Any third argument: log failures without a message box (tests).
#
# Port of the former launch_matlab_hidden.vbs (VBScript is being removed from
# Windows). Same COM server, same steps, same log lines and exit codes.
# Keep this file ASCII: Windows PowerShell 5.1 reads a UTF-8 file without a BOM
# as the ANSI code page.

$ErrorActionPreference = 'Stop'

$command = [string]$args[0]
$logPath = [string]$args[1]
$quiet = ($args.Count -gt 2)
$engine = $null
$serverPid = ''
$serverHostPid = ''

# COM errors that mean "busy, try again": RPC_E_CALL_REJECTED, RPC_E_SERVERCALL_RETRYLATER.
$retryCodes = @(-2147418111, -2147417846)

function Write-Log([string]$message) {
    # Appends one line; a new file starts with a UTF-16 LE byte-order mark.
    try {
        [System.IO.File]::AppendAllText($logPath, $message + "`r`n", [System.Text.Encoding]::Unicode)
    } catch {
        # Same as the VBScript: an unwritable log never stops the launcher.
    }
}

function Get-ComFailure($record) {
    # PowerShell wraps COM errors; return the innermost COM error code and text.
    $exception = $record.Exception
    $found = $null
    while ($null -ne $exception) {
        if ($exception -is [System.Runtime.InteropServices.COMException]) { $found = $exception }
        $exception = $exception.InnerException
    }
    if ($null -eq $found) {
        $found = $record.Exception
        while ($null -ne $found.InnerException) { $found = $found.InnerException }
    }
    return @{ Code = $found.HResult; Message = $found.Message }
}

function Invoke-Checked([scriptblock]$call) {
    # Runs one COM call; any error ends the launch through Fail (VBScript CheckError).
    try {
        return (& $call)
    } catch {
        Fail (Get-ComFailure $_).Message
    }
}

function Test-MatlabHost([string]$processId) {
    # True only for a running "MATLAB.exe ... /MLAutomation" COM host process.
    if ($processId.Length -eq 0) { return $false }
    try {
        foreach ($process in @(Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$processId")) {
            if ($process.Name -ieq 'matlab.exe' -and [string]$process.CommandLine -match '(?i)/MLAutomation') { return $true }
        }
    } catch { }
    return $false
}

function Test-ServerRunning {
    # True only while the logged PID is still a MATLAB.exe process.
    if ($serverPid.Length -eq 0) { return $false }
    try {
        foreach ($process in @(Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$serverPid")) {
            if ($process.Name -ieq 'matlab.exe') { return $true }
        }
    } catch { }
    return $false
}

function Test-HostRunning {
    return (Test-MatlabHost $serverHostPid)
}

function Get-ServerHost {
    # R2026b runs the COM server as two processes: a small
    # "MATLAB.exe /MLAutomation -Embedding" host and the real MATLAB under it.
    # Return the host's PID ("" if there is none) so both can be stopped: once
    # the COM client is gone, quitting MATLAB alone leaves the host running.
    if ($serverPid.Length -eq 0) { return '' }
    try {
        foreach ($process in @(Get-CimInstance -ClassName Win32_Process -Filter "ProcessId=$serverPid")) {
            $parent = [string]$process.ParentProcessId
            if (Test-MatlabHost $parent) { return $parent }
        }
    } catch { }
    return ''
}

function Stop-ProcessTree([string]$processId) {
    $taskkill = Join-Path $env:SystemRoot 'System32\taskkill.exe'
    Start-Process -FilePath $taskkill -ArgumentList @('/PID', $processId, '/T', '/F') -WindowStyle Hidden -Wait
}

function Stop-Engine {
    # A busy server can reject Quit. Retry for up to 10 s, then force-stop the
    # server this script created (never another MATLAB): its COM host process
    # when known, which with /T also stops MATLAB itself.
    $quitAccepted = $false
    $lastError = ''
    for ($attempt = 1; $attempt -le 20; $attempt++) {
        try {
            [void]$engine.Quit()
            $quitAccepted = $true
            break
        } catch {
            $lastError = (Get-ComFailure $_).Message
            Start-Sleep -Milliseconds 500
        }
    }
    if (-not $quitAccepted) { Write-Log ("QuitFailed: " + $lastError) }
    # Even after an accepted Quit, MATLAB or its COM host was seen still running
    # 30 s later on a heavily loaded PC. Wait up to 30 s, then stop them.
    for ($attempt = 1; $attempt -le 60; $attempt++) {
        if (-not (Test-ServerRunning) -and -not (Test-HostRunning)) { return }
        Start-Sleep -Milliseconds 500
    }
    try {
        if (Test-HostRunning) {
            Stop-ProcessTree $serverHostPid
        } elseif (Test-ServerRunning) {
            Stop-ProcessTree $serverPid
        }
    } catch { }
    Write-Log "ServerForceStopped"
}

function Fail([string]$message) {
    Write-Log $message
    if (-not $quiet) {
        try {
            Add-Type -AssemblyName System.Windows.Forms
            [void][System.Windows.Forms.MessageBox]::Show(
                "Analysis could not start: " + $message + "`r`nDetails: " + $logPath,
                "Analysis startup",
                [System.Windows.Forms.MessageBoxButtons]::OK,
                [System.Windows.Forms.MessageBoxIcon]::Error)
        } catch { }
    }
    if ($null -ne $engine) { Stop-Engine }
    exit 1
}

# "Single" creates a dedicated server; never hide an existing MATLAB session.
# Created directly, not through Invoke-Checked: returning a COM object from a
# function can make PowerShell enumerate it.
try {
    $engine = New-Object -ComObject 'Matlab.Application.Single'
} catch {
    Fail (Get-ComFailure $_).Message
}
Invoke-Checked { $engine.Visible = 0 }
# Logged so a caller can stop exactly this server if this script is killed.
[void](Invoke-Checked { $engine.Execute("hhg_server_pid=feature('getpid');") })
$serverPid = [string](Invoke-Checked { [int64]$engine.GetVariable('hhg_server_pid', 'base') })
Write-Log ("ServerPid=" + $serverPid)
$serverHostPid = Get-ServerHost
if ($serverHostPid.Length -gt 0) { Write-Log ("ServerHostPid=" + $serverHostPid) }
Write-Log ("BackendVisible=" + [string][int](Invoke-Checked { $engine.Visible }))

# Backup for when this script is killed: the server then stops itself about
# 30 s after its last window closes (hhg_exit_when_unused.m). Started before
# the analyzer, so a kill during a slow startup is covered too.
$companion = (Join-Path $PSScriptRoot 'matlab').Replace("'", "''")
[void](Invoke-Checked { $engine.Execute("hhg_watch_error='';try,addpath('" + $companion + "');hhg_exit_when_unused('start',[" + $serverHostPid + "]);catch hhg_exception,hhg_watch_error=getReport(hhg_exception,'extended','hyperlinks','off');end") })
$failure = [string](Invoke-Checked { $engine.GetVariable('hhg_watch_error', 'base') })
if ($failure.Length -gt 0) { Fail $failure }

$output = Invoke-Checked { $engine.Execute("hhg_launch_error='';try," + $command + ";catch hhg_exception,hhg_launch_error=getReport(hhg_exception,'extended','hyperlinks','off');end") }
Write-Log ([string]$output)
$failure = [string](Invoke-Checked { $engine.GetVariable('hhg_launch_error', 'base') })
if ($failure.Length -gt 0) { Fail $failure }
Invoke-Checked { $engine.Visible = 0 }
Write-Log ("AnalyzerReady; BackendVisible=" + [string][int](Invoke-Checked { $engine.Visible }))

while ($true) {
    Start-Sleep -Milliseconds 500
    try {
        [void]$engine.Execute("hhg_open_count=numel(findall(groot,'Type','figure'));")
    } catch {
        $failed = Get-ComFailure $_
        # Busy (RETRYLATER) and rejected calls are retried on the next pass.
        if ($retryCodes -notcontains $failed.Code) {
            if (-not (Test-ServerRunning)) {
                # The server stopped itself (e.g. the backup timer): nothing to quit.
                Write-Log "ServerExited"
                exit 0
            }
            Fail $failed.Message
        }
        continue
    }
    $count = Invoke-Checked { [double]$engine.GetVariable('hhg_open_count', 'base') }
    $visible = 0
    try { $visible = [int]$engine.Visible } catch { }
    if ($count -eq 0 -and $visible -eq 0) { break }
}
Stop-Engine
[void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($engine)
$engine = $null
exit 0
