# Agent prompt: triggered-mode ROI test at a safe saving rate (plan B)

> Task prompt written 2026-12-09 from the student's notes on the 2026-12-08
> benchmark. Load it only when the student names it. Mark phases here as they
> are completed, with the commit.

You are working in `LabSoftware` on the camera test tools in the camera GUI
(Tests dialog: `src/hhg_control/gui/camera/scan_phase_tests.py`, logic in
`src/hhg_control/scan/`). Read `AGENTS.md`, `docs/raw_data_integrity_policy.md`
and `docs/hdf5_camera_schema.md` first and follow the coding cycle in
`CLAUDE.md` (explain → code → verify).

## Shared branch and folder (read first)

Work on branch **`scan-tests`** in the main checkout (no worktree). Another
agent is working on the scan overhead characterization
(`docs/agent_tasks/scan_overhead_reduction.md`) **in the same folder and
branch, at the same time**. The student handles pushing. Rules:

- Never switch branch, stash, reset, rebase, `git checkout -- <file>` or
  `git add -A`/`git add .`. Stage only your own paths by name; run
  `git status` before every commit.
- Both of you add to `src/hhg_control/gui/camera/scan_phase_tests.py`. Re-read
  it right before each edit, keep edits small and additive (your own tabs
  and functions), and never undo or "fix" the other agent's changes.
- If a test fails or the safety gate blocks a commit because of the other
  agent's unfinished files, don't touch or `mark` them. Report it and commit
  your own reviewed files once the gate allows.

## All tests: one button, one report

Every test you build runs from **one button** in the Tests dialog, with all
inputs on that tab. Each run writes **one report file**: a single JSON with
settings, summary and per-row tables, readable in MATLAB with `jsondecode`.
No separate CSV or summary files. Raw HDF5 test recordings are data, not
reports, and are saved as usual.

## Background

- pco.edge 5.5, USB 3.0, Global Shutter: datasheet 455 fps at 2560 × 128, about
  58,000 rows/s. **Height sets the frame rate.** The data rate is about
  290–300 MB/s at full width whatever the height; only a narrower width lowers it.
- The existing ROI speed test (`scan/roi_speed.py`) runs free-running, discards
  pixels and only *predicts* triggered capture (`pulses_captured`, 3 % margin).
  Triggered mode was never measured. Saving was never tested at these rates.
- Trigger mode for the laser is `TriggerMode.EXTERNAL_EXPOSURE_START`. The
  trigger comes from the laser system and is sometimes off.
- The binary in-image timestamp is on (BCD in the first 14 pixels of row 0).
  Decode it from a **copy**; never alter saved pixels.

## Student decisions (use these; do not re-ask)

| Topic | Decision |
| --- | --- |
| Pulse rate | **1000 Hz by default**; 500 Hz must be one click away (it may be usable soon). |
| Test design (B1) | Approved as below. |
| Pass criteria (B2) | Approved as below. |
| Disk speed test (B3) | Approved: build it. |

## Status

| Phase | State |
| --- | --- |
| 1 (B3) disk speed test | Done offline in `ccca833`: Tests dialog tab "Disk speed" (`scan/disk_speed.py`). Lab run pending. |
| 2 (B1) triggered ROI tab | Done offline in `ccca833`: tab "Triggered ROI" (`scan/triggered_roi.py`). Lab run pending. |
| 3 (B2) pass rules and soak | Done offline in `ccca833` (same tab, same button). Lab run pending. |

Lab confirmations still open: the BCD timestamp layout and that the report
says `timestamp_method = camera_bcd` (a host-clock estimate never passes), and
that the SDK's trigger timeout is recognised as "No trigger detected".

## Phase 1 (B3): disk speed test

One button and one report: it measures the **sustained** write speed of the data drive (default:
the configured data root's drive).

- Write one scratch file in chunks the size the HDF5 writer uses, `fsync` at
  regular intervals, and log MB/s over time so the point where Windows' RAM
  cache stops hiding the disk is visible.
- Default size: 2 × installed RAM, capped at free space minus a safety margin;
  show the size and ask before starting. Sustained speed = the rate after the
  cache knee (e.g. the last half of the run).
- The test deletes **only its own scratch file** when it ends, also on stop or error.
- Report sustained MB/s and compare it with the camera data rate for the current
  window: is there at least 1.5× margin?

## Phase 2 (B1): "Triggered ROI" tab

Inputs: pulse rate (1000 / 500 Hz switch), list of ROI heights, frames per
height (default 5000), repeats per height (default 2). Height defaults follow
the rate, bracketing the datasheet prediction (about 56 rows at 1 kHz, about 112 at
500 Hz, with the 3 % margin); the student can edit them. Width = current X range,
centred as in `centred_roi`.

For each height, in **ascending** order:

1. Set the ROI and trigger mode and verify both by readback. Restore the
   original ROI and trigger mode afterwards, on success, stop and error alike.
   The motor is not used.
2. Refuse (with a clear message) an exposure that cannot fit the pulse period
   with the margin.
3. Wait for the first frame with a short timeout. If none arrives, stop with
   "No trigger detected: is the laser trigger on?" and touch nothing else.
4. Record through the **real save path** (same writer, HDF5 schema and
   integrity checks as a scan) into a dated test folder, one file per
   height × repeat. Pixels are saved untouched.
5. Measure: captured fps; **pulses missed** from the camera timestamps (frame
   intervals in units of the pulse period; missed = Σ(round(dt × rate) − 1)),
   with a host-clock count-based fallback if timestamps are missing; FIFO
   overflow; writer queue peak (% of byte budget); disk MB/s; fsync time;
   integrity result.
6. A FIFO overflow or integrity failure is a clean, reported failure for that
   height. If the driver latches a lockout, end the test there, report, and
   tell the student how to recover. Do not auto-reconnect.

Before starting, show the expected data volume and check free disk space.
Keep the test files and report their folder and total size. Ask the student
before adding any automatic deletion.

## Phase 3 (B2): pass criteria and recommendation

A height passes only if **every** repeat has:

- 0 missed pulses (or exactly every 2nd pulse, if the student picks that mode),
- 0 FIFO overflows and all integrity checks passing,
- writer queue peak ≤ 50 % of its byte budget,
- disk throughput ≥ 1.5 × the camera data rate (use the phase 1 sustained figure),

and the tallest passing height then passes a **soak** run writing at least
2 × RAM in total. The soak is part of the same button press: sweep, then soak
automatically on the tallest passing height (an "Include soak" option, on by
default). Show the size and duration estimate for the whole run before it starts.

The run's single report gives the tallest passing height for the chosen rate,
with its fps, MB/s and margins, plus every height's row and the soak result.
If none passes at full width, it says which narrower width would bring the data
rate under the disk's limit with 1.5× margin. The report records the latest
disk-test result it compared against (file and value).

## Offline testing

Extend the fake camera (`tests/fakes/`), keeping its interface identical, to simulate an
external trigger: a pulse rate, a frame time that scales with ROI height, missed
pulses when a frame is not finished, a missing trigger, and in-image timestamps.
Test the following: pulse counting, ascending stop at first failure, ROI/trigger
restore on every exit, the no-trigger message, exposure refusal, disk-space
refusal, and that the disk test deletes only its own file.

## Verify and report

Follow `CLAUDE.md` step 3 (gate status, `test-runner`, `lab-safety-reviewer`
if the gate asks). Final report: what changed, what was tested, what was not
(real camera and trigger, Python 3.10), and a lab checklist: B3 first, then
B1 at 1000 Hz and, when available, 500 Hz, then the soak.
