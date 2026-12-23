# TC motor serial diagnostics and evidence

Updated November 30, 2026. Start with the
[development handoff](motor_development_handoff.md) for current work.

## December 1 · Step overhead profile and optimization

With flow control off, the 600-step fine scan (13.1 min, median 1.30 s/step) and
the four-sweep experiment run (1,200 moves, 28.9 min, 1.42 s/point with 0.1 s
dwell) passed with a worst arrival error of 40 nm. Rejected `SR?` replies in
both runs now show the 0x13 byte (for example `91 2A AA 13 6A 0A`), confirming
the phantom-XOFF mechanism. Arrival errors vary from −40 to 0 nm per point and
repeat exactly across sweeps (each target lands on the same encoder count),
so readbacks are live.

Each step used 19 serial queries: sequencer pre-move TS/TP (2), identity
ZX?/VE (2), seven settings plus TE (8), driver TS/TP (2), TE after PA (1), and
two agreeing TS/TP arrival readings (4). Changes:

- Identity and settings are verified at connect and then re-verified before a
  move every 100 moves or 120 s, and always after a fault, STOP or VA change.
  The exclusive port prevents other programs from changing them in between.
- The sequencer no longer repeats a pre-move TS/TP; the driver still reads a
  fresh TS/TP immediately before every PA.
- After a query whose reply has fully arrived, the next query waits 20 ms
  (was 60 ms); 60 ms still follows PA, ST and VA.

A steady-state step is now 7 queries plus PA. Reports record telemetry:
total queries and time, rejected replies, re-ask attempts, unrecovered queries,
per-command counts, writes, settings checks and per-move averages.

## December 1 · Phantom XOFF from a slipped `SR?` reply; host flow control off

The fine-scan timing test stopped after 248 of 600 steps: a corrupt `1SR?`
reply (`99 2A AA 6A 0A`) was followed by three timeouts, the same pattern that
ended the November 30 large-step run at 18 mm (`4C 2A AA 6A 0A`). The UART
simulation shows that a slipped `1SR50` reply is `4C 2A AA 13 6A 0A`: the
fourth byte is 0x13 (XOFF). With host XON/XOFF enabled, Windows consumed it as
flow control and held every later write, including STOP, until an XON that
never arrived. `TS`/`TP` slips never produce 0x13, which is why the read-only
runs and LabVIEW (status and position only during motion) never hung.

All transports (VISA, LabVIEW-reference/inspection, Direct serial) now open
57600 8N1 without flow control. Commands are short and sent one at a time, so
flow control had no function. The PowerShell diagnostics still use XON/XOFF.

## November 30 · Stage-end jam and the 0–40 mm hard limit

A free-run test with a near-full-stroke profile (0.5–49.5 mm) drove the LTA-HS
into the driven stage's end of range. From the log timing (long move started
about 16:29:45 from 10 mm at 5 mm/s; fault logged 16:29:51) the RMS current
limit (0x0008, state 0D) tripped at roughly 37–44 mm, after the actuator had
stalled against the stage. Homing (HT4, toward 0 mm) then failed with the peak
current limit (0x0004) until the actuator was backed off with its own manual
knob and re-homed. Homing restores the actuator's scale from its home switch,
so positions and the stage contact point are unchanged. Powering the
controller before connecting the actuator cable gives state 10 (ESP stage
error); connect the cable first. After recovery, moves 1–20 mm were READY
within 0.03 µm.

