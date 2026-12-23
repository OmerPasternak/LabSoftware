# Agent prompt: LabSoftware reliability and accuracy hardening

> Task prompt written 2026-11-30, moved into the repo on 2026-12-06. Load it
> only when the student names it. Phases already done should be marked here as
> they are completed, with the commit.

You are working in the `LabSoftware` repository (Python 3.10–3.12, PyQt6, h5py, optional `pco==2.2.1` SDK, optional pyvisa for a Newport SMC100 controller). It controls a pco.edge 5.5 sCMOS camera and a Newport LTA-HS actuator for an attosecond high-harmonic-generation (HHG) experiment. The actuator slides CaF2 wedges sideways to set an optical delay. The repo also has Python and MATLAB analysis of the saved HDF5 scans.

Another AI agent (Codex) wrote the code. It runs, and its offline test suite passed (555 tests) at the time of review. A review found the problems listed below. Your job is to fix them **in priority order: reliability and raw-data integrity first, then experimental accuracy, then efficiency.**

## Before you start

- **Confirm with the user that Codex's in-progress work has been merged.** The review was done on the code as of 2026-11-30, before that merge.
- **File and line references are from the review, so expect them to be stale.** Locate code by function and class name.
- If an item has already been fixed by the merged work, don't redo it. Mark it "already fixed" in your final report, with the commit.

## Ground rules (non-negotiable)

1. Read `AGENTS.md`, `docs/raw_data_integrity_policy.md`, `docs/project_layout.md` and `docs/hdf5_camera_schema.md` before you change anything, and follow them. Acquired pixels must never be modified, dropped, reordered or "repaired". Analysis works on separate copies.
2. **Never send commands to real hardware.** Everything you build must be testable offline with mocks and fakes. Hardware validation happens later, by the student, from a written checklist that you produce.
3. Edit the canonical modules (`src/hhg_control/camera/...`, `src/hhg_control/gui/...`, `src/hhg_control/tc_motor/...`). The legacy `drivers/`, `sequencer/`, `analysis/` and `ui/` packages are one-line `sys.modules` aliases. Keep them working.
4. Work on a new git branch. Make small, logical commits with clear messages. **Do not push** unless the user explicitly asks.
5. **Testing:**
   - Use the existing `LabSoftware\.venv` (Python 3.12, all dependencies including `pco` and pyvisa) for development.
   - Run the relevant tests after each change, and the full suite (`.\.venv\Scripts\python.exe -m pytest -q`) before you finish each phase.
   - CI runs on Windows with Python 3.10, 3.11 and 3.12, and installs only `.[test]` (no `pco`, no pyvisa). Tests must also pass in a clean venv with only `.[test]`.
   - Follow the CI lessons in `AGENTS.md`: no strict sleep-duration asserts, no assumption that the drive is C:, explicit events in concurrency tests.
