# Inspect saved camera scans

The current camera scan format is HDF5 schema 2.0. Each completed `.h5` file
contains one scan step. Raw image frames have shape `[frame, y, x]` and units
of camera counts (ADU).

From the repository root, run:

```powershell
python -m scripts.inspect_camera_scan data --csv scan_summary.csv --mean-dir mean_frames
```

The input can also be a single completed `.h5` file. The script checks the
schema and completion markers, then prints the frame count, image size, and
mean intensity for each step. It reads frames in small batches. `.h5.partial`
files are skipped because they represent interrupted acquisitions.

The optional CSV contains one row per scan step, including its setpoint,
exposure in seconds, frame count, and mean intensity in ADU. The optional
`.npy` files contain 2D `float64` mean frames in `[y, x]` order and ADU units:

```python
import numpy as np

mean_frame = np.load("mean_frames/example_mean.npy")
print(mean_frame.shape, mean_frame[100, 100])
```

To inspect one frame's JSON metadata, including its timestamp source:

```python
from pathlib import Path
from scripts.inspect_camera_scan import read_frame_metadata

record = read_frame_metadata(Path("data/example.h5"), frame_index=0)
print(record)
```

Frame indices start at zero. Scan parameter units are currently embedded in
the parameter name; check that name before comparing setpoints across files.

## Host timing and MATLAB

For frame numbering and host read intervals, inspect a completed file:

```powershell
.\.venv\Scripts\python.exe -m scripts.inspect_scan_timing data/example.h5
```

Host read intervals describe delivery through the SDK. For camera exposure
cadence and electrical trigger acceptance, see [4H](external_trigger_validation.md).

In MATLAB, run [analyze_camera_axis_g2.m](../scripts/analyze_camera_axis_g2.m).
Set `inputFolder` to a folder of completed HDF5 files from one scan step.
An unset or stale folder falls back to the repository's `data` folder.
Check the resulting `filesAnalyzed` before interpreting the outputs. Use
`yRange = [first last]` for a band in local ROI pixels and `binWidth` to set
the number of x pixels per matrix bin. The default `binWidth = 1` uses
one pixel per bin.

The script reads in batches and leaves `g2Pixel(x,y)`, `g2X` and
`pearsonMatrix(x1,x2)` in the workspace. `g2Pixel` is the per-pixel second
intensity moment divided by the squared mean. The x statistics use
intensities summed over y in each frame. `g2X` uses the same moment ratio
for each x trace, and Pearson compares pairs of traces. These are zero-lag
ADU intensity statistics. See the [HDF5 schema](hdf5_camera_schema.md)
for dimension ordering and [spectral analysis](spectral_covariance_and_harmonic_ranges.md)
for additional derived methods.
