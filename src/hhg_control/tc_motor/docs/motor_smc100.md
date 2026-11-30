# TC motor operator guide

The independent **TC motor** window controls a Newport LTA-HS actuator through
an SMC100-family controller. Use the [development handoff](motor_development_handoff.md)
for the current investigation and the [serial evidence](motor_serial_evidence.md)
for measured results and earlier comparisons.

## Start in Mock mode

Double-click [run_TC_motor.vbs](../run_TC_motor.vbs) to open the GUI without a
console. [run_TC_motor.bat](../run_TC_motor.bat) shows console output. From the
repository root, the equivalent source launch is:

```powershell
$env:PYTHONPATH = (Resolve-Path .\src).Path
.\.venv\Scripts\python.exe -m hhg_control.tc_motor.gui
```

The window starts disconnected in **Mock**. Click **Connect**, enter an absolute
position or relative step in mm, and click the corresponding move button. Editing
a number sends no command. The project mock uses a synthetic 0–10 mm interval,
1 mm/s velocity, 2 mm/s² acceleration and a 2 mm maximum move. Use those values
only with the mock.

## Check the serial link on the lab PC

Run physical checks with lab authorization. Close LabVIEW, NI MAX, TC motor and
other applications using COM21. Keep the controller powered and the stage
stationary. [setup_physical_mode.vbs](../setup_physical_mode.vbs) installs PyVISA
and pySerial into the checkout's `.venv` and checks the existing native VISA
runtime without opening ports. Use the existing setup if it already works.
The setup does not install NI-VISA. Direct serial needs only pySerial, while the
native comparisons need the system VISA runtime and Windows PowerShell.

Double-click [check_serial_link.vbs](../check_serial_link.vbs), enter **21**,
and choose a mode. The launcher uses axis **1**.

| Mode | Workload | Report in the motor folder's `reports/` |
| --- | --- | --- |
| **1** | VISA versus Direct serial, up to 30 seconds each | `TC_motor_serial_check_*.json` |
| **2** | LabVIEW-style VISA query bursts, up to two minutes | `TC_motor_serial_check_*.json` |
| **3** | Three native VISA query sequences, up to about 10 minutes | `TC_motor_visa_sequence_*.json` |
| **4** | Paired TP-first versus TS-first native VISA sessions, up to about seven minutes | `TC_motor_visa_paired_*.json` |
| **5** | Native VISA readback after reopening on corruption, up to about four minutes | `TC_motor_visa_reopen_*.json` |

Mode 4 compares first-query effects. Both arms use the same
commands after the first exchange, with a fresh exclusive session per arm and
alternating arm order. Include the checkout commit and any lab setup change
when handing off a report. The console prints its path.

The checkers send queries only. Modes 3–5 send only `1TS` and `1TP`.
`TS` reads and clears the controller's error buffer. The workload preserves
controller settings and the coordinate reference. A clean report establishes
readback under that workload. Port release and successful readback each leave
physical standstill, calibration and motion acceptance to separate checks.

