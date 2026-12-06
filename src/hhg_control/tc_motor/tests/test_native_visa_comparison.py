"""Exercise the native comparison with simulated VISA replies and no device."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


def test_native_comparison_progresses_only_after_strict_lf_reads(tmp_path):
    powershell = shutil.which("powershell.exe")
    if not powershell:
        pytest.skip("The NI-VISA launcher uses Windows PowerShell.")

    script = Path(__file__).resolve().parents[1] / "check_ni_max_comparison.ps1"
    harness = tmp_path / "simulate_visa.ps1"
    harness.write_text(
        r"""
param($Script, $Folder)
$ErrorActionPreference = 'Stop'
. $Script
$null = New-NiVisaApi  # Compile the real binding without opening any session.
# The simulated controller below is slow PowerShell code; on busy CI runners a
# good reply could miss the physical 300 ms deadline. Only this simulation relaxes it.
$script:NiMaxReceiveDeadlineMs = 5000

# Inject the Windows replacement failure previously observed in the lab checkout.
$publishPath = Join-Path $Folder 'publish.json'
Save-NiMaxReport @{ value = 'old' } $publishPath
$replacement = @{ attempts = 0 }
Save-NiMaxReport @{ value = 'new' } $publishPath -Replace {
    param($source, $destination)
    $replacement.attempts++
    if ($replacement.attempts -eq 1) {
        throw [IO.IOException]::new('Unable to remove the file to be replaced.', 0x80070497)
    }
    if ((Get-Content -Raw $destination | ConvertFrom-Json).value -ne 'old') { throw 'Original report was lost' }
    [IO.File]::Replace($source, $destination, [NullString]::Value)
}
if ($replacement.attempts -ne 2) { throw 'Expected one report replacement retry' }

