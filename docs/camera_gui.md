# Camera agent guide

Use this guide to locate the camera code, trace a GUI action and find the tests
and evidence relevant to your assignment. The [camera handoff](camera_agent_handoff.md)
records the reference revisions, branch differences and historical lab results.

## Start with the revision

Record the checkout, branch, SHA and working-tree status before reproducing a
reported behavior. Check the lab revision when the report comes from the
acquisition PC. The ROI, measurement preview and STOP behavior differ across
branches. Use the [handoff's revision table](camera_agent_handoff.md#reference-revisions)
to identify the implementation you are looking at.

Read the [repository instructions](../AGENTS.md) and the
[raw-data integrity policy](raw_data_integrity_policy.md). Acquisition must
preserve every SDK-returned pixel, frame order and identity. Display and
saved-data analysis operate on separate data. Use the mock for GUI reproduction
and a fake SDK for driver-level checks. Physical operation requires explicit
authorization.

## Trace a GUI action

| Responsibility | Canonical entry point | Offline checks |
| --- | --- | --- |
| Camera window, controls, plotting and lifecycle | [camera_panel.py](../src/hhg_control/gui/camera/camera_panel.py) | [GUI workers](../tests/test_gui_workers.py), [ROI and live controls](../tests/test_roi_and_live_controls.py) |
| Qt workers and scan dispatch | [workers.py](../src/hhg_control/gui/camera/workers.py) | [GUI workers](../tests/test_gui_workers.py) |
| Acquisition state, HDF5 writer and recovery | [scan_manager.py](../src/hhg_control/camera/sequencer/scan_manager.py) | [streaming and integrity](../tests/test_streaming_and_integrity.py), [acquisition recovery](../tests/test_acquisition_recovery.py) |
| Continuous reader, durability and independent verification | [capture_pipeline.py](../src/hhg_control/camera/sequencer/capture_pipeline.py) | [production capture](../tests/test_production_capture_pipeline.py) |
| Camera contract, real driver and simulation | [drivers](../src/hhg_control/camera/drivers/) | [PCO driver contract](../tests/test_pco_driver_contract.py), [mock camera](../tests/test_mock_camera.py) |
| Saved-camera analysis | [analysis](../src/hhg_control/camera/analysis/) | [analysis tests](../tests/test_analysis.py), [spectral analysis](../tests/test_spectral_analysis.py) |

On the main reference revision, **Take Measurement** follows
`CameraMainWindow` → `ScanSequenceTask` →
`CameraScanManager.execute_scan(continuous=True)`. Continuous recording
can span files with metadata-only setpoints. The actuator integration on the
Scan branch uses distinct visits that bind frames to verified recording
context. See the [project layout](project_layout.md) for compatibility imports.

## Reproduce through the GUI when the assignment calls for it

From the repository root, open [run_camera_gui.vbs](../run_camera_gui.vbs).
Use [run_camera_gui.bat](../run_camera_gui.bat) for console startup errors.
Both use this checkout's virtual environment. The direct entry point is:

```powershell
.\.venv\Scripts\python.exe -m hhg_control.gui.camera
```

1. Select **Simulated**. **GO** starts live view, **RUNNING** shows its status,
   and **STOP** requests a cooperative stop.
2. Set exposure, trigger mode and ROI. ROI uses absolute, zero-based sensor
   coordinates with an exclusive upper endpoint. On the main reference
   revision, **Apply ROI** programs the sensor before **Take Measurement**.
3. Choose a scratch storage directory, setpoints and frames per step. Press
   **Take Measurement** to exercise the same dispatch path used in the lab.
   Main displays the last frame from each saved step. A successful scan can
   restore previously active live view. STOP, errors and window close suppress
   automatic resume.
4. Check the source label, acquisition log, HDF5 output and verification
   sidecars. The color bar endpoints adjust display limits in ADU.
   **Fundamental Analysis** opens the separate saved-data window.
   **Diagnostics…** opens the [camera exposure-delay tool](camera_delay_characterization.md).

For authorized physical work, confirm serial **61008541** and the actual
settings from camera readback. Changing Rolling Shutter ↔ Global Shutter
reboots the camera. Global Shutter exposure is limited to 100 ms.
[Readout switching and recovery status](camera_readout_switching.md)

## Find the right reference

- [HDF5 schema and verification sidecars](hdf5_camera_schema.md) for file
  layout, completion states and **Durable FPS**.
- [Recovery of returned frames](acquisition_recovery.md) for STOP and failure
  evidence. [Saved-scan inspection](inspect_camera_scan.md) for Python and MATLAB.
- [Physical camera validation](camera_lab_validation_plan.md),
  [storage benchmarks](storage_diagnostics_and_pixel_verification_plan.md),
  and [external-trigger validation](external_trigger_validation.md) for
  execution paths and timing definitions.
