# TC motor development handoff

**Goal.** Replace the legacy LabVIEW TC motor control with reliable, bounded
move-and-settle scans in LabSoftware. The lab's Newport SMC100CC firmware 3.1.2
drives an LTA-HS on COM21, axis 1. The link uses 57600 baud, 8N1 and XON/XOFF.
Intermittent raw reply corruption is unresolved. Physical scan acceptance is
pending.

**Baseline.** Use the current remote tip of `codex/smc100-motor-control`.
Confirm the checkout and preserve existing user edits. The local working
branch may have patch-equivalent commits with different SHAs because the
motor changes were pushed from an isolated checkout. Current lab evidence is in the
[serial evidence record](motor_serial_evidence.md). The
[operator guide](motor_smc100.md) covers running the app and the lab check.

On November 30, stationary GUI inspection recovered repeatedly on fresh
sessions and exported a cached setup report. Two persistent-session endurance
runs stopped at raw corruption. Both reports identify LabVIEW-reference
readback with unverified mm units. The operator reported using the intended
test mode for the second run. The report did not record the profile selection,
so verify the lab build and actual connection path before assuming which
motion configuration was exercised.

## Copy-paste prompt for the next agent

```text
Continue the TC motor investigation in LabSoftware. The goal is dependable
repeated scans at a practical pace, with verified arrival and a safe response
to loss of communication. The system is a Newport SMC100CC (firmware 3.1.2)
with an LTA-HS on COM21, axis 1, at 57600 baud, 8N1, XON/XOFF. The operator
reports that legacy LabVIEW worked in experiments.

Start at the current remote tip of codex/smc100-motor-control. Read AGENTS.md,
docs/project_layout.md, and the motor operator guide, evidence, and handoff
under src/hhg_control/tc_motor/docs/. Preserve existing local edits. Use the
saved reports and trace where available, and verify which code, serial
settings, and connection path the lab actually exercised.

Diagnose the intermittent corrupt replies, implement any supported fix, and
validate it offline. Stationary inspection can recover on a fresh session.
Persistent endurance has failed at two cadences. These observations leave the
cause open. Choose the investigation and fix based on the evidence. Favor
robustness over peak speed, with useful throughput measured on successful runs.

Preserve the controller's power, reference/zero, existing settings, and reviewed
travel limits. Preserve strict reply validation, exclusive I/O ownership,
bounded deadlines, and STOP/close behavior. Keep initial physical checks
stationary and limited to TS/TP. Ask before hardware access or pushes. Keep
motion pending until the intended motion path and supervised acceptance are
verified. Leave unrelated camera and analysis work out of scope.

Report what was established, the exact commits, and separate results for
offline tests, CI, and physical validation. If the evidence still leaves the
cause open, propose the most discriminating next test and what each outcome
would establish.
```

Open the raw downloads by filename when available. Request only missing evidence
needed for the next decision. Raw captures remain in the lab's report exchange.

## P0 · Analyze the paired report

Mode 4 plans 20 pairs. Each pair opens two exclusive, synchronous LF sessions
with lock-after-open and one-second send spacing:

- `TP_first` sends `TP`, eight `TS`, then `TP`.
- `TS_first` sends nine `TS`, then `TP`.
- Pair order alternates. A bad query ends its session, and the next session
  starts after successful cleanup. Setup or cleanup failure stops the run.

1. Record commit, report filename and timestamp, resource, axis, process
   bitness, VISA DLL version, nominal settings and any change to the lab setup.
   Check `planned_pairs`, available `runs`, `port_released`, and manager cleanup.
2. Group by `pair` and arm `name`. Check actual command order and distinguish
   missing arms, setup failures, first-command faults, later query faults, and
   cleanup failures. Count commands 2–10 only in arms that reach command 2.
   Report the number of sessions reaching each command when comparing indexes.
3. Report how many pairs have both arms eligible for the shared commands and
   the discordant outcomes in each direction. Keep incomplete pairs visible.
   Preserve `command`, `query_index`, `ts_index`, `send_offset_ms`,
   `elapsed_ms`, `rx_hex` and native return codes for each fault. Show malformed
   replies and timeouts separately.
4. A repeatable TP-first excess would support a first-exchange effect under
   these settings. Compare whether the result follows arm order or elapsed time.
   The first `TS` also clears the controller's error buffer, so any difference
   concerns the complete first exchange. A clean or small sample leaves
   intermittent failure possible.

## Engineering boundaries

- Follow [AGENTS.md](../../../../AGENTS.md) and the
  [raw data policy](../../../../docs/raw_data_integrity_policy.md). Keep motor
  changes inside this package unless a shared integration change is required.
- Physical communication and physical motion require explicit lab authorization.
  Arrange any lab check with the operator. For this diagnosis keep the stage
  stationary and retain the profile lock. Leave calibration and motion approval
  to the [operator acceptance procedure](motor_smc100.md#physical-calibration-and-acceptance).
- Keep exclusive ownership, fixed query allowlists in diagnostic modes,
  bounded deadlines, raw-byte evidence, and cleanup on all exits. Retain
  strict ASCII/CRLF/address/command validation. Reject corruption and retain
  the original bytes. Keep transport selection explicit and preserve the
  single bounded fresh-session retry per eligible inspection poll.
- Preserve one worker's ownership of I/O, pre-dispatch cancel/deadline checks,
  no automatic `PA` retry, latching on uncertainty, existing servo holding,
  and explicit release when verified STOP is unavailable. Keep native position
  separate from verified mm in reports and motion decisions.

## Verify and hand back

Run focused offline tests from the repository root after code changes. On
Windows, use the existing checkout environment and refreshed process PATH:

```powershell
$env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + $env:Path
.\.venv\Scripts\python.exe -m pytest -q src/hhg_control/tc_motor/tests
```

Check [CI](../../../../.github/workflows/tests.yml) and
[pytest configuration](../../../../pyproject.toml). Use a short clean export
with only `.[test]` installed for full offline validation of the proposed
commit. Run the full offline suite before an authorized code push. Keep Qt
checks synchronized with the actual GUI state. In particular, wait for the
window to close after the worker finishes. Keep disposable exports outside
test collection paths. Documentation-only changes generally need a checked
diff and Markdown link validation.

Hand back the commit and changed files, the supported conclusion and remaining
hypotheses, test counts and Python versions, and the single next authorized
lab action with its expected report. Report local tests, GitHub Actions for
the exact pushed commit and physical results separately. For any authorized
push, inspect each Python matrix job before calling CI green. Preserve other
working-tree changes.

[Historical implementation checkpoint](https://github.com/OmerPasternak/LabSoftware/blob/424b1c8f588e0b922ccd1b9ff0234e7ae02ed815/src/hhg_control/tc_motor/docs/motor_development_handoff.md)
retains the original release and test-consolidation notes.