$api = @{
    Manager = { @{ code = 0; handle = 100 } }
    Open = {
        param($manager, $resource, $accessMode, $timeoutMs)
        if ($manager -ne 100 -or $resource -ne 'ASRL21::INSTR' -or $wire.open) {
            throw 'Unexpected resource or overlapping sessions'
        }
        $expectedMode = if ($case -like 'full*') { @(1, 1, 0, 0, 0)[$wire.opens] }
                        elseif ($lockAfterOpen -or $case -in @('sequence', 'paired') -or $reopen) { 0 }
                        else { 1 }
        $expectedTimeout = if ($expectedMode -eq 0) { 0 } else { 300 }
        if ($accessMode -ne $expectedMode -or $timeoutMs -ne $expectedTimeout) {
            throw 'Unexpected VISA open arguments'
        }
        $wire.open = $true
        $wire.locked = $accessMode -eq 1
        $wire.async = $false
        $wire.opens++
        $wire.writes = 0
        if ($case -eq 'reopen_stale' -and $wire.opens -eq 2) { $wire.rx.Add(0x31) }
        @{ code = 0; handle = 200 }
    }
    Lock = {
        param($handle)
        if (-not $wire.open -or $wire.locked -or $handle -ne 200) { throw 'Unexpected lock request' }
        if ($case -eq 'lock_fault') { return -1 }
        $wire.locked = $true
        0
    }
    Set = {
        param($handle, $attr, $value)
        if (-not $wire.locked) { throw 'Configuration before exclusive lock' }
        if ($attr -eq 0x3FFF0018) { $wire.term = $value }
        0
    }
    Get = {
        param($handle, $attr)
        switch ($attr) {
            0x3FFF00AC { $wire.rx.Count }
            0x3FFF001A { 300 }
            0x3FFF0018 { $wire.term }
            default { throw 'Unexpected VISA attribute' }
        }
    }
    EnableAsync = {
        if (-not $wire.locked -or $wire.opens -ne 5) { throw 'Unexpected async enable' }
        $wire.async = $true
        0
    }
    Write = {
        param($handle, [byte[]]$bytes, $async)
        if (-not $wire.open -or -not $wire.locked -or $handle -ne 200 -or $wire.rx.Count -or $async -ne $wire.async) {
            throw 'Unexpected write'
        }
        $command = [Text.Encoding]::ASCII.GetString($bytes)
        $response = switch -CaseSensitive ($command) {
            "1TS`r`n" { "1TS000033`r`n" }
            "1TP`r`n" { "1TP25.89997`r`n" }
            default { throw 'Unexpected instrument command' }
        }
        $reply = [Text.Encoding]::ASCII.GetBytes($response)
        $wire.writes++
        if (($case -eq 'lf_fault' -and $wire.term -eq 10) -or
            ($case -eq 'counted_fault' -and $wire.term -eq 13) -or
            ($case -eq 'full_recovery' -and $wire.opens -eq 2) -or
            ($case -eq 'sequence' -and $wire.opens -eq 1 -and $wire.writes -eq 7) -or
            ($case -eq 'paired' -and $wire.opens -eq 1 -and $wire.writes -eq 6) -or
            ($reopen -and $case -ne 'reopen_clean' -and $wire.opens -eq 1 -and
                $wire.writes -eq $(if ($case -eq 'reopen_tp') { 1 } else { 2 }))) {
            $reply = [byte[]](0xB1, 0xD5, 0x05, 0x0A)
        }
        if ($case -eq 'reopen_partial' -and $wire.opens -eq 1 -and $wire.writes -eq 2) {
            $reply = [byte[]](0xB1, 0xD5, 0x05)
        }
        if ($case -eq 'reopen_wrong_echo' -and $wire.opens -eq 2 -and $wire.writes -eq 1) {
            $reply = [Text.Encoding]::ASCII.GetBytes("1TS000033`r`n")
        }
        $wire.rx.AddRange($reply)
        if ($case -eq 'reopen_trailing' -and $wire.opens -eq 2 -and $wire.writes -eq 1) {
            $wire.rx.Add(0x31)
        }
        @{ code = 0; count = $bytes.Length; submit = 0 }
    }
    Read = {
        param($handle, $requested, $async)
        if ($async -ne $wire.async) { throw 'Unexpected read API' }
        $n = [Math]::Min($requested, $wire.rx.Count)
        $end = $wire.rx.IndexOf([byte]$wire.term)
        if ($end -ge 0) { $n = [Math]::Min($n, $end + 1) }
        $result = $wire.rx.GetRange(0, $n).ToArray()
        $wire.rx.RemoveRange(0, $n)
        $code = if ($n -eq $requested) { 0x3FFF0006 } else { 0x3FFF0005 }
        @{ code = $code; count = $n; bytes = $result; submit = 0x3FFF009B }
    }
    Close = {
        param($handle)
        if ($handle -eq 100) {
            if ($wire.open -and $case -notlike '*close_fault') { throw 'COM port leaked' }
        } elseif ($case -like '*close_fault') {
            return -1
        } else {
            $wire.open = $false
        }
        0
    }
}

