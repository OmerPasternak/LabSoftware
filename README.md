# HHG Control

Instrument-control software for the HHG laboratory, with separate camera,
saved-data analysis and TC motor interfaces. Camera development supports
simulated and physical sources.

## Camera

Open [run_camera_gui.vbs](run_camera_gui.vbs) on Windows. Use
[run_camera_gui.bat](run_camera_gui.bat) for console startup diagnostics.
Start with **Simulated**. The lab installation uses 64-bit Python
3.12 and the PCO SDK version pinned in [pyproject.toml](pyproject.toml).

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m hhg_control.gui.camera
```

Acquisition preserves every SDK-returned pixel and frame identity. Display
and analysis operate on separate data. [Raw-data integrity policy](docs/raw_data_integrity_policy.md)

| Start here | Coverage |
| --- | --- |
| [Camera agent guide](docs/camera_gui.md) | Source map, GUI reproduction and offline tests |
| [Camera agent handoff](docs/camera_agent_handoff.md) | Reference revisions and historical evidence |
| [Lab validation plan](docs/camera_lab_validation_plan.md) | Physical setup, short tests and release criteria |
| [HDF5 schema](docs/hdf5_camera_schema.md) and [saved-scan inspection](docs/inspect_camera_scan.md) | Raw data, verification, timing and MATLAB readers |
| [Storage diagnostics](docs/storage_diagnostics_and_pixel_verification_plan.md) and [external-trigger validation](docs/external_trigger_validation.md) | Benchmarks, FPS definitions and scope comparison |

## HHG analysis

Double-click `run_hhg_analysis.vbs` (or `.bat`) to open the independent analysis
window. The camera GUI's **Fundamental Analysis** button opens the same window.
The self-contained feature lives in [`src/HHG analysis`](src/HHG%20analysis/).
It includes the selected original MATLAB scan analyzer, parameterized lab
workflows, preserved source variants and independent launchers. See the
[feature guide](src/HHG%20analysis/docs/feature_guide.md) and the durable
[inactive-feature checklist](src/HHG%20analysis/INACTIVE_FEATURES.txt).

## TC motor

Launch `src/hhg_control/tc_motor/run_TC_motor.bat` or `python -m hhg_control.tc_motor.gui` for the independent
Newport LTA-HS/SMC100 interface. It starts disconnected in mock mode. Physical
inspection and reviewed motion profiles, STOP/close behavior, calibration, and
measurement-loop examples are described in [the motor guide](src/hhg_control/tc_motor/docs/motor_smc100.md).
No physical motor validation has been performed; the camera interface is separate.

## Offline tests

Follow the environment and Windows PATH instructions in [AGENTS.md](AGENTS.md).
For offline CI parity, install `.[test]` in an isolated environment. Run the
suite from the repository root:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Pytest writes under `data/test_artifacts/pytest/`. The [GitHub workflow](.github/workflows/tests.yml)
runs on Windows with Python 3.10, 3.11 and 3.12. Physical acceptance follows
the [camera lab plan](docs/camera_lab_validation_plan.md).

See the [project layout](docs/project_layout.md) for canonical source paths
and compatibility entry points.
