# TC motor development handoff

**Open problem.** The lab's Newport LTA-HS/SMC100 link on COM21, axis 1, delivers
intermittently corrupt raw replies over both Windows Direct serial and native
VISA. The cause remains open and physical motion acceptance is pending.

**Baseline.** The paired diagnostic was added in
[`424b1c8`](https://github.com/OmerPasternak/LabSoftware/commit/424b1c8f588e0b922ccd1b9ff0234e7ae02ed815)
on `codex/smc100-motor-control`. Confirm the branch tip, worktree status and
existing changes before starting. Current lab evidence is in the
[serial evidence record](motor_serial_evidence.md). The
[operator guide](motor_smc100.md) covers running the app and the lab check.

The latest available report, from November 29, 2026, failed in all three
query sequences. The status-only phase had 138 valid replies before corruption.
The first bad status appeared at different command and status indexes across
phases. A leading `TP` could affect risk, but corruption occurs without it.
The paired mode is ready for authorized lab use. The paired report was
unavailable at this checkpoint.

## Copy-paste prompt for a fresh agent swarm

```text
Continue the Newport LTA-HS/SMC100 COM21 corruption investigation in LabSoftware.
Work from the current tip of codex/smc100-motor-control or its successor. Check
the branch, HEAD and working tree, and preserve existing user edits. Read
AGENTS.md and the motor operator guide, serial evidence and development handoff
under src/hhg_control/tc_motor/docs/.

The November 29 physical report failed in all three query sequences. Its
status-only phase had 138 valid replies before corruption. The fault has also
reproduced over Direct serial and native VISA. The root cause remains open.
Mode 4 is already implemented for COM21, axis 1. It changes only the first
query of paired exclusive sessions and alternates which arm runs first.

Act as the coordinator and delegate the handoff's four workstreams in parallel.
Give each worker the same committed baseline and a distinct scope. Have evidence
and host-path workers start read-only. Use mocks and fake serial peers to audit
fault containment and the launcher. Coordinate any edits before integrating them.

Look for TC_motor_visa_paired_*.json among the supplied files and in the motor
reports folder. If available, analyze it per the handoff. Include first-query
failures, both arms' eligible counts, discordant pairs and incomplete sessions.
If unavailable, ask the lab operator for the mode 4 report and the checkout SHA,
then continue the offline work while waiting. Keep physical access and pushes
subject to explicit authorization. Keep motion locked during the investigation.

Implement and test any reproducible in-scope software fix. Preserve raw replies,
strict parsing, exclusive port ownership, bounded deadlines and STOP/close
behavior. If the cause remains open, deliver one discriminating next experiment
with its changed variable, expected outcomes, report format and abort condition.
Hand back the evidence, exact commits, remaining questions and validation results.
Report offline tests, GitHub Actions and physical observations separately.
```

## Parallel workstreams

A coordinating agent should assign the following workstreams to subagents.
Use the same committed baseline, leave each agent's scope clear, and isolate
implementation work from the user's existing edits. The coordinator owns the
merged diff, validation record and final handoff.

| Priority and owner | Scope | Deliverable and acceptance |
| --- | --- | --- |
| **P0 · Evidence and analysis** | Read the existing reports and prepare the paired analysis. Start offline while the lab result is pending. | Reproduce the evidence table and analyze the complete or partial paired report using the rules below. Preserve session denominators and raw fault signatures. |
| **P0 · Protocol and host path** | Read [native VISA](../check_ni_max_comparison.ps1), [Python checker](../check_serial_link.py), [LabVIEW reference transport](../drivers/labview_reference.py), and [Direct serial](../drivers/direct_serial.py). Compare the original trace if available. | A call-path comparison for open/lock, settings, I/O and received bytes. Finish with one discriminating follow-up, the predicted result under each hypothesis, a primary endpoint and an abort condition. Keep the first pass read-only. |
| **P1 · Fault containment** | Audit [framing](../drivers/serial_framing.py), [SMC100 driver](../drivers/smc100.py), [sequencer](../sequencer.py), and [GUI worker](../gui/workers.py) with fake peers and Mock. Own any production safety fixes. | For each confirmed defect, reproduce it offline, add a focused regression, and preserve strict frame rejection, bounds, STOP, and close behavior. An unchanged audit is valid if evidence shows the existing guards hold. |
| **P1 · Runnable lab handoff and CI** | Audit the [launchers](../run_TC_motor.bat), report output, and exact-commit validation. Own launcher and diagnostic-test changes after coordination. | An operator can select mode 4 and locate the correct report. Fake peers exercise routing, query order and cleanup. Report the exact commit and each available validation result. |

Open the raw downloads by filename when available. If the handoff is used on
another computer, request the specific missing source from the lab operator.
Start the offline review and analysis preparation while waiting. Keep raw
captures in the lab's report exchange. The GitHub evidence record holds
selected protocol bytes and derived counts.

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

## Decide the next experiment

Use the paired result and host-path comparison to select one variable. If
corruption remains reproducible across arms with no clear first-query effect,
prioritize observing the receive path independently or an authorized one-variable
change on the existing path. Examples include a passive electrical capture or
a known-good serial adapter with the same workload and other setup held fixed.
Record exposure, the exact changed component, firmware, host driver, pacing, raw
replies and cleanup. If the paired report is incomplete because of setup or
cleanup failure, diagnose that stage before drawing conclusions about the query
workload. Keep the decision and predictions in the handoff before requesting
another lab run.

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
  single bounded LabVIEW inspection recovery.
- Preserve one worker's ownership of I/O, pre-dispatch cancel/deadline checks,
  no automatic `PA` retry, latching on uncertainty, existing servo holding,
  and explicit release when verified STOP is unavailable. Keep native units
  labelled as such until calibration is verified.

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