foreach ($case in @('success', 'lf_fault', 'counted_fault', 'close_fault', 'locked_after_open', 'lock_fault',
                    'full_recovery', 'full_close_fault', 'sequence', 'paired',
                    'reopen_clean', 'reopen_ts', 'reopen_tp', 'reopen_partial',
                    'reopen_stale', 'reopen_wrong_echo', 'reopen_trailing', 'reopen_close_fault')) {
    $wire = @{ open = $false; opens = 0; rx = [Collections.Generic.List[byte]]::new() }
    $lockAfterOpen = $case -in @('locked_after_open', 'lock_fault')
    $full = $case -like 'full*'
    $sequence = $case -eq 'sequence'
    $paired = $case -eq 'paired'
    $reopen = $case -like 'reopen*'
    $windows = if ($paired) { 2 } else { 1 }
    $null = Invoke-NiMaxComparison $api 21 (Join-Path $Folder "$case.json") 2 $windows 0 `
        -LockAfterOpen:$lockAfterOpen -FullComparison:$full -SequenceComparison:$sequence -PairedComparison:$paired `
        -ReopenCheck:$reopen
}
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
            "-File", str(harness), str(script), str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    def report(case):
        return json.loads((tmp_path / f"{case}.json").read_text(encoding="utf-8"))

    clean = report("success")
    assert clean["ok"] and clean["port_released"], clean
    assert report("publish") == {"value": "new"}
    assert clean["visa_open"]["access_mode"] == 1
    baseline, mixed, counted = clean["runs"]
    assert [run["name"] for run in clean["runs"]] == [
        "status_only_lf", "mixed_lf", "mixed_counted_cr",
    ]
    assert [run["valid_replies"] for run in clean["runs"]] == [2, 10, 10]
    assert baseline["exchanges"][0]["reads"][0]["requested"] == 64
    assert [row["command"] for row in mixed["exchanges"]] == ["1TP"] + ["1TS"] * 8 + ["1TP"]
    assert [row["command"] for row in mixed["exchanges"]] == [
        row["command"] for row in counted["exchanges"]
    ]
    split = counted["exchanges"][1]["reads"]
    assert [(row["requested"], row["returned"]) for row in split] == [(11, 10), (1, 1)]
    assert split[1]["hex"] == "0A"

    lf_fault = report("lf_fault")
    assert lf_fault["port_released"] and not lf_fault["ok"]
    assert lf_fault["follow_up"].startswith("skipped")
    assert len(lf_fault["runs"]) == 1
    assert lf_fault["runs"][0]["exchanges"][0]["rx_hex"] == "B1 D5 05 0A"

    counted_fault = report("counted_fault")
    assert counted_fault["port_released"] and not counted_fault["ok"]
    assert counted_fault["follow_up"] == "failed"
    failed_exchange = counted_fault["runs"][2]["exchanges"][0]
    assert failed_exchange["rx_hex"] == "B1 D5 05 0A"
    assert failed_exchange["reads"][0]["visa_status"] == "0x3FFF0006"

    close_fault = report("close_fault")
    assert not close_fault["port_released"] and not close_fault["ok"]
    assert close_fault["follow_up"].startswith("skipped")
    assert "Close COM session" in close_fault["runs"][0]["cleanup_error"]

    deferred = report("locked_after_open")
    assert deferred["ok"] and deferred["port_released"]
    assert deferred["visa_open"]["access_mode"] == deferred["visa_open"]["timeout_ms"] == 0
    assert deferred["visa_open"]["lock_after_open"]
    assert [run["valid_replies"] for run in deferred["runs"]] == [2, 10, 10]

    lock_fault = report("lock_fault")
    assert lock_fault["port_released"] and not lock_fault["ok"]
    assert lock_fault["runs"][0]["failure_stage"] == "lock"
    assert lock_fault["runs"][0]["exchanges"] == []
    assert "manager_cleanup_error" not in lock_fault

    comparison = report("full_recovery")
    assert not comparison["ok"] and comparison["port_released"]
    runs = comparison["runs"]
    assert [run["name"] for run in runs] == comparison["planned_runs"]
    assert [run["valid_replies"] for run in runs] == [2, 0, 10, 10, 10]
    assert [run["visa_open"]["access_mode"] for run in runs] == [1, 1, 0, 0, 0]
    assert runs[1]["exchanges"][0]["rx_hex"] == "B1 D5 05 0A"
    assert [row["command"] for row in runs[3]["exchanges"]] == [row["command"] for row in runs[4]["exchanges"]]
    assert runs[3]["exchanges"][1]["term_char"] == runs[4]["exchanges"][1]["term_char"] == 13
    assert runs[4]["exchanges"][0]["reads"][0]["submit_status"] == "0x3FFF009B"
    blocked = report("full_close_fault")
    assert not blocked["port_released"] and len(blocked["runs"]) == 1

    sequence = report("sequence")
    assert sequence["port_released"] and not sequence["ok"]
    first, status, late = sequence["runs"]
    assert sequence["planned_runs"] == ["position_first", "status_only", "position_late"]
    assert [run["visa_open"]["access_mode"] for run in sequence["runs"]] == [0, 0, 0]
    assert first["query_sequence"] == ["1TP"] + ["1TS"] * 8 + ["1TP"]
    assert first["exchanges"][-1]["query_index"] == 7 and first["exchanges"][-1]["ts_index"] == 6
    assert status["query_sequence"] == ["1TS"] * 10
    assert late["query_sequence"] == ["1TS"] * 7 + ["1TP", "1TS", "1TP"]
    assert late["exchanges"][5]["query_index"] == late["exchanges"][5]["ts_index"] == 6
    assert status["ok"] and late["ok"]

    paired = report("paired")
    runs = paired["runs"]
    assert paired["report_type"] == "tc_motor_visa_paired_comparison"
    assert paired["planned_pairs"] == 2 and paired["port_released"] and not paired["ok"]
    assert [run["name"] for run in runs] == ["TP_first", "TS_first", "TS_first", "TP_first"]
    assert [run["pair"] for run in runs] == [1, 1, 2, 2]
    assert [run["valid_replies"] for run in runs] == [5, 10, 10, 10]
    assert [run["ok"] for run in runs] == [False, True, True, True]
    for run in runs:
        assert run["visa_open"]["lock_after_open"] and not run["async_api"]
        assert run["query_sequence"] == ["1" + run["name"][:2]] + ["1TS"] * 8 + ["1TP"]
        assert [row["command"] for row in run["exchanges"]] == run["query_sequence"][:len(run["exchanges"])]
        assert all(row["reads"][0]["requested"] == 64 for row in run["exchanges"])
    fault = runs[0]["exchanges"][-1]
    assert (fault["query_index"], fault["ts_index"], fault["rx_hex"]) == (6, 5, "B1 D5 05 0A")

    no_fault = report("reopen_clean")
    assert no_fault["recovery_outcome"] == "no_fault" and no_fault["ok"]
    assert len(no_fault["runs"]) == 1 and no_fault["runs"][0]["valid_replies"] == 10

    for case, failed_command, probe_commands in (
        ("reopen_ts", "1TS", ["1TP", "1TS"]),
        ("reopen_tp", "1TP", ["1TS", "1TP"]),
    ):
        reopened = report(case)
        assert reopened["port_released"] and not reopened["ok"]
        assert reopened["recovery_outcome"] == "recovered"
        baseline, probe = reopened["runs"]
        assert probe["visa_open"] == baseline["visa_open"]
        bad_reply = baseline["exchanges"][-1]
        assert bad_reply["command"] == failed_command and bad_reply["rx_hex"] == "B1 D5 05 0A"
        assert "reply" not in bad_reply
        assert probe["ok"] and [row["command"] for row in probe["exchanges"]] == probe_commands
        assert all(row["reads"][0]["requested"] == 64 for row in probe["exchanges"])

    stale = report("reopen_stale")
    assert stale["recovery_outcome"] == "failed" and stale["port_released"]
    probe = stale["runs"][1]
    assert probe["error"] == "Unexpected input before request."
    assert len(probe["exchanges"]) == 1 and "written" not in probe["exchanges"][0]

    wrong_echo = report("reopen_wrong_echo")
    assert wrong_echo["recovery_outcome"] == "failed" and wrong_echo["port_released"]
    probe = wrong_echo["runs"][1]
    assert probe["valid_replies"] == 0 and len(probe["exchanges"]) == 1
    assert probe["exchanges"][0]["rx_hex"] == "31 54 53 30 30 30 30 33 33 0D 0A"

    trailing = report("reopen_trailing")
    assert trailing["recovery_outcome"] == "failed" and trailing["port_released"]
    probe = trailing["runs"][1]
    assert probe["error"] == "Unexpected trailing input."
    assert probe["valid_replies"] == 0 and len(probe["exchanges"]) == 1

    partial = report("reopen_partial")
    assert partial["recovery_outcome"] == "not_attempted" and len(partial["runs"]) == 1
    assert partial["runs"][0]["exchanges"][-1]["rx_hex"] == "B1 D5 05"
    reopen_close = report("reopen_close_fault")
    assert reopen_close["recovery_outcome"] == "not_attempted" and len(reopen_close["runs"]) == 1
    assert not reopen_close["port_released"]