6. Items marked **VERIFY** rest on vendor or controller behaviour the review could not confirm offline.
   - Find evidence first: the installed `pco` package source (`.venv\Lib\site-packages\pco\`), the Newport SMC100 command manual, or vendor docs.
   - Record what you found, with a citation, in `docs/sdk_behaviour_verification.md` before you change behaviour.
   - If you cannot find evidence, don't guess. Implement the safe, explicit option described in the item, and add the question to the hardware checklist.
7. **Every scientific and numeric choice has been made by the user. Use these values:**

   | Topic | Decision |
   | --- | --- |
   | In-image timestamp | **Wanted.** Binary timestamp mode (BCD in the first 14 pixels of row 0). Keep it, record it, and make analysis exclude those pixels (C1). |
   | Noise filter / hot-pixel correction | Off, if the camera has it (C1). |
   | Disconnect state | **100 ms** exposure (`DISCONNECT_EXPOSURE_S = 0.1`), shutter mode left as set. The user removed the forced Rolling Shutter on 2026-12-22; never add it back (C4). |
   | Reconnect after reboot | Waits of 3 s, 5 s and 8 s before attempts 1, 2 and 3 (C4). |
   | Frame timeouts | First frame of a recording: 30 s. Between frames: `max(1.0 s, exposure + 1.0 s)` (C3). |
   | Exposure readback window | `max(2 µs, 1e-4 × request)` (C5). |
   | SDK FIFO size | 256 MiB default. 1 GiB becomes the default only after the lab stress test passes (C11). |
   | Continuous recording mode | A preliminary, metadata-only mode. Keep it, but guard it (C7). |
   | Partial files | Should be "somewhat usable"; low priority (C8). |
   | Checksums and re-reads | Keep them unless they measurably lower FPS (Phase 5). |
   | Motor tolerance | ±0.1 µm, never tighter than 2 encoder counts (M4). |
   | Motor settle | 5 consecutive `TP` samples, 20 ms apart, in tolerance (about 0.1 s); 1 s give-up timeout (M4). |
   | Backlash | Every move finishes travelling in +mm, with a 20 µm overshoot (M4). |
   | Stage identity | Query both `ID?` and `ZX?`; accept if either contains `LTA-HS` (M5). |
   | Motor queries per move | Only `TS`, `TE` and `TP`. Identity and settings reads only where M6 says (M6). |
   | Position → delay | The stage moves CaF2 wedges, so stage µm is **not** delay. Port the lab's existing LabVIEW conversion faithfully; don't invent one (Phase 4). |
   | Background scale | Keep 0.95 (A3). |
   | Harmonic order spacing | Keep as implemented (A7). |
   | Analysis code | Raw and will be reworked. Only A4 and A5 now; the rest is a findings list (Phase 3). |

   Nothing numeric is left open. If an implementation detail forces a new value, choose a conservative one, record it in the file attributes, and list it in the final report.
8. Every new behaviour needs a test that would have failed before the fix. Prefer independent known answers (an analytic g2, synthetic data with a known offset) over re-deriving the same formula inside the test.

## Phase 0: Baseline (no behaviour changes)

- Run the full suite in the existing `.venv`, and in a clean `.[test]`-only venv. Record the pass, fail and skip counts. The review baseline was 555 passed, before the Codex merge.
- Write `docs/sdk_behaviour_verification.md`. Start it with what the review already established from the `pco` 2.2.1 source:
  - **C2:** in FIFO mode, `wait_for_new_image` returns as soon as any frame is unread (`dwProcImgCount > 0`).
  - **C1:** `default_configuration()` calls `PCO_ResetSettingsToDefault`, whose defaults "are slightly different for all cameras", so they can only be read on the real camera.
  - **C1:** `Camera.image()` puts a decoded `timestamp` into the metadata only when binary timestamp mode is active.
  - **C1:** `Camera.configuration` lists `noise filter` only when the camera reports `GENERALCAPS1_NOISE_FILTER`.
- Then add whatever you can find on M5 from the SMC100 manual.

## Phase 1: Camera acquisition reliability and raw-data integrity

**C1. Timestamp and noise-filter settings are left at the vendor reset and are not recorded. (VERIFY on hardware)**
- **Where:** `PcoEdgeCamera.connect()` in `camera/drivers/pco_edge.py`. `pco.Camera(...)` performs the vendor default reset, and the comment calls this "intentional". The code never explicitly sets `timestamp` or `noise filter`, and never writes them to the HDF5 file.
- **Why it matters:**
  - The camera's noise filter / hot-pixel correction changes pixel values. If it were on, that would violate the raw-data policy without anyone noticing.
  - The in-image timestamp is wanted (user decision), but analysis has to know which pixels it overwrites.
  - Right now neither is guaranteed or recorded.
- **What to do:**
  - On every connect, and after every shutter-mode reboot, explicitly set `timestamp` to `binary`.
  - If `noise filter` appears in `cam.configuration`, set it to `off`.
  - Read both back, and refuse to acquire if they differ.
  - Write the full `cam.configuration`, plus the relevant `description` fields, as root attributes of every scan file. This includes the timestamp mode, noise filter, pixel rate, binning, `acquire` mode and delay.
  - Record in each file's attributes that pixels 0–13 of row 0 contain the BCD timestamp. Make the Python and MATLAB analysis exclude them.
  - Update `docs/hdf5_camera_schema.md`. Add a sentence to `docs/raw_data_integrity_policy.md` saying the binary timestamp is a deliberate, recorded camera setting, not a silent correction.
  - Add the real camera's `cam.configuration` readback to the hardware checklist (reminder 3).

**C2. FIFO read pacing. (Resolved during review; small follow-up only)**
- **What was checked:** in FIFO mode, `wait_for_new_image` returns as soon as any frame is waiting, so the read loop in `PcoEdgeCamera.iter_frames` does drain a backlog.
- **Remaining gap:** `wait_for_new_image` also returns without error when the recorder stops running (`bIsRunning` false). Make the driver report a clear "camera recorder stopped" error, not a confusing failure from `image(0)`.
- **Test:** a fake-SDK test with bursty arrivals (several frames per poll) that asserts the backlog drains, so a future SDK upgrade can't silently change this.

**C3. Hard-coded frame timeout.**
- **Where:** `PcoEdgeCamera.iter_frames`. Every frame wait uses `max(1.0, exposure + 1.0)`.
- **Why it matters:** in External Exposure Start mode, a trigger gap longer than about 1 s aborts the scan. The user expects such gaps once the motor moves between steps.
- **What to do:** use two timeouts, both recorded in the file:
  - **First frame of each recording: 30 s.** This covers the motor move, settle and trigger re-arm.
  - **Between frames: `max(1.0 s, exposure + 1.0 s)`**, the current value.
  - When a timeout fires, report "no trigger received for X s after frame N".
- In gated (non-continuous) scans, the recording stops during the move, so only the first-frame timeout spans the move.

**C4. Shutter-mode reboot and reconnect.**
- **Where:** `PcoEdgeCamera.set_readout_mode`. After `reboot_camera()` the code does a fixed `time.sleep(4.5)` and makes a single `connect()` attempt.
- **What to do:**
  - Replace this with up to **3 connect attempts**: wait 3 s, try; wait 5 s, try; wait 8 s, try. That's at most 16 s in total. Log each attempt and its error.
  - Only after all 3 fail, set `state_unknown=True`, with a message that names the attempts.
  - `close()` sets 100 ms and leaves the shutter mode as set (the user's decision of 2026-12-22). Never add back a forced Rolling Shutter.

**C5. Exposure is recorded from the cache, and its readback tolerance is wrong.**
- **Where:**
  - `CameraScanManager._acquire_and_save_step` and `PcoEdgeCamera._validate_frame` record `exposure_s` from cached Python state.
  - `BufferedCamera.__init__` caches settings once for the whole scan.
  - `PcoEdgeCamera.set_exposure_time` compares readback to the request with `rel_tol=1e-5`. The camera stores exposure as integer ticks (ns at ≤ 4 ms, µs above), so an off-grid request differs by up to one tick. For example, 12.3456 ms reads back as 12.345 ms, a relative difference of 5e-5. That gets rejected and latches `state_unknown`. The GUI avoids this only because its spinbox has 2 decimals.
- **What to do:**
  - Read exposure from the camera (and delay, trigger, ROI, pixel rate, readout) right before each recording starts. Store those readbacks in the file, along with the requested value. The **readback** is the value analysis uses.
  - **Acceptance rule:** accept when `|readback − request| ≤ max(2 µs, 1e-4 × request)`.
    - **It never false-rejects:** ticks are 1 ns up to 4 ms and 1 µs up to the 2 s maximum, so the window is always at least twice the largest quantization error. It is symmetric, so it doesn't depend on which way the SDK rounds.
    - **It is still accurate:** the worst accepted error is 0.4% at the 0.5 ms minimum and 0.01% at 20 ms and above. Real failures (×1000 unit errors, settings that didn't apply, the previous exposure still active) are far larger.
  - Put the rule in one shared helper. Use it everywhere exposure is compared: `set_exposure_time` in the driver and in `CameraScanManager`, the reboot restore and verify, and `verify_file`. That replaces the current mix of `rel_tol=1e-5` and `abs_tol=1e-9` checks.
  - **Tests:**
    - must be accepted: 12.3456 ms, 0.5000004 ms, 1.9999999 s;
    - must be rejected: a 10% mismatch and a ×1000 mismatch.

**C6. Unsafe generator and lock lifetime.**
- **Where:** `CameraScanManager.execute_scan` is a generator. It holds `self._camera_lock` and the `SCANNING` state across `yield`.
- **Why it matters:** if a consumer stops iterating without calling `close()`, the lock is held until garbage collection.
- **What to do:** either convert it to a callback or step-driven API, or make every caller wrap it in `contextlib.closing`. Add a test that abandons the iterator and checks that the manager returns to IDLE.

**C7. Continuous mode can mislabel data once an actuator exists.**
- **Where:** `ScanSequenceTask.run` in `gui/camera/workers.py` calls `execute_scan(..., continuous=True)`. In continuous mode, a single recording spans all steps and reads ahead of `on_step_start`. The rule "never use this around actuator changes" exists only as a docstring.
- **User:** continuous mode is a preliminary, metadata-only mode.
- **What to do:**
  - Keep the mode, but enforce the rule in code: turn it into a separate, clearly named metadata-only API that accepts no actuator or step hook.
  - Make the GUI label it "preliminary / no actuator".
  - This must be in place before any motor integration (Phase 4).

**C8. Partial files after a crash. (Low priority: "somewhat usable" is enough.)**
- **Where:** `_acquire_and_save_step` writes without SWMR and updates `frames_written` and flushes only every 32 batches. A process kill can leave a `.partial` that h5py cannot open, or one with a stale `frames_written`.
- **What to do:**
  - Update `frames_written` and flush every 8 batches (32 frames) instead of 32. Keep that only if the FPS benchmark (reminder 1) shows no loss; otherwise revert to 32.
  - Don't adopt SWMR; it adds complexity and MATLAB-compatibility risk for a low-priority goal.
  - Add a small `scripts/salvage_partial.py` that copies the frames up to `frames_written` from a readable `.partial` into a clearly marked `*_PARTIAL_SALVAGE.h5`. It must never modify the original.
  - Test: kill a writer subprocess mid-step, then assert the salvage script produces intact frames up to `frames_written`, or reports clearly that the file is unreadable.

**C9. Mock and fake fidelity.**
- **Where:**
  - `MockPcoCamera.can_pause_acquisition` (`tests/fakes/camera.py`) is `True`, so the mock never produces backpressure failures.
  - It never produces frame-ID gaps, FIFO overflow, SDK timeouts or recorder errors.
  - The PCO fakes in `tests/test_pco_driver_contract.py` encode the original author's assumptions about the SDK.
- **What to do:**
  - Add opt-in fault injection to the mock: drop a frame ID, overflow the FIFO, time out, raise in `stop()`, fail N reconnects after a reboot.
  - Add tests that check the GUI, the scan manager and the recovery journal all surface these cleanly.
  - Align the fakes with `docs/sdk_behaviour_verification.md`.

**C10. Per-frame `raw_meta` is stored as a Python repr.**
- **Where:** `PcoEdgeCamera._validate_frame` stores it as `str(dict)`. MATLAB cannot parse that.
- **What to do:** store it as JSON, using `_json_safe`.

**C11. Prevent FIFO overflow (no lost frames).**
- **Where:** the SDK recorder FIFO is capped at 256 MiB (`PCO_FIFO_BUFFER_BYTES` in `pco_edge.py`), about 23 full frames. That gives roughly 0.2–0.5 s of slack at full frame.
- **Why it matters:** if the reader thread pauses for longer than the FIFO lasts, the step fails with an overflow. Causes include GIL contention with the GUI or with h5py writes, a long HDF5 flush, or a disk hiccup. No data is lost silently today, but the step is lost.
- **Two rules apply.** A buffer only absorbs *temporary* stalls: `max survivable stall (s) = buffer bytes / camera data rate (B/s)`. For *sustained* recording, the average write speed must be at least the camera data rate.
- **What to do:**
  1. **Keep the reader thread minimal.** It should only wait, copy the frame out of the SDK, and append it to the RAM queue. Hashing, JSON, metadata building and HDF5 calls belong elsewhere.
     - Check whether h5py holds the GIL during the 4-frame writes or the periodic `flush()`.
     - If either can block the reader for a meaningful time, write in smaller pieces or move HDF5 writing into the existing storage process.
  2. **Make the FIFO size configurable.** Default 256 MiB, with a 1 GiB option subject to the existing RAM preflight. Record the value in each file. Add a command-line option to `scripts/stress_camera_storage.py` so reminder 2 can run both sizes.
     - Switch the default to 1 GiB only after reminder 2 passes.
  3. **Keep the big RAM queue** (`writer_queue_byte_budget`) as the second buffer. The FIFO covers reader stalls; the RAM queue covers disk stalls.
  4. **No runtime throughput comparison or preflight.** The program is fixed and runs the same way every time, so the stress test checks throughput once.
  5. **Record the peak FIFO fill** (`dwProcImgCount` in FIFO mode) **and the peak RAM-queue fill** in each file, for diagnosis after a failure. No live warnings.
  6. **Keep failing loudly.** On overflow, stop the step, keep everything already captured, and report it clearly. Never skip frames silently.
  7. No lab-PC machine settings; the user says the lab PC is already configured.
- **Test:** an offline fake-SDK test with an artificially stalled writer. It must survive a stall shorter than the buffer and fail cleanly with a longer one.

## Phase 2: TC motor (SMC100) reliability

> **Separate motor work was in progress during the review.** Before this phase, ask the user whether that work has been merged.
> - If it has, apply M1–M7 on top of it.
> - If it hasn't, don't edit `tc_motor/`. Write these items up as `tc_motor/docs/review_findings.md` for whoever is doing that work, and move on.

**M1. One transient serial timeout wedges the session.**
- **Where:** `SMC100Motor` in `tc_motor/drivers/smc100.py`. Any query exception sets `_stream_uncertain`, and only `connect()` clears it. After that:
  - `stop()` always raises;
  - `close()` calls `stop()` and fails;
  - `connect()` refuses with "Already connected";
  - the GUI cannot close, and the VISA lock stays held.
- **What to do:**
  - Add a resync path:
    1. send `ST`;
    2. flush the input buffer;
    3. send `TS` and read until a reply with the right axis and command prefix arrives (at most 10 reads);
    4. poll `TS` until standstill.
  - If resync succeeds, clear `_stream_uncertain`, but keep motion disabled until the user explicitly re-enables it.
  - Add an explicit, logged "release port after ST" escape hatch, so the GUI can always close.
  - Replace `test_timed_out_pa_error_check_attempts_stop_and_retains_uncertainty`, which asserts the wedged state as correct, with a test that recovery works.

**M2. Parameter rejections latch faults.**
- **Where:**
  - `SMC100Motor.move_to`: the ±SU/2 encoder-rounding check rejects `move_to(max_position_mm)` after the sequencer accepted it, and the rejection goes through `_fail`, which disables motion until reconnect.
  - `MotorSequencer` in `tc_motor/sequencer.py`: invalid relative steps or scan paths go through `_cleanup_after_error`, which sends ST and latches STOP.
- **What to do:**
  - Expose a driver `validate_target()` that includes the rounding check, and use it in sequencer prevalidation.
  - Validate before entering the try or cleanup blocks.
  - Reserve `_fail` for communication, state and controller faults.

**M3. Hard-coded motor timeouts.**
- **Where:** stop confirmation uses 3 s (driver `close()`, sequencer `stop_timeout_s`); the motion timeout uses 30 s.
- **What to do:** derive both from the controller's inspected `VA` (mm/s) and `AC` (mm/s²):
  - stop timeout = `VA/AC + 1 s`;
  - motion timeout = `1.5 × (distance/VA + 2·VA/AC) + 2 s`, where distance includes any overshoot from M4.

**M4. Arrival, settle and backlash.**
- **Where:** `MotorSequencer`. The default tolerance is 0.001 mm (1 µm) of stage position, settle is 0 s and returns on the first READY sample, and approach direction is uncontrolled while BA/BH = 0.
- **Geometry:** the stage doesn't drive a delay line. It moves CaF2 wedges sideways, so a displacement Δx changes the glass thickness by only `Δx · tan(wedge angle)`. Delay changes very gently with position. Never treat stage µm as delay.
- **Arrival tolerance: ±0.1 µm (0.0001 mm),** but never tighter than ±2 encoder counts (`2 × SU`, from the controller's `SU?`).
  - 0.1 µm is the LTA-HS minimum incremental motion in Newport's datasheet. Confirm it there and cite it in the code.
  - With the wedge gearing it is far more accurate than sub-cycle needs. It's used because the hardware can hold it reliably.
  - Once the LabVIEW conversion is ported, also record the delay equivalent of the tolerance in the file.
- **Settle:** after READY, poll `TP` every 20 ms. The move is settled when 5 consecutive samples are inside the tolerance window, typically about 0.1 s after READY. There is no separate minimum wait.
  - **Give-up timeout: 1 s**, about 10× a normal settle. On timeout, don't acquire. Fail the step with the last readback in the message.
  - Record the settled readback in the step metadata. Read `TP` once more after the step's acquisition and record that too.
- **Backlash: settling does not fix it.** The LTA-HS encoder sits on the motor shaft, not on the carriage. On a direction reversal, the shaft turns through the mechanical play before the carriage moves, and the encoder counts that as motion.
  - **Every move finishes travelling in the +mm direction.** A move to a lower position first goes to `target − 0.020 mm`, then up to `target`. A move to a higher position goes directly. This applies to scans, single moves and GUI moves.
  - **Overshoot: 0.020 mm (20 µm).** That is well above typical leadscrew play and costs milliseconds. Reminder 5 checks it against the backlash on the actuator's sticker.
  - Increasing scans pay the overshoot only before the first point. Decreasing scans pay one extra 20 µm move per point.
  - Keep the direction and overshoot as single named constants.
- **Safety:**
  - Prevalidate every overshoot position against the reviewed travel envelope before the scan or move starts.
  - If a target is within 20 µm of the lower limit, refuse with a clear message rather than skipping the overshoot.
  - Controller-side backlash compensation (BA/BH) stays at 0, as the driver already requires.
- Record the tolerance, settle parameters, approach direction and overshoot in every scan file's attributes.

**M5. Stage identity query. (VERIFY; implement the robust version)**
- **Where:** `SMC100Motor.connect()` and `move_to()` require `ZX?` to return exactly `LTA-HS`, and the test fakes return `"1ZXLTA-HS"`. The LabVIEW VI does send `ZX?`, but nothing in the repo records what the real controller replies.
- **Why it matters:** in the SMC100 manual, ZX may be the stage-configuration command, with `ID?` as the stage identifier. If so, every physical connect would fail. That's safe, but it blocks all use.
- **What to do:**
  - At connect, send **both** read-only queries, `ID?` and `ZX?`. Accept if *either* reply contains `LTA-HS` (case-insensitive substring, because `ID?` replies can carry suffixes).
  - Log both raw replies on every connect, and store them, and which query matched, in the motor info and in scan-file metadata.
  - If neither matches, refuse to connect. The message must show both raw replies and say: "Stage identity check failed. This check was changed during the 2026 review; if the stage really is the LTA-HS, check this query first."
  - Test fakes must cover all four cases: only `ID?` matches, only `ZX?` matches, both match, neither matches.
  - Add a note to `tc_motor/docs/motor_smc100.md` saying the identity query was changed and is the first suspect if connecting starts failing.

**M6. Per-move query count.**
- **Where:** each `move_to` sends about 14 serial transactions: `ZX?` and `VE`, seven settings reads (`SU? VA? AC? SL? SR? BA? BH?`), `TE`, and `TS`/`TP` in both the driver and the sequencer.
- **What to do: reduce each move to the 3 necessary queries**, and send the rest only where needed:

  | Query | When to send it |
  | --- | --- |
  | `TS` (state, ready/error) | every move: before `PA`, then polled until arrival |
  | `TE` (command error) | every move: right after `PA` |
  | `TP` (position) | every move: polled during arrival and settle, recorded after settle and after acquisition |
  | identity (`ID?`, `ZX?`, `VE`) | only at connect, and after a reconnect or resync |
  | settings (`SU? VA? AC? SL? SR? BA? BH?`) | at connect, once at the start of each scan, and after any error, resync or reconnect |

  - The rounding check and the M3 timeouts use the cached settings from the last read.
  - Settings can't change mid-session without this program noticing, because the exclusive VISA lock blocks other programs.

**M7. Mock realism.**
- **Where:** `tests/fakes/motor.py`.
- **What to do:** add deceleration time after ST, NOT REFERENCED and DISABLE states, TE errors, I/O timeouts and stale replies, encoder rounding, settle ringing, and backlash. The sequencer's fault, settle and overshoot paths then actually get exercised.

## Phase 3: Analysis

> **The analysis code is raw and will be reworked (user decision).**
> - **Implement only A4 and A5 now**, plus the timestamp-pixel exclusion from C1. They stop analysis from silently using failed files, invented metadata or timestamp pixels.
> - **Write A1–A3 and A6–A9** into `docs/analysis_review_findings.md` as a findings list, and don't rewrite those algorithms.

**A4. Readers ignore verification sidecars.** Every Python and MATLAB reader ignores `<stem>.verification.json`. Refuse FAILED files and warn on UNVERIFIED or missing sidecars, with an explicit override flag.

**A5. `hdf5_io.py` fills in missing identity.**
- **Where:** `load_full_scan` and its validation helpers in `camera/analysis/hdf5_io.py`.
  - Missing step and setpoint metadata is replaced with fabricated `0` / `0.0`.
  - Validation and loading read the setpoint keys in different orders.
  - `bool(meta["complete"])` treats the string `"False"` as True.
  - Every stack is held in RAM.
- **What to do:** raise on missing identity, use one key precedence and parse booleans properly. Stream per-step statistics instead of holding every stack.

**Findings list only (for `docs/analysis_review_findings.md`):**
- **A1. Background clipping biases g2 and beam widths.**
  - `camera/analysis/correlation.py` (`StreamingPixelG2.update`) and `hhg_analysis_axis_g2.m` compute `max(I − bg, 0)`. Clipping turns read noise into a half-normal distribution, so dark pixels report g2 ≈ π, and leftover offset pulls signal g2 toward 1.
  - `scripts/analyze_saved_scan_g2.py` defaults `--background 100`, crashes on a NaN centre, and prints a meaningless "PASSED" verdict.
  - `beam_profiling.py` clips after corner-median subtraction, inflating second-moment widths: roughly 20 px becomes about 74 px in a realistic case.
  - Fix direction: subtract a measured dark frame without clipping, mask low-SNR pixels, use a k·σ threshold or ISO-11146 D4σ for beams.
- **A2. Raw harmonic g2 includes the camera pedestal** (`compute_harmonic_g2_from_scan`, `--raw-intensity`). A true g2 of 2 can read as about 1.04. The user normally subtracts background first, so their workflow is fine. Relabel the raw output as a raw ADU moment ratio.
- **A3. MATLAB background arithmetic depends on the data type.** `hhg_analysis_read.m` computes `data − reference.pixels*0.95` in the native class: uint16 in frames mode, which saturates at 0, and double in step-means mode, which keeps negatives. Keep 0.95 (user decision, from the lab's original `ShowScanGUI.m`). Fix direction: cast to double first and record the factor.
- **A6. `correlation.py` file selection and pooling.** `max_steps` truncates lexicographically sorted names before validation, so `step_10` sorts before `step_2`. `pool_steps=True` inflates g2 by the across-step variance.
- **A7. Harmonic order assignment** assumes 0.5ω spacing, assigned right to left, with no consistency check. Keep it for now (user decision).
- **A8. SI fit** is unweighted OLS with a lax SNR cut and reports no uncertainty.
- **A9. Smaller items:**
  - MATLAB 1-based inclusive vs Python 0-based half-open indices;
  - MATLAB doesn't check `run_id`;
  - `spectral.py` and `harmonic_intensity.py` don't use `filesystem_path`, so long Windows paths fail;
  - the `analysis/harmonic_intensity` compatibility alias is missing;
  - the 100-px smoothing in `hhg_analysis_calibrate_grating.m` is dead code, copied from the original.
- **Tests to add when the analysis is reworked:**
  - thermal intensity (true g2 = 2) plus a known offset;
  - a dark-only pixel case that must not report g2 ≈ π;
  - the MATLAB uint16 path;
  - one shared HDF5 fixture analysed by both Python and MATLAB.

## Phase 4: Motor–camera integration (design first; implement only after approval)

There is no delay-scan integration yet. `MotorSequencer` never saves to HDF5, nothing converts position to delay, and camera setpoints are metadata only.

Write a short design doc covering:
- a gated (non-continuous) step loop: move with the M4 approach, settle, read back, record, then read back again;
- per-step motor readbacks in the HDF5 metadata;
- porting the lab's existing LabVIEW wedge-position→delay conversion faithfully, including how the zero-delay reference is recorded;
- STOP and fault propagation between the motor and camera workers, including the C3 first-frame timeout.

Then **stop and ask the user to approve it** before you implement it.

## Phase 5: Efficiency and simplification (only after Phases 1–3 pass)

- **Integrity overhead:** every acquisition is SHA-256 hashed, fsynced, and fully re-read in a separate process (`capture_pipeline.py`). **Keep this unless it measurably lowers FPS.**
  - Hashing measured 2.4 GB/s on one core of the dev PC (about 214 full frames/s). That is faster than the camera's USB link, so it is unlikely to be the limit.
  - The re-read can compete with the next step's writes for disk bandwidth.
  - Reminder 1 decides. Change nothing unless verification lowers FPS. If it does, defer verification to after the scan.
- **Raw harmonic g2:** compute it in one pass over the data. Vectorise the per-frame Python loop in `StreamingPixelG2.update`.
- **Split `gui/camera/camera_panel.py`:** about 2,650 lines in one class, covering live view, scan, ROI, diagnostics and settings. Split it into components without behaviour changes, under test.
- **Repo hygiene:**
  - Remove the Dropbox "conflicted copy" of `wAxis_Calibration` in `src/HHG analysis/matlab/reference/` only after the user confirms.
  - Point the duplicated `AGENTS.md` / `GEMINI.md` guidance at one source.

## Reminders for the user (tests on the lab PC when the time comes)

The agent must list these in its final report and put them in `docs/hardware_validation_checklist.md`. None can run offline.

1. **Checksum/verification FPS:** run `scripts/benchmark_capture_pipeline.py` with the real camera at the usual ROI and maximum frame rate, once with verification on and once off.
   - If the sustained FPS is the same, keep verification as it is.
   - Run the same comparison with the C8 flush interval at 8 and at 32 batches.
2. **FIFO/backlog stress run:** run `scripts/stress_camera_storage.py` for 10+ minutes at the real ROI and maximum frame rate, writing to the real data drive. This decides the FIFO size.
   - Run it once with the 256 MiB FIFO and once with 1 GiB, with the GUI open and in use.
   - Pass means no overflow and the PC stays responsive. Compare the recorded peak FIFO and RAM-queue fills.
   - Adopt 1 GiB only if it passes.
3. **Camera settings after connect:** run `check_camera_settings.py` (in the folder above the repo). Confirm the timestamp is `binary` and the noise filter is `off` or absent. After C1 is implemented, also confirm the same values in a saved file's attributes.
4. **Shutter-mode switch:** switch Rolling → Global → Rolling a few times. Check that it reconnects within the 3 attempts and that every setting reads back unchanged.
5. **Motor identity:** on the first real connect after M5, check the log for the raw `ID?` and `ZX?` replies and confirm the connect was accepted. If it fails with "Stage identity check failed", the identity query is the cause.
6. **Motor settle and backlash:** confirm the M4 values on the real stage.
   - Moves settle at ±0.1 µm, typically in about 0.1 s, well inside 1 s. Note the typical settle time.
   - A point reached from below and from above gives the same delay.
   - The 20 µm overshoot exceeds the backlash on the actuator's sticker.
   - Only if a check fails, change that one value, and record why.
7. **Motor serial-timeout recovery (M1):** unplug and replug the USB-serial cable while the stage is idle. The GUI should recover via resync, or at least close cleanly.
8. **External trigger gap:** pause the trigger for 2–5 s mid-recording and confirm the clear "no trigger" error. Confirm a step whose first frame arrives after 10 s still succeeds.

## Deliverables

1. A branch with small commits per item. The full suite must pass in the `.venv` and in a clean `.[test]` venv, on Python 3.10 and 3.12 at minimum.
2. `docs/sdk_behaviour_verification.md` (Phase 0 findings, with citations).
3. `docs/hardware_validation_checklist.md` (the reminders above, as ordered steps).
4. `docs/analysis_review_findings.md` (the Phase 3 findings list).
5. `tc_motor/docs/review_findings.md`, if Phase 2 was deferred.
6. A final report covering:
   - what was fixed, and what was already fixed by the Codex merge;
   - what was verified, and how;
   - what remains unverified;
   - any new value you had to choose;
   - before and after test counts;
   - the reminders list.
