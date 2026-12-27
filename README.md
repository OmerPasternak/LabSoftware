# HHG Control

Python instrument-control software for the laboratory pco.edge 5.5 camera. The
project separates camera drivers, scan sequencing and storage, and the PyQt GUI.
The program works with the real instruments only. The offline tests use fakes
of the same drivers in `tests/fakes/`.

Code is grouped into [`gui`](src/hhg_control/gui/) and
[`camera`](src/hhg_control/camera/) packages. Shared guidance stays here and in
[`docs/`](docs/); see [the layout and compatibility guide](docs/project_layout.md).

## Supported environment

**Acquired pixels are immutable.** Acquisition saves SDK-returned values unchanged.
Requested plots/statistics are separate derived outputs, never replacements for
raw measurements. See [the raw-data policy](docs/raw_data_integrity_policy.md).

Use 64-bit Python 3.12 for the laboratory installation. The Excelitas `pco`
package currently declares support through Python 3.12; Python 3.13+ must not be
used for physical-camera operation until Excelitas supports it and the lab has
completed a benchtop validation.

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Launch the GUI with `.venv\Scripts\hhg-camera.exe` (see
[Windows launchers](#windows-launchers)), `run_camera_gui.vbs`,
`run_camera_gui.bat`, or
`.\.venv\Scripts\python.exe -m hhg_control.ui.camera_gui`. An unqualified
`python` can import a different checkout if another copy is installed.
The GUI starts disconnected. GO connects the pco.edge and the TC motor and starts
live view; RUNNING is a status indicator and only STOP ends live view. After
STOP, **Disconnect** releases the camera and the TC motor without closing the
window, for example to use LabVIEW, CamWare or the TC motor window.
The camera keeps its shutter mode when the program closes. Before connecting,
the mode box shows the mode it was left in; connecting reads the real one.
The mode selector offers Rolling Shutter and true Global Shutter on the
pco.edge 5.5 USB. Changing the physical sensor mode reboots the camera; verify
the selected mode on the camera before an experiment. Global Reset is a distinct
legacy API mode and is not the GUI's Global Shutter selection.
The bright color bar touches the image, and its adjacent endpoint numbers are editable: click the top
number for maximum ADU or the bottom number for minimum ADU, then press Enter.
The colors are those of the LabVIEW camera picture: blue at the minimum, green halfway, red at the maximum.
The scale opens at 90 to 65535 ADU.

Open **Diagnostics…** for automatic
[camera-delay characterization](docs/camera_delay_characterization.md). Choose one
harmonic rectangle; the tool acquires two delay ranges and opens a Python graph
of average intensity with sample-STDEV error bars.

### Windows launchers

Installing the checkout creates three windowless programs in `.venv\Scripts`:
`hhg-camera.exe`, `hhg-tc-motor.exe` and `hhg-analysis.exe`. To pin one, right-click
it and choose **Show more options → Send to → Desktop (create shortcut)**, or
**Pin to Start**; the shortcut works from any start folder, and camera data
still defaults to this checkout's `data` folder. If a program stops on an
unexpected error, it shows the error with the path of a crash log in
`%LOCALAPPDATA%\HHGControl\crash_logs`, then closes as before.

They run the checkout this `.venv` was installed from, and start in that
checkout's folder, as the `.vbs`/`.bat` do. After pulling a change to
`pyproject.toml` (such as the one that made these windowless), refresh the
programs once from the checkout folder:
`.\.venv\Scripts\python.exe -m pip install -e . --no-deps`.

**Data acquisition.exe.** To get the camera GUI as `Data acquisition.exe` in
this folder (next to `run_camera_gui.vbs`), run once per PC after the command
above: `.\.venv\Scripts\python.exe scripts\create_data_acquisition_exe.py`.
It is a copy of `hhg-camera.exe` and does exactly what `run_camera_gui.vbs`
does. It contains this PC's `.venv` path, so it is not in git; run the script
again if `.venv` is recreated or moved.

`run_camera_gui.vbs` also opens this checkout without a Command Prompt window,
but Windows is removing VBScript. Keep `run_camera_gui.bat` for
troubleshooting: it leaves a console open when startup fails.

## HHG analysis

Double-click `.venv\Scripts\hhg-analysis.exe` or `run_hhg_analysis.vbs` (or
`.bat`) to open ShowScanGUI. If it silently fails to open on a new PC, check
the PowerShell execution policy (see the
[feature guide](src/HHG%20analysis/docs/feature_guide.md)). The camera
GUI's **Fundamental Analysis** button opens the same analyzer. The
self-contained feature lives in [`src/HHG analysis`](src/HHG%20analysis/).

- Choose a workflow for saved scans, covariance, harmonic windows or intensity
  g² in the [offline analysis overview](docs/analysis.md).
- See the current baseline, open scientific questions and parallel work
  assignments in the [analysis agent handoff](docs/analysis_agent_handoff.md).
- The [feature guide](src/HHG%20analysis/docs/feature_guide.md) and the durable
  [inactive-feature checklist](src/HHG%20analysis/INACTIVE_FEATURES.txt) list
  every active and inactive analysis feature.

## TC motor

Launch `.venv\Scripts\hhg-tc-motor.exe` or
[run_TC_motor.vbs](src/hhg_control/tc_motor/run_TC_motor.vbs) for the
independent Newport LTA-HS/SMC100 interface. It starts disconnected.

- [Operator guide](src/hhg_control/tc_motor/docs/motor_smc100.md) covers lab setup,
  serial checks, STOP and physical acceptance.
- [Development handoff](src/hhg_control/tc_motor/docs/motor_development_handoff.md)
  defines the parallel workstreams for the open COM21 fault.
- [Serial evidence](src/hhg_control/tc_motor/docs/motor_serial_evidence.md) records
  the reproduced corruption, exact reply bytes and diagnostic history.

## Validation

Run offline tests before each lab deployment:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Pytest keeps its cache and temporary files under `data/test_artifacts/pytest/`.
The `legacy/` subfolder preserves earlier temporary test directories moved out
of the project root; it is separate from saved scans and benchmark data.

The physical driver, readout-mode switching, timing, trigger behavior, and ROI
must additionally be verified on the benchtop with conservative settings before
automated scans. Offline tests are not hardware acceptance.
Run those checks from the camera window's Tests dialog. The earlier lab
acceptance notebook and its trial scripts are retired; their plans are kept for
reference in `docs/legacy/retired-acceptance-notebook-2026-12-20/`.

## Data

Scan steps are written as versioned HDF5 files with raw `uint16` images ordered
as `[frame, y, x]`, acquisition settings, ROI, and per-frame metadata. Files are
first written with a `.partial` suffix and renamed only after successful close.
Incomplete `.partial` files should be retained for diagnosis, not analyzed as
completed measurements.
The GUI activity log reports each scan's active measurement duration after all
steps are saved. A stopped scan reports elapsed active time, and a resumed scan
adds subsequent active time without counting the pause.
If live view was running when a measurement starts, the GUI pauses its camera
reader for the scan and restarts live view after a successful measurement. The
measurement display samples already acquired frames through a single pending
preview slot. It starts at up to 10 refreshes/s and slows when painting costs
more than roughly 10% of GUI time; acquisition never waits for the display.
Only display offers can be skipped. Pixel copies, scaling and painting operate
on separate display arrays. The final saved frame is displayed after the run.
STOP, scan errors, and window close do not restart live acquisition; GO can
start it manually afterward. Physical save-rate impact still needs validation
on the acquisition PC because display and saving share CPU/memory resources.

The current camera-file layout and MATLAB reading notes are documented in
[docs/hdf5_camera_schema.md](docs/hdf5_camera_schema.md). The implementation uses
bounded frame batches, per-frame HDF5 chunks, and a separate file per
scan step; changing to a different HDF5 hierarchy would require a reader
migration and a new schema version.

New scans use uncompressed HDF5 and a bounded writer queue so saving can overlap
continuous camera acquisition. The camera stops with a `.partial` file if the
queue fills or frame integrity fails. Gzip remains available for slower scans. The X/Y fields are
absolute sensor coordinates (zero-based, upper endpoint excluded). Measurement
start automatically applies and verifies those bounds; no Show ROI click is
needed after editing. Invalid hardware bounds, failed readback, or insufficient
storage still prevent acquisition.
**Take Measurement** moves the TC motor to Start at once, from wherever it is, then
to every step, and records there (Start and End are positions in mm between 0 and
40). Pressing GO sets Start to where the motor is, unless you already changed Start or
End. For a single position, use 1 step. It asks only when the motor cannot do the scan
(not connected, or outside that range); you can then record without moving, with
Start/Step only as labels.
**Show ROI** only zooms the display to the entered bounds. **Full Sensor** only
shows the full sensor coordinates and preserves the X/Y acquisition fields.
Both view buttons work during measurement without changing its frozen ROI.
Live view uses full sensor readout, so zooming out after a measurement can show
the surroundings again. A measurement only contains its configured sensor ROI;
zooming out during that measurement does not acquire pixels outside it.
The Global Shutter setting is the camera's true global exposure mode, with a
100 ms maximum exposure; the GUI reads the current sensor mode on connection.

## Offline storage stress test

Run the synthetic storage benchmark **on the acquisition PC**, with the output
directory on the drive intended for real scans. It never connects to the camera.
This example writes 1,000 full-resolution frames (about 11.1 GB raw) per case,
one case at a time. It retains clearly labelled BENCHMARK_ONLY files under
benchmark_runs, including a JSON report and a README explaining manual deletion.
Check available space first; the script also refuses to start if its minimum
free-space check fails.

```powershell
.\.venv\Scripts\python.exe -m scripts.stress_camera_storage --output-dir D:\camera_benchmark --frames 1000
```

Start with `--frames 20` to check the setup. The default `--pattern noise`
uses hard-to-compress 16-bit data; repeat with `--pattern low_entropy` to see
how compression changes the result. `--width`, `--height`, and `--batch-size`
can model an ROI or another batch size. The report includes wall time, process
CPU time, bytes written, file count, and effective raw MB/s for six cases:

- `discard`: replay the same frame batches without writing; measures loop and
  synthetic-source overhead.
- `application`: call `CameraScanManager.acquire_and_save_step`, including its
  current uncompressed HDF5 writer, metadata, close, and rename.
- `hdf5_gzip`: write the same chunks with the earlier application's gzip level
  and shuffle settings, without scan metadata or final rename.
- `hdf5_plain`: write the same batches to uncompressed HDF5; isolates much of
  the compression cost compared with `hdf5_gzip`.
- `raw_single` and `raw_per_frame`: compare one binary file with a file per frame
  to measure the file-creation concern on this drive.

Compare sustained raw MB/s with the experiment's required rate. At full sensor
size, one frame is 11.06 MB, so 20 frames/s requires 221 MB/s before format
overhead. If `raw_per_frame` is slower than `raw_single`, per-file overhead is
real on that PC, but it does not explain the current application path because
the application writes one file per scan step. Compare `hdf5_gzip` with
`hdf5_plain` to estimate compression cost; compare `application` with
`hdf5_plain` to investigate queue, metadata, and file-finalization work.
High process CPU time relative to wall time suggests CPU work; low CPU time
suggests waiting on storage or the OS. Windows write caching can make short
runs look faster than sustained disk writes, so use enough frames to exceed RAM
cache and compare repeated runs. The replay source reuses a prepared batch and
does not model USB transfer, SDK buffers, triggers, exposure, or the GUI.

## Paced capture check

The paced benchmark sends prepared frames through the production scan manager
and HDF5 writer at a requested rate. It verifies the saved frame IDs and a
marker in every image, times close/rename and `fsync`, and retains its labelled data
file unless `--keep-data` is specified. It leaves a small JSON report in the
selected output directory. Run it on the scan drive, one case at a time:

```powershell
.\.venv\Scripts\python.exe -m scripts.benchmark_capture_pipeline --output-dir data\test_data --frames 10000 --width 2560 --height 56 --fps 1000
```

`pipeline_fps` includes the paced frame supply and HDF5 finalization;
`durable_fps` also includes an explicit file `fsync`. Both can benefit from
Windows or drive caching. A passing result establishes that this synthetic
software path kept up on this PC for this duration and ROI. It does not establish
the physical camera rate, USB transfer capacity, SDK FIFO behavior, or laser
synchronization. The benchmark produces frames in batches, so a physical SDK
that delivers frames individually can add per-frame costs.

For a saved physical-camera scan, inspect frame numbering and host read timing:

```powershell
.\.venv\Scripts\python.exe -m scripts.inspect_scan_timing path\to\scan_step.h5
```

The host read rate is measured after SDK image retrieval. It is not a sensor
exposure rate or a laser-shot timestamp. To establish one frame per laser shot,
also verify the camera's external-trigger configuration and hardware trigger
counts/timestamps on the benchtop. Test the intended ROI and exposure over a
long enough run to expose FIFO overflow, dropped frame IDs, and sustained
storage limits before relying on unattended acquisition.
