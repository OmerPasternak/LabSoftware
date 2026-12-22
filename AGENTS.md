# LabSoftware: agent instructions

Shared by every coding agent: Claude Code loads it through `CLAUDE.md`, Gemini
through `GEMINI.md`, and Codex reads it directly. It is loaded in full every
session, so keep it short. Put detail in `docs/` and link it from
[Read on demand](#read-on-demand). Keep day-to-day lab conditions out of this
file; it holds lasting rules only.

## Project

- Instrument control and analysis for an attosecond high-harmonic-generation
  (HHG) experiment, replacing a legacy LabVIEW system. Hardware: a pco.edge 5.5
  sCMOS camera (optional `pco` SDK) and a Newport LTA-HS actuator on an
  SMC100CC controller (optional pyvisa) that slides CaF2 wedges to set the
  optical delay.
- Python 3.10–3.12, PyQt6/pyqtgraph, h5py. Saved data is HDF5 read by the
  student's MATLAB analysis, with full metadata (timestamps, instrument
  settings, scan parameters) stored next to the raw data.
- The student is a physicist, fluent in MATLAB, and newer to Python packaging,
  git and software architecture. The code runs unattended live experiments:
  prefer boring, explicit, well-tested code over clever abstractions.

## Hard rules (stop and ask before breaking any)

1. **Never manipulate acquired data.** Save every SDK-returned pixel unchanged,
   preserving frame order and identity. No subtraction, filtering, smoothing,
   normalization, rescaling, clipping, binning, lossy storage or frame
   rejection in the acquisition payload, including for performance. Analysis
   and preview work on separate copies and never feed back into raw data.
   Follow [the raw-data policy](docs/raw_data_integrity_policy.md).
2. **Never command real hardware yourself.** Build and test against the
   fakes in `tests/fakes/`: GO and Connect in either window open the real
   instruments. Never weaken the guard in the root `conftest.py`. The
   student runs hardware tests from a written checklist. Code that commands
   stages, shutters, high voltage or gas needs the student's review before it
   reaches the lab.
3. **Never widen physical limits.** The TC motor's hard travel is 0–40 mm
   (`HARD_TRAVEL_MM` in `tc_motor/drivers/smc100.py`); the driven stage ends
   near 45 mm, not at the actuator's 50 mm. Confirm safe limits with the
   student before writing any setter that could exceed them. On errors or lost
   connections, fail safe (stage stopped, shutter closed).