The lab confirmed 40 mm as safe. `HARD_TRAVEL_MM = (0, 40)` in
`drivers/smc100.py` is a hard limit: every reviewed profile must lie inside it
and every `PA` target (including encoder rounding) is checked against it, so
GUI moves, scans, tests and Python scripts cannot exceed it. Commands sent
directly to the controller (LabVIEW, terminal) bypass this software limit.
`profiles/TC_motor_LTA-HS_COM21_profile.json` allowed 0.1–40 mm (0.1 mm stop
clearance above the controller's SL = 0). On December 23 the lab opened it to
everything between 0 and 40 mm (minimum and stop clearance 0.00005 mm).

## November 30 · Corruption is a reply-start framing slip; in-session re-ask

An offline 8N1 receiver simulation reproduces every byte after the first of
the captured corrupt `TS` and `TP` replies exactly, if the host UART misses the
start bit of the first reply character and frames 1–4 bit-times late. Digits
keep the false frame locked; the CR (bit 5 = 0) causes a framing error and the
receiver re-locks on the LF, so the final `0A` is always correct and the reply
is one byte short. The fault is therefore tied to the start of each reply,
not to random noise or Python decoding.

The legacy LabVIEW VI tolerated occasional bad reads. The driver now does the
same safely: every read query (`TS`, `TP`, `TE`, `VE`, `ZX?`, settings) that
returns a malformed reply waits for 50 ms of line silence (bounded at 1 s),
then asks again, up to `QUERY_ATTEMPTS = 4` tries. `PA` and `ST` are never
re-sent. Four bad replies in a row, or a line that does not go quiet, latch
the session as uncertain as before. Every rejected reply is kept verbatim in
`transport_details["reply_recoveries"]` and in the GUI activity log. A re-asked
`TS` or `TE` may have cleared an error register; arrival still needs READY and
two agreeing positions, so a silently rejected `PA` fails the move.

## November 30 · Inspection and persistent endurance

Stationary GUI inspection recovered repeatedly on fresh sessions, including
corrupt `TP`, `TS` and `ZX?` replies. The saved
`TC_motor_setup_report (1).json` recorded READY, position `19.99997` in
controller units and two successful recoveries at export time. A subsequent
activity-log excerpt showed 14 recoveries in about four minutes, including
four on the stage identity query. Inspection recovery leaves the link
fault unresolved.

| Read-only endurance report | Minimum pair interval | Valid pairs | Elapsed | First fault |
| --- | ---: | ---: | ---: | --- |
| `TC_motor_test_20261130_113237.json` | 0.05 s | 20 | 5.49 s | `TP`, `91 15 15 CA 72 CA CA CA CA BA 6A 0A` |
| `TC_motor_test_20261130_113814.json` | 0.50 s | 37 | 18.64 s | `TS`, `B1 D5 05 82 82 82 9A 9A 6A 0A` |

Both runs targeted 300 seconds, used LabVIEW-reference counted CR/LF readback
with a nominal 130 ms command gap, and ended on the first corrupt reply.
Both last confirmed snapshots showed READY at `19.99997`. The first run had
a worst query-pair time of 0.282 s, so 0.05 s was a minimum setting. The
second run also failed. One run per cadence cannot establish an effect on the
fault rate.

The lab operator confirmed using the intended test mode for the second run.
The report recorded `units_verified: false` and LabVIEW-reference readback.
It did not record profile selection. Verify the exact lab checkout and
connection configuration before treating this as qualification of the
profiled motion link.

## November 29 · Paired and reopen diagnostics

In `TC_motor_visa_paired_20261129T1147121046668Z (1).json`, 3 of 20
TP-first sessions and 4 of 20 TS-first sessions failed. All first queries
were valid. Of the 20 pairs, 14 passed both arms, one failed both, two failed
only TP-first, and three failed only TS-first. All failed replies were TS;
the port was released. This run gave no evidence of excess failure from a
leading TP.

In `TC_motor_visa_reopen_20261129T1223378398355Z.json`, the baseline gave
78 valid replies before a corrupt TS. A fresh exclusive session returned
valid TP and TS, including READY and the same `19.99997` position observed
before the fault. The port was released. This established one successful
readback recovery.

## November 29 · Query-order comparison

Source `TC_motor_visa_sequence_20261129T0818544235006Z.json`.
`ASRL21::INSTR`, axis 1, 64-bit PowerShell, VISA Shared Components DLL
`7.2.7619.0`. The three phases used fresh exclusive sessions, lock-after-open,
synchronous LF reads, and one second between sends. Host configuration was
57600 baud, 8N1, XON/XOFF and a 300 ms timeout. Each phase planned 20 sessions
of ten queries. A failed query ended the phase. All three phases ran and the
report recorded successful port release.

| Phase | Valid replies before fault | Failed session | Query index | TS index | Raw failed `1TS` reply |
| --- | ---: | ---: | ---: | ---: | --- |
| `position_first` | 5 | 1 | 6 | 5 | `B1 D5 05 82 82 82 9A 9A 6A 0A` |
| `status_only` | 138 | 14 | 9 | 9 | `99 D5 05 82 82 82 9A 9A 6A 0A` |
| `position_late` | 18 | 2 | 9 | 8 | `4C D5 05 82 82 82 9A 9A 6A 0A` |

All three failed exchanges report write and read status `0x00000000`, five
bytes written and ten received. A clean status reply was
`31 54 53 30 30 30 30 33 33 0D 0A` (`1TS000033` plus CRLF). The status-only
failure shows `TP` is unnecessary. The differing indexes disprove a fixed
sixth-status or seventh-command trigger for these observations. Mode 3
runs phases in a fixed order and stops them at the first fault, so the counts
cannot estimate the comparative effect of the first command. Mode 4 alternates
the arms and repeats each condition.

## November 26 · Software-path comparisons

| Report and path | Observation |
| --- | --- |
| `TC_motor_comprehensive_20261126T130728790011Z.json`, standard Python VISA and Direct serial | Corrupt `1TP` after 30 and 134 valid replies respectively. |
| Same report, counted LabVIEW-reference VISA at 130 ms and 1 s pacing | Corrupt `1TS` after 101 and 5 valid replies respectively. |
| `TC_motor_native_visa_20261126T1328517291186Z.json`, synchronous native LF | Status-only passed 20 queries. Mixed traffic failed after 128 valid replies with `99 D5 05 82 82 82 9A 9A 6A 0A`. |
| `TC_motor_visa_software_20261126T1411346476088Z.json`, full native comparison | Status-only passed 20 queries. Mixed phases failed after 128 (LF lock-at-open), 146 (LF lock-after-open), 116 (counted CR/LF sync), and 46 (counted CR/LF async) valid replies. Port release succeeded. |

All three lock-after-open phases in the full comparison failed at session
command 7, the sixth `TS`. The November 29 report expands that observation
with counterexamples. In native VISA, `0x3FFF009B` (`VI_SUCCESS_SYNC`)
identifies an async API submission that completed synchronously. Use both
submission and completion codes when interpreting scheduling.
[NI viReadAsync reference](https://www.ni.com/docs/en-US/bundle/ni-visa-api-ref/page/ni-visa-api-ref/vireadasync.html)

The malformed pattern appears in both native VISA and Windows Direct serial.
This places the corruption upstream of Python text decoding in these
observations. Some bytes match a shifted form of the expected frame, which is
consistent with serial character-boundary problems. Location remains open
across the shared Windows serial stack, adapter, cable/electrical path and
controller transmit path. Keep the captured bytes verbatim.

## Legacy LabVIEW and October evidence

- The lab operator reported that the existing LabVIEW program worked. The two
  COM21 sessions in `Capture.nitrace` contained 20 query replies in total.
  Each session started with motion, and its 16 status replies reported
  `000028` (MOVING). Valid stationary diagnostics reported `000033`
  (READY from MOVING). Compare the traffic and controller states separately.
- The trace showed matching `1TS\r\n` and `1TP\r\n` writes, 57600/8N1/XON/XOFF,
  timeout 300 ms, and CR termination. LabVIEW checked bytes available about
  99–103 ms after sending and read through CR, then read LF about 7–12 ms
  later. Status sends were about 130 ms apart. No COM21 buffer resize or
  flush was captured. The sessions opened with access mode 0 and timeout 0.
  The diagnostic retains an exclusive lock during configuration and I/O.
  The trace labels VISA reads and writes without identifying native sync
  or async calls. [Historical call-by-call notes](https://github.com/OmerPasternak/LabSoftware/blob/424b1c8f588e0b922ccd1b9ff0234e7ae02ed815/src/hhg_control/tc_motor/docs/motor_smc100.md#what-the-labview-trace-showed)
- `TC_motor_serial_check_20261026T140749759187Z.json` received two plausible
  positions before a malformed third `TP` reply
  (`4C 15 25 CA 72 CA CA CA CA CA 6A 0A`). It released the port. Related
  physical log notes report `SMC_CC` firmware 3.1.2, `LTA-HS` and native
  settings `SU=3.53932e-05`, `VA=5`, `AC=20`, `SL=0`, `SR=50`, `BA=0`,
  `BH=0`. These are readbacks. Verify units, the installed pairing and
  mounted limits separately.
- The COM21 device was reported as ATEN USB to Serial Bridge,
  `USB\VID_0557&PID_2008&REV_0300`, driver `3.8.15.5`. Record actual
  adapter and driver details if a cross-check changes this setup.
- The October `TC_motor_setup_report.json` was a Mock export with
  `simulation: true`. Its COM and axis fields were GUI inputs. Its READY
  status, movement permission and limits describe the emulator.

The raw reports and trace were available as lab downloads and are outside Git.
When exchanging copies, keep the original filename and identify the source
commit when known. SHA-256 fingerprints for the two comparison reports
reviewed here:

| Report | SHA-256 |
| --- | --- |
| November 29 query order | `3C616A8886B6658E914FC34F4BA4AC83DC803B7F5FF17C9460410A7567E2624A` |
| November 26 full native | `E2A94E68DE6D45AFE84ED737104FE58129C322817241AADC1C076864D19DC5B1` |

## Diagnostic reference

Run only with lab authorization, the stage stationary and other applications
off the port. Use the [operator procedure](motor_smc100.md#check-the-serial-link-on-the-lab-pc)
for mode selection. Native modes send only `1TS` and `1TP`. Reading `TS`
clears the controller error buffer.

| Entry point | Purpose |
| --- | --- |
| **Mode 3** or `wscript.exe .\check_serial_link.vbs 21 sequence` | Three phases of up to 20 sessions each. Sequences are `TP + 8×TS + TP`, `10×TS`, and `7×TS + TP + TS + TP`. |
| **Mode 4** or `wscript.exe .\check_serial_link.vbs 21 paired` | Paired test that changes the first exchange only. See the [analysis procedure](motor_development_handoff.md#p0--analyze-the-paired-report). |
| `wscript.exe .\check_serial_link.vbs 21 full` | Full native comparison across lock timing, LF versus counted CR/LF, and sync versus async APIs. Saves `TC_motor_visa_software_*.json`. |
| [check_ni_max_comparison.vbs](../check_ni_max_comparison.vbs) | First runs 20 LF status queries, then mixed LF and counted CR/LF phases while the preceding phase passes. Saves `TC_motor_native_visa_*.json`. |

Run the VBS commands from the motor folder. For the Python comprehensive probe
from the repository root:

```powershell
$env:PYTHONPATH = (Resolve-Path .\src).Path
.\.venv\Scripts\python.exe -m hhg_control.tc_motor.check_serial_link --physical --port 21 --transport comprehensive
```

The report prefix is `TC_motor_comprehensive_`. The same module supports
`visa`, `serial`, `compare` and `labview-reference`. Python's reference
path waits 100 ms before its first read, uses a 130 ms default send gap,
and validates the assembled CRLF frame. The production VISA and Direct serial
paths use a 60 ms minimum query gap, shared strict framing, and a separate
bounded receive budget. STOP writes bypass query pacing. A VISA attribute
readback and pySerial's configured attributes describe the host settings;
an electrical capture would provide independent on-wire evidence.

## Implementation and validation history

- [Driver survey](https://github.com/OmerPasternak/LabSoftware/blob/424b1c8f588e0b922ccd1b9ff0234e7ae02ed815/src/hhg_control/tc_motor/docs/motor_smc100.md#driver-survey-and-protocol-references)
  records why the project kept an independent guarded driver and mock.
- The Qt close regression in `3c6fde0` waits for the window to finish closing
  after the worker exits. See the [historical Actions run](https://github.com/OmerPasternak/LabSoftware/actions/runs/45839217095).
- [Original development handoff](https://github.com/OmerPasternak/LabSoftware/blob/424b1c8f588e0b922ccd1b9ff0234e7ae02ed815/src/hhg_control/tc_motor/docs/motor_development_handoff.md)
  preserves dated validation counts and the earlier checkpoints. Check CI
  afresh for the exact commit under review.