[Historical comparisons and command-line entry points](motor_serial_evidence.md#diagnostic-reference)
remain available for targeted follow-up.

### Check readback after reopening

Choose **5** to check a possible software recovery. It runs up to 20 sessions of
`TP + 8×TS + TP` with synchronous LF reads and a one-second send gap. At the
first malformed reply ending in LF, it records the raw bytes and closes the
session. After successful closure, it tries one fresh exclusive session with the
same settings and pacing. It checks for unexpected bytes before sending and
after each reply. It sends the other query type first, so a late reply from the
failed query cannot pass the first check. Then it checks the original query type.
Setup, cleanup, timeout, and incomplete-reply failures end the test.

Send the JSON even when the console reports a fault. `recovery_outcome` records
`recovered` when both new replies validate, `failed` when the probe fails,
`no_fault` when the workload ran clean, or `not_attempted` when the test stops
before the probe. A successful probe establishes fresh readback for that event.
The original corruption remains in the report and makes the overall run fail.

## Connect for physical inspection

1. Select **Physical**, enter the COM number **21** and axis **1**, and leave
   the safety profile blank. The default VISA path requires an exclusive VISA
   lock. **Direct serial (pySerial)** uses an exclusive Windows COM handle and
   bypasses VISA. The selected transport is used explicitly.
2. Connect only when authorized. The app reads the controller version, stage
   reference, position, status, encoder increment, speed, acceleration, limits
   and compensation. Position is shown in controller units with mm unverified.
   Motion stays locked with a blank profile.
3. Use **Save setup report…** while connected. It saves the latest cached
   settings (`SU`, `VA`, `AC`, `SL`,
   `SR`, `BA`, `BH`). Record the instrument label and calibration/control
   report separately. The export cannot overwrite the active safety profile,
   and it identifies whether the source is Mock or Physical.
   **VISA (TC motor test mode)** with a blank profile exports the last completed snapshot without
   additional serial queries, even after polling pauses. When communication
   is uncertain, current status is blank and the last successful status is
   separate. Other modes take fresh readback while idle.

With a blank profile, **VISA (TC motor test mode)** is inspection only. It reads in
short exclusive windows using LabVIEW-style timing. Each poll sends one
status query. After READY it reports
position only when two of up to three new readings agree in controller units.
If all three differ, the display shows that position is unconfirmed and polling
continues. Each poll can retry one eligible corrupt reply after a 300 ms quiet
period, reopening the port exclusively, verifying identity and taking fresh
readings. The retry also covers an identity query whose reply is corrupt.
A valid reply that identifies a different controller or stage ends polling.
The activity log records each successful recovery and the setup
report includes their count and the latest corrupt exchange. A failed retry,
timeout, setting drift, identity change or failed cleanup pauses polling.
This mode never commands
motion and disconnects without sending STOP.

## Run the TC motor acceptance tests

Select **Physical → VISA (TC motor test mode)**. Pick a workload in
**TC motor acceptance tests** and click **Run selected test…**. Each run saves a
timestamped JSON report in the motor folder's `reports/` directory and logs
the path. The report preserves verified steps and faults even when a test aborts.

1. **Read-only link endurance** keeps the current exclusive VISA session open
   and sends `TS` and `TP` at the selected minimum interval. Use the
   reviewed-profile connection to test the same VISA path used for motion.
   A blank profile instead uses the LabVIEW-style readback path. Select a
   duration at least as long as the planned scan.
2. **Offline fault containment** uses a separate mock motor. It checks that a
   lost reply before dispatch, after dispatch, while moving, or at arrival
   blocks the next step and measurement, and that a failed STOP verification
   remains visible.
3. **Supervised short moves** requires the reviewed profile and explicit
   confirmation. It tests a 0.01 mm move on each side of the current position,
   returning to the starting position between directions with a 1 s extra dwell.
   Measure the displacement and stopping behavior independently.
4. **Scan pace and step-size matrix** tests 0.001, 0.005 and 0.01 mm against
   an extra dwell of 1.0, 0.5, 0.1 and 0 s. Each reciprocal cycle returns to
   the starting position after each direction. Zero extra dwell advances after
   verified arrival plus the configured settling time. The existing controller
   velocity and acceleration are used.

Motion targets and their encoder rounding must fit the intersection of the
requested 0–100 test interval, controller limits and reviewed safety profile.
The controller must already be READY at a position with reviewed clearance in
both directions. The test ends after the first communication fault, unverified
arrival or STOP request. It keeps verified results and issues no automatic
return move after a fault. In profiled test mode, **STOP ALL** cancels pending
or active tests and requests the controller's controlled stop, including
during the endurance benchmark. With a blank profile, **Cancel test** cancels
the read-only workload. The button returns to its regular label afterward.
Rearming still requires **Resume after STOP**. Keep the independent physical
stop available throughout supervised testing.

## STOP, serial faults and window close

**STOP** latches cancellation, including during move preflight. The worker
sends the addressed `ST` controlled-stop command and checks for standstill.
`ST` decelerates using the existing acceleration setting. The driver leaves
the servo holding state as it was. Click **Resume after STOP** only after
checking the apparatus, then request a new move. Use the lab's independent
stop procedure if communication is lost or standstill is uncertain.

A malformed reply latches communication uncertainty. Polling pauses and the GUI
clears the stale position. A faulted inspection-only session that never
commanded motion can release its handle on disconnect or close without
sending STOP. The GUI reports that standstill could not be reconfirmed.

With a motion-capable profile, close waits for the worker to stop, verify
standstill and disconnect. A failed check leaves the window open. After a
communication failure and failed disconnect attempt, the GUI offers
**Release COM port after physical standstill check…**. First physically verify
the stage is stationary and holding, then type `STATIONARY`. This closes the
handle without further commands and preserves the failed STOP verification.

## Physical calibration and acceptance

The COM21 fault is still open. Keep motion disabled until the link has been
investigated and the lab has reviewed the evidence. The
[profile template](motor_safety_profile.template.json) deliberately leaves the
physical values unapproved.

1. Confirm the controller label, axis and installed LTA-HS serial. The lab
   readback reports `SMC_CC` firmware 3.1.2 and stage reference `LTA-HS`.
   The photographed actuator serial is B15 2823. Verify the installed pairing.
2. Obtain the actuator-specific calibration/control report and compare the
   encoder increment with `SU?` in mm per count. Physically verify displacement,
   direction and the existing reference. The controller must already report
   referenced and READY. Homing moves the stage and needs its own reviewed
   procedure. The GUI has no home or zero controls.
3. Review the mounted travel interval, cable clearance, speed, acceleration,
   per-move limit and stopping clearance. The nominal 50 mm stroke is a
   product specification. The installed apparatus determines its safe interval.
   The project caps profile values at 5 mm/s and 20 mm/s². Review actual limits
   and allow for encoder rounding and stopping clearance.
4. Review backlash and hysteresis. The driver refuses motion with nonzero
   `BA?` or `BH?` pending a separate review of compensation excursions.
   It preserves existing controller settings.
5. Fill a separate profile with verified values, including the exact version
   payload and stage reference. Under supervised authorization, record small
   moves in both directions, STOP distance and holding, limits, disconnect,
   and communication-loss behavior before measurement use.

The driver checks identity, readiness, limits and calibration before movement.
A fault or malformed response latches movement off. A failed `PA` is never
retried automatically.

## Reuse in measurement loops

The independent driver and sequencer use the same contract in Mock and Physical
modes. This example uses a synthetic stage:

```python
from hhg_control.tc_motor.drivers.base import MotorLimits
from hhg_control.tc_motor.drivers.mock import MockMotor
from hhg_control.tc_motor.sequencer import MotorSequencer

sequence = MotorSequencer(MockMotor(MotorLimits(0, 10, 1, 2, 2)))
try:
    sequence.connect()
    for target_mm in [0.2, 0.4, 0.6]:
        status = sequence.move_to(target_mm, timeout_s=10, settle_s=0.1)
        # Call your detector here. status.position_mm is the arrival readback.
finally:
    sequence.disconnect()
```

For a reviewed physical setup, the equivalent driver is
`SMC100Motor(resource, axis=1, profile=SafetyProfile.from_json(path))`.
`MotorSequencer.scan(positions_mm, measure_callback, ...)` prevalidates the
path and calls the detector after verified arrival and settling. Moves require
two of up to three READY positions to agree within the configured arrival
tolerance and both to be within that tolerance of the target. Settling starts
once arrival is confirmed. A communication or controller fault still goes
through STOP and verification. The sequencer keeps
callback results unmodified and retains completed results on failure. Detector
callbacks need their own bounded waits and cancellation. `request_stop()`
latches cancellation from another thread without performing I/O, and an external
`cancel_event` is checked during preflight. The movement deadline includes
preflight. The default 0.001 mm arrival tolerance and 0 s settling time are
software defaults.

- [Newport SMC100 manual](https://www.newport.com/medias/sys_master/resources/h6d/h75/9954230960158/SMC100CC%20and%20SMC100PP%20-%20User%20Manual/SMC100CC-and-SMC100PP-User-Manual.pdf)
- [Newport encoder calibration note](https://www.newport.com/medias/sys_master/npresources/hbe/hb1/10079772672030/DS-122502%20Encoder%20Res%20Calib%20Tech%20Note/DS-122502-Encoder-Res-Calib-Tech-Note.pdf)
- [Newport LTA specifications](https://www.newport.com/f/precision-motorized-actuators-lta-series)
