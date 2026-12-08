Option Explicit
Dim engine, files, command, logPath, output, failure, failureCode, count, quiet, stream, serverPid, serverHostPid, companion
Set files = CreateObject("Scripting.FileSystemObject")
command = WScript.Arguments(0)
logPath = WScript.Arguments(1)
quiet = (WScript.Arguments.Count > 2)
serverPid = ""
serverHostPid = ""
On Error Resume Next
' Single creates a dedicated server; never hide an existing MATLAB session.
Set engine = CreateObject("Matlab.Application.Single")
CheckError
engine.Visible = 0
CheckError
' Logged so a caller can stop exactly this server if this script is killed.
output = engine.Execute("hhg_server_pid=feature('getpid');")
CheckError
serverPid = CStr(engine.GetVariable("hhg_server_pid", "base"))
CheckError
WriteLog "ServerPid=" & serverPid
serverHostPid = ServerHost()
If Len(serverHostPid) > 0 Then WriteLog "ServerHostPid=" & serverHostPid
WriteLog "BackendVisible=" & CStr(engine.Visible)
' Backup for when this script is killed: the server then stops itself about
' 30 s after its last window closes (hhg_exit_when_unused.m). Started before
' the analyzer, so a kill during a slow startup is covered too.
companion = Replace(files.GetParentFolderName(WScript.ScriptFullName) & "\matlab", "'", "''")
output = engine.Execute("hhg_watch_error='';try,addpath('" & companion & "');hhg_exit_when_unused('start',[" & serverHostPid & "]);catch hhg_exception,hhg_watch_error=getReport(hhg_exception,'extended','hyperlinks','off');end")
CheckError
failure = engine.GetVariable("hhg_watch_error", "base")
CheckError
If Len(CStr(failure)) > 0 Then Fail CStr(failure)
output = engine.Execute("hhg_launch_error='';try," & command & ";catch hhg_exception,hhg_launch_error=getReport(hhg_exception,'extended','hyperlinks','off');end")
CheckError
WriteLog CStr(output)
failure = engine.GetVariable("hhg_launch_error", "base")
CheckError
If Len(CStr(failure)) > 0 Then Fail CStr(failure)
engine.Visible = 0
CheckError
WriteLog "AnalyzerReady; BackendVisible=" & CStr(engine.Visible)
Do
    WScript.Sleep 500
    Err.Clear
    output = engine.Execute("hhg_open_count=numel(findall(groot,'Type','figure'));")
    If Err.Number = 0 Then
        count = engine.GetVariable("hhg_open_count", "base")
        CheckError
        If count = 0 And engine.Visible = 0 Then Exit Do
    Else
        failureCode = Err.Number
        failure = Err.Description
        Err.Clear
        ' Busy (RETRYLATER) and rejected calls are retried on the next pass.
        If failureCode <> -2147418111 And failureCode <> -2147417846 Then
            If Not ServerRunning() Then
                ' The server stopped itself (e.g. the backup timer): nothing to quit.
                WriteLog "ServerExited"
                WScript.Quit 0
            End If
            Fail failure
        End If
    End If
Loop
QuitEngine
Set engine = Nothing
WScript.Quit 0

Sub QuitEngine
    ' A busy server can reject Quit; under On Error Resume Next that used to be
    ' ignored silently and left the hidden server running. Retry for up to 10 s,
    ' then force-stop the server this script created (never another MATLAB):
    ' its COM host process when known, which with /T also stops MATLAB itself.
    Dim attempt, lastError, quitAccepted
    quitAccepted = False
    For attempt = 1 To 20
        Err.Clear
        engine.Quit
        If Err.Number = 0 Then
            quitAccepted = True
            Exit For
        End If
        lastError = Err.Description
        WScript.Sleep 500
    Next
    Err.Clear
    If Not quitAccepted Then WriteLog "QuitFailed: " & lastError
    ' Even after an accepted Quit, MATLAB or its COM host was seen still running
    ' 30 s later on a heavily loaded PC. Wait up to 30 s, then stop them.
    For attempt = 1 To 60
        If Not ServerRunning() And Not HostRunning() Then Exit Sub
        WScript.Sleep 500
    Next
    If HostRunning() Then
        CreateObject("WScript.Shell").Run "taskkill /PID " & serverHostPid & " /T /F", 0, True
    ElseIf ServerRunning() Then
        CreateObject("WScript.Shell").Run "taskkill /PID " & serverPid & " /T /F", 0, True
    End If
    WriteLog "ServerForceStopped"
End Sub

Function HostRunning
    HostRunning = False
    If Len(serverHostPid) > 0 Then HostRunning = IsMatlabHost(serverHostPid)
End Function

Function ServerRunning
    ' True only while the logged PID is still a MATLAB.exe process.
    Dim found, process
    On Error Resume Next
    ServerRunning = False
    If Len(serverPid) = 0 Then Exit Function
    Set found = GetObject("winmgmts:\\.\root\cimv2").ExecQuery("SELECT Name FROM Win32_Process WHERE ProcessId=" & serverPid)
    If Err.Number <> 0 Then Exit Function
    For Each process In found
        If LCase(process.Name) = "matlab.exe" Then ServerRunning = True
    Next
End Function

Function ServerHost
    ' R2026b runs the COM server as two processes: a small
    ' "MATLAB.exe /MLAutomation -Embedding" host and the real MATLAB under it.
    ' Return the host's PID ("" if there is none) so both can be stopped: once
    ' the COM client is gone, quitting MATLAB alone leaves the host running.
    Dim found, process
    On Error Resume Next
    ServerHost = ""
    If Len(serverPid) = 0 Then Exit Function
    Set found = GetObject("winmgmts:\\.\root\cimv2").ExecQuery("SELECT ParentProcessId FROM Win32_Process WHERE ProcessId=" & serverPid)
    If Err.Number <> 0 Then Exit Function
    For Each process In found
        If IsMatlabHost(CStr(process.ParentProcessId)) Then ServerHost = CStr(process.ParentProcessId)
    Next
End Function

Function IsMatlabHost(pid)
    ' True only for a running "MATLAB.exe ... /MLAutomation" COM host process.
    Dim found, process
    On Error Resume Next
    IsMatlabHost = False
    Set found = GetObject("winmgmts:\\.\root\cimv2").ExecQuery("SELECT Name, CommandLine FROM Win32_Process WHERE ProcessId=" & pid)
    If Err.Number <> 0 Then Exit Function
    For Each process In found
        If LCase(process.Name) = "matlab.exe" And InStr(1, process.CommandLine, "/MLAutomation", vbTextCompare) > 0 Then IsMatlabHost = True
    Next
End Function

Sub WriteLog(message)
    Set stream = files.OpenTextFile(logPath, 8, True, -1)
    stream.WriteLine message
    stream.Close
End Sub

Sub CheckError
    If Err.Number <> 0 Then
        Dim message
        message = Err.Description
        Err.Clear
        Fail message
    End If
End Sub

Sub Fail(message)
    WriteLog message
    If Not quiet Then MsgBox "Analysis could not start: " & message & vbCrLf & "Details: " & logPath, vbCritical, "Analysis startup"
    If IsObject(engine) Then QuitEngine
    WScript.Quit 1
End Sub
