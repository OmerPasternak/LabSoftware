# Project layout and stable entry points

The shared project root contains `AGENTS.md`, `GEMINI.md`, `README.md`,
`pyproject.toml`, the launchers, `docs/`, `scripts/`, `tests/` and
`application tests/`. Keep these shared resources at the root so notebooks,
analysis tools and future instruments can find them without hardcoded paths.

```text
src/hhg_control/
  gui/                     instrument interfaces
    camera/                existing camera window, workers and selections
  camera/                  camera instrument implementation
    drivers/               abstract camera, PCO driver, not-connected
                           placeholder, defaults
    sequencer/             camera acquisition, buffering, integrity and writing
    analysis/              read-only saved-camera analysis (incl. pixel_diagnosis
                           for steps that fail pixel verification)
  tc_motor/                self-contained TC motor (LTA-HS/SMC100) feature
    drivers/               abstract motor, SMC100 driver
    sequencer.py           bounded moves and reusable measurement loops
    lab_settings.py        lab safety profile path/loader and MOTOR_SETTLE_S
    gui/                   separate motor window and background worker
    tests/                 offline motor and Qt regression tests
    docs/                  motor guide, profile template, and agent handoff
    run_TC_motor.bat       launcher resolving this checkout from its own path
  scan/                    camera + TC motor stop-and-go scans, per-step
                           metadata, the saved-file timing report and the
                           scan benchmark (benchmark.py is temporary bring-up
                           code)
  safe_io.py               shared filesystem/resource checks
  project_paths.py         checkout-resource discovery, independent of cwd
```

The independent offline analysis application is in **`src/HHG analysis/`**,
as requested for the lab analysis integration. Its Python import name is
`hhg_control.hhg_analysis`: a small source bridge and setuptools package mapping
support the folder name containing a space without renaming it. It contains the
Qt launcher, MATLAB implementation, source archive, launchers, feature guide and
`INACTIVE_FEATURES.txt`. Existing `hhg_control.gui.fundamental_analysis` imports
remain aliases. The camera button imports the new module; camera acquisition,
drivers and sequencing remain in their established packages. The installed
`hhg-analysis` entry point and `run_hhg_analysis.vbs/.bat` open it independently.
The [offline analysis overview](analysis.md) maps user-facing entry points to
the MATLAB and Python workflows.

No acquisition logic, numerical processing, hardware settings, data format or
GUI appearance changes are part of this reorganization. The raw-data integrity
policy still applies to every instrument.

For another instrument, add its implementation beside `camera/` and its
interface under `gui/`. Preserve the driver/sequencer/GUI boundaries and
add a fake of the driver in `tests/fakes/` for the offline tests. Do not
put physical instrument logic into GUI code or modify the camera package just
to register an unrelated instrument. Shared orchestration can be added as a
separate feature when its experiment requirements are defined.

## Compatibility

Old imports under `hhg_control.drivers`, `hhg_control.sequencer`,
`hhg_control.analysis` and `hhg_control.ui.camera` remain compatibility aliases.
They resolve to the same module/class objects, including monkeypatches and
spawned-process imports. Edit canonical implementations in `camera/` or `gui/`,
not the alias files. Existing notebooks/scripts keep their current import paths,
except the removed simulator (`hhg_control.drivers.mock_camera`, `MockPcoCamera`).

`run_camera_gui.bat` and `run_camera_gui.vbs` resolve the checkout from their own
location and launch `python -m hhg_control.gui.camera`. The installed
`hhg-camera`, `hhg-tc-motor` and `hhg-analysis` entry points are windowless
`gui-scripts` (`.venv\Scripts\hhg-*.exe`). They go through
`hhg_control/app_launch.py`, which adds a crash log and error dialog and then
runs the same `main()`; inside a source checkout they first switch to the
checkout folder, as the `.vbs`/`.bat` do, whatever folder they start in. The
old `python -m hhg_control.ui.camera_gui` entry still works.

Analysis scripts and notebooks remain at their current project-relative paths.
Resource lookup scans for the checkout's `pyproject.toml` and `src/hhg_control`
instead of depending on package depth. User data locations and the per-user
harmonic map are not relocated by the code reorganization.