4. **Edit canonical modules only** (see [Layout](#layout)). The legacy packages
   are `sys.modules` aliases: keep old imports working and never put logic in
   them.
5. **Git:** small logical commits with clear messages. Push only when the
   student explicitly asks. Never force-push or rewrite pushed history.

## Layout

```text
src/hhg_control/
  camera/       drivers/ (abstract, PCO) · sequencer/ (acquisition,
                buffering, integrity, writing) · analysis/ (read-only)
  gui/          instrument windows
  tc_motor/     self-contained motor feature: drivers/, sequencer.py,
                lab_settings.py, gui/, tests/, docs/
  scan/         camera + motor scans, per-step metadata, scan report
  safe_io.py · project_paths.py
src/HHG analysis/   offline analysis app (import name hhg_control.hhg_analysis)
tests/              offline test suite (motor tests live in tc_motor/tests/)
  fakes/            fake camera and motor, used by tests only
scripts/, application tests/   lab and diagnostic scripts; several talk to hardware
```

Legacy aliases: `hhg_control.drivers`, `.sequencer`, `.analysis`, `.ui.camera`.
Full map: [docs/project_layout.md](docs/project_layout.md).

## Architecture

- Three layers. **Driver:** one class per instrument with `connect()`, `close()`
  and getters/setters, and no knowledge of experiments. **Sequencer:** composes
  drivers into scans and acquisition loops, with no knowledge of the GUI.
  **GUI:** thin, and talks to the sequencer.
- Instruments are **Actuators** (`move_to`, `get_position`, `is_moving`, `stop`,
  `home`) or **Detectors** (`acquire`, `set_exposure`, `get_data`). Sequencers
  depend on these abstractions, never on vendor classes.
- Every driver has a fake with an identical interface in `tests/fakes/`. The
  program (`src/`, `scripts/`) never uses it: there is no simulated mode.
- Units at interfaces: position mm, delay fs, time s, wavelength nm, energy eV,
  voltage V. Never raw motor steps.
- Lab-wide constants have one source: the motor settle time (`MOTOR_SETTLE_S`)
  and the safety profile (`load_lab_profile()`) live in
  `tc_motor/lab_settings.py`. Never add per-window copies or GUI fields for them.
- Prefer PyVISA for instrument communication; use a vendor SDK only when needed.
- A new instrument follows the `instrument-driver-scaffolder` skill: audit the
  LabVIEW VI and the bus, check PyMoDAQ/PyMeasure/QCoDeS first, write a base
  class with limit validation, then the fake in `tests/fakes/`, then the driver.
- New software must run alongside LabVIEW per experiment type; never require a
  full cutover.

## Commands (PowerShell, from the repo root)

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\test_<area>.py   # targeted
.\.venv\Scripts\python.exe -m pytest -q                         # full offline suite
.\run_camera_gui.bat                                            # camera GUI
```

MATLAB-backed tests need a refreshed `PATH` first; see
[docs/ci_lessons.md](docs/ci_lessons.md).

## Testing

- Run the tests relevant to each change. Run the full suite after broad or
  risky changes and before every commit that touches code or tests.
  Documentation-only edits need no test run. Always report what was and was not
  tested.
- CI runs on Windows with Python 3.10, 3.11 and 3.12 and installs only `.[test]`
  (no `pco`, no pyvisa). Offline tests must pass without the SDKs or hardware.
- Before any push, CI investigation, or dependency/packaging/pytest-config
  change, read [docs/ci_lessons.md](docs/ci_lessons.md).

## Working style

- Decide technical implementation yourself. Ask the student only about
  scientific requirements, physical safety limits and GUI behaviour, and before
  hard-to-reverse architecture choices (driver contracts, threading model),
  where you explain the trade-off.
- Match established patterns instead of introducing a new style.
- Explain new Python or software-engineering concepts briefly, in place.
- Every driver and sequencer function gets a docstring covering what it does,
  its units and safe ranges. Other lab members read them.
- The student starts the camera GUI from a desktop shortcut to the per-PC
  `Data acquisition.exe` (README, "Windows launchers"). Plain code changes need
  nothing. If a change touches `pyproject.toml` dependencies or
  `[project.gui-scripts]`, renames or moves the `hhg_control.app_launch`
  functions, or changes where `.venv` or the `.exe` lives, tell the student
  plainly in your final report, with the exact commands to re-run (`pip
  install -e .`, `scripts\create_data_acquisition_exe.py`) and whether the
  shortcut must be remade.

## Definition of done

1. A fake counterpart exists in `tests/fakes/`.
2. At least one offline test exercises it against the fake.
3. Docstrings explain units and non-obvious hardware behaviour.
4. It is committed with a clear message.

## Read on demand

| When | Read |
| --- | --- |
| Any acquisition or saving change | [raw-data policy](docs/raw_data_integrity_policy.md), [HDF5 schema](docs/hdf5_camera_schema.md) |
| Before a push, a CI failure, or a dependency/packaging/pytest-config change | [CI lessons](docs/ci_lessons.md) |
| Motor driver or serial work | `src/hhg_control/tc_motor/docs/` (`motor_smc100.md`, `motor_serial_evidence.md`, `motor_development_handoff.md`) |
| Analysis work | [analysis overview](docs/analysis.md), [analysis handoff](docs/analysis_agent_handoff.md) |
| A task prompt the student names | `docs/agent_tasks/` (load only the one named) |
| Domain topics | `.agents/skills/` (HDF5 schema, PyQt streaming, PyVISA/serial, safety interlocks, HHG optics, g2 correlations, timing) |
