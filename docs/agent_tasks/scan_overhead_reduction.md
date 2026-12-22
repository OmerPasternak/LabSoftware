# Agent prompt: measure and reduce the per-step scan overhead (plan A)

> Task prompt written 2026-12-09 from the student's notes on the 2026-12-08
> benchmark. Load it only when the student names it. Mark phases here as they
> are completed, with the commit.

You are working in `LabSoftware` on the stop-and-go TC motor + pco.edge scan
(`src/hhg_control/scan/`, camera side in `src/hhg_control/camera/sequencer/`,
motor in `src/hhg_control/tc_motor/`). Read `AGENTS.md`,
`docs/raw_data_integrity_policy.md` and `docs/hdf5_camera_schema.md` first and
follow the coding cycle in `CLAUDE.md` (explain → code → verify).

## Shared branch and folder (read first)

Work on branch **`scan-tests`** in the main checkout (no worktree). Another
agent is building the triggered-mode ROI test
(`docs/agent_tasks/triggered_roi_saving_test.md`) **in the same folder and
branch, at the same time**. The student handles pushing. Rules:

- Never switch branch, stash, reset, rebase, `git checkout -- <file>` or
  `git add -A`/`git add .`. Stage only your own paths by name; run
  `git status` before every commit.
- Both of you add to `src/hhg_control/gui/camera/scan_phase_tests.py`. Re-read
  it right before each edit, keep edits small and additive (your own tab
  and functions), and never undo or "fix" the other agent's changes.
- If a test fails or the safety gate blocks a commit because of the other
  agent's unfinished files, don't touch or `mark` them. Report it and commit
  your own reviewed files once the gate allows.

## All tests: one button, one report

Every test you build or change runs from **one button** in the Tests dialog,
with all inputs on that tab. Each run writes **one report file**: a single
JSON with settings, summary and per-step/per-row tables, readable in MATLAB
with `jsondecode`. No separate CSV or summary files. This applies to the
existing benchmark too: merge its JSON + CSV into one file. Raw HDF5 data
files are data, not reports, and are unchanged.

## Background (benchmark of 2026-12-08, free-running, 3 steps/run)

- Per-step overhead about 1.13 s (1.04–1.27 s): move + confirm about 0.65 s
  (about 0.59 s even for a 0 µm move), arm → first frame about 0.39 s, rest about 0.1 s.
- Efficiency 45–47 % at 500 frames/step, 82–85 % at 3000. Recording rate about
  500 fps at the ROI used (the ROI was not recorded).
- One motor reply recovery per about 3 moves, all recovered.

Per step, the camera side currently: opens a new HDF5 file, creates a new
writer (`CameraScanManager`) and reader (`BufferedCamera`, its thread and
queue), then calls `PCOEdgeCamera.iter_frames` → `self._cam.record(mode="fifo")`,
which builds the vendor recorder from scratch, and waits for the first frame.
The motor side: status check, `PA`, then polls every `poll_interval_s` (50 ms)
until two agreeing READY readbacks (`MotorSequencer`, `tc_motor/sequencer.py`).

## Student decisions (use these; do not re-ask)

| Topic | Decision |
| --- | --- |
| A1 timing breakdown + long benchmark | **Do it** (phases 1–2). |
| Reusing the post-recording readback as the next move's start check | **Dropped.** |
| Shortening the 50 ms poll pause | **Not now.** Only measure how many polls a move takes. |
| Motor reply recoveries | **Measure only** (count and time lost). Do not fix: it may be solved in hardware soon. |
| Open the next file and warm up writer/reader during the move | **Wanted, only if** nothing can cross-talk and measurement integrity is unchanged (phase 3). |
| Reusing the camera recorder across steps | **Rejected.** Keep a fresh recorder start per step: safer for this purpose. |

## Phase 1: timing breakdown (no behaviour change)

Record per step, and summarise per run (mean, median, p95, max):

- Motor: time `PA` → first not-moving reading, time spent confirming arrival
  (two agreeing READY readings), number of status polls, number of reply
  recoveries **and the time they cost**.
- Camera: HDF5 file open + dataset creation, writer/reader start, the
  `record()` call itself, `record()` → first frame, end of recording → file
  closed/handed to storage, post-recording motor readback.
- Run-level: ROI (x0, y0, x1, y1), exposure, trigger mode, frame size in bytes,
  data rate in MB/s, writer queue peak (% of its byte budget), disk write MB/s.

Reuse what exists (`writer.last_step_timing`, `source.summary()`,
`acquisition_diagnostics` in the PCO driver, `scan_report.py`) before adding
new timers. Keep the cost on ordinary acquisitions negligible. Put the new
numbers in the benchmark's single report file. **Do not add HDF5
attributes without asking the student** (saved-data format); if they agree,
update `docs/hdf5_camera_schema.md`.

## Phase 2: long-scan benchmark preset

Add a one-button "Long scan" preset to the benchmark tab: **40 steps × 5000
frames**, free-running, current ROI and exposure, step size selectable from the
existing choices.

- Before starting, show the estimate (total frames, GB, expected duration) and
  check free disk space ≥ 1.2 × the estimate; refuse otherwise. At full width
  this can be about 100+ GB, so say so plainly.
- Motor setpoints go through the existing preflight and lab profile limits. Never
  widen limits.
- Report: **effective fps** (all frames / total wall time, moves included),
  recording fps, efficiency, overhead breakdown from phase 1, and a per-step
  table so trends over 40 steps are visible (e.g. overhead or disk rate changing
  once Windows' write cache fills). Also: total GB written, reply recoveries.
- One report file, next to the existing benchmark outputs.

**Stop after phase 2.** Give the student a short report of the offline work
and a lab checklist for running the long benchmark. Do phase 3 only after they
send back the real numbers and say go.

## Phase 3: prepare the next file during the move (needs the student's OK)

"Warming up" means: creating the step's HDF5 file and empty datasets and
starting the per-step writer and reader threads and their queues, so that they
are already waiting when the first frame arrives instead of being set up after
the motor is confirmed.

Do this while the motor moves, with these guarantees, each covered by a mock test:

1. The camera's `record()` is still called only after the move has returned
   confirmed READY. No frame can exist before arrival.
2. The file for step N contains exactly the frames of step N: same frame IDs,
   count, order and pixels as with the old ordering. Compare a mock scan made
   both ways, dataset by dataset and attribute by attribute (timing values excepted).
3. Per-step motor metadata (`attrs_before`) is written from the status read
   **after** the move, never from a status taken before it.
4. A failed or aborted move during preparation leaves no misleading file. Use
   the existing abort/incomplete-evidence path. If it would leave an empty
   file, ask the student how to handle it.
5. No new shared state between the motor worker and the camera thread beyond
   what exists. One owner for serial I/O, as now.

Measure the gain with the long benchmark in an offline test with the fakes, and give the student
the lab checklist to measure it for real. Keep the change only if the student
agrees after seeing the numbers.

## Verify and report

Follow `CLAUDE.md` step 3 (gate status, `test-runner`, `lab-safety-reviewer`
if the gate asks). Final report: what changed, what was tested, what was not
(real hardware, Python 3.10), and the lab checklist.
