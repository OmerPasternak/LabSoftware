# Offline HHG data analysis

Use completed saved data for these workflows. For schema 2.0,
`/images[frame,y,x]` holds raw `uint16` pixels, with x along the dispersed
spectrum. MATLAB ShowScanGUI exports `data[x,y,sample]` to the workspace.
Use the recorded ROI to relate crop-local coordinates to sensor coordinates.
See the [HDF5 schema](hdf5_camera_schema.md) and [raw-data policy](raw_data_integrity_policy.md).

For Python scripts, open PowerShell at the repository root and use the
checkout's interpreter and source tree.

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
.\.venv\Scripts\python.exe scripts/analyze_spectral_covariance.py --help
```

This matters when the virtual environment contains an older wheel. Check the
import origin with `python -c "import hhg_control; print(hhg_control.__file__)"`
using the same interpreter.

| Goal | Entry point | Result |
| --- | --- | --- |
| Browse scans, select an ROI, run the original workspace scripts or use the analysis menus | `Data Analysis.exe`, `run_hhg_analysis.vbs` or the camera GUI's **Data Analysis** button | A normal MATLAB window opens (R2025a when installed) with the Data Analysis window (ShowScanGUI); run the scripts from it. See the [feature guide](../src/HHG%20analysis/docs/feature_guide.md) for inputs, exports, calibration and Fourier conventions. |
| Compute a detector-x Pearson matrix from repeats | [`scripts/analyze_spectral_covariance.py`](../scripts/analyze_spectral_covariance.py) | Dimensionless Pearson r of y-summed spectra. The Python covariance API yields ADU² of those sums. The ShowScanGUI covariance menu uses y means and sample normalization. |
| Mark detector-x harmonic windows and estimate SI-corrected per-harmonic light g² | [`scripts/mark_harmonic_limits.py`](../scripts/mark_harmonic_limits.py) and [`scripts/analyze_harmonic_g2.py`](../scripts/analyze_harmonic_g2.py) | Reviewed harmonic map and fits from matched ON, coherent-only and no-XUV shot stacks. See the [spectral and harmonic guide](spectral_covariance_and_harmonic_ranges.md) for commands and assumptions. |
| Compute raw per-pixel and x-axis intensity g² in MATLAB | [`scripts/analyze_camera_axis_g2.m`](../scripts/analyze_camera_axis_g2.m) | Run the script with `inputFolder` set to a compatible step folder. It defaults to the repository `data` folder. Outputs include `g2Pixel(x,y)`, `g2X`, `pearsonMatrix` and the analyzed file list. `yRange` uses one-based inclusive rows and `binWidth` defaults to 1. |
| Check that the new software matches LabVIEW, for plain HHG and TC scans | `run_parity_check.bat` (a window with four boxes: dark, HHG, TC dark, TC scan) or [`scripts/compare_labview_and_new_software.py`](../scripts/compare_labview_and_new_software.py) | One report folder per part (`report.html`: raw look side by side, then the checks; `raw_look.h5`; `results.json`). Measurements: `PARITY_CHECK_MEASUREMENTS.txt`; procedure: [final verification](software_parity_verification.md). |
| Compute a pixel intensity g² map in Python | [`scripts/analyze_saved_scan_g2.py`](../scripts/analyze_saved_scan_g2.py) | Derived zero-lag ADU moment ratio. By default this CLI subtracts a scalar 100 ADU pedestal and clips the derived intensities at zero. Check the options and recorded scan metadata before comparing with raw MATLAB g². |

ShowScanGUI frame mode uses individual repeats. Its two-color scan loader
averages repeats within each metadata-ordered step. Keep those observation
units explicit when comparing covariance, Pearson, g² or Fourier results.
ShowScanGUI's `.msk` rectangles use one-based, bottom-origin display
coordinates. Python harmonic JSON stores zero-based, half-open x windows
relative to the saved image. Python Pearson output stores sensor x indices
when the saved ROI is available.

The MATLAB axis script checks frame dimensions, exposure, ROI and step metadata
before combining files. It reads in bounded batches and sums y within each
frame for the x-axis products. Set an explicit existing `inputFolder` to avoid
the script's fallback to the repository `data` folder after a path warning.
Check `backgroundADU` in your workspace. It defaults to zero and an explicitly
set positive value applies subtraction and clipping to the derived calculation.

Fixed-offset intensity moments and MCP-calibrated SI fits answer different
questions. Report the estimator, correction, sample mode and input identities
with every result. Interpret the output using the detector response and the
assumptions in the spectral and harmonic guide.

For development, start at the [agent handoff](analysis_agent_handoff.md).
The [inactive-feature checklist](../src/HHG%20analysis/INACTIVE_FEATURES.txt)
tracks missing scientific definitions and dependencies. The
[historical validation report](../src/HHG%20analysis/docs/validation_report.md)
records synthetic and package checks.
