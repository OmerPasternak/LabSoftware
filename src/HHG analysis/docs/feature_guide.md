# ShowScanGUI analysis

Double-click `run_hhg_analysis.vbs` at the repository root or in this feature
folder, or press **Fundamental Analysis** in the camera GUI. Both open
ShowScanGUI directly. MATLAB runs as a dedicated Windows COM server with
`Visible=0`, and analysis figures use standalone windows. The helper
`launch_matlab_hidden.ps1` (Windows PowerShell, started without a window) uses
the existing MATLAB COM registration for the dedicated session; it no longer
needs VBScript, which Windows is removing.

**Known risk: PowerShell execution policy.** The helper is started with
`-ExecutionPolicy Bypass`, which works while no policy is enforced by Group
Policy (checked on the development PC, 2026-12-09). If IT ever enforces one
(`MachinePolicy` or `UserPolicy`), Windows refuses to run the helper and
ShowScanGUI simply does not open: no window, no message, no new MATLAB
process, and no new log in `%LOCALAPPDATA%\pythonw\analysis_logs`
(`%LOCALAPPDATA%\python\analysis_logs` when started from a `.bat`). To check
a PC, run `Get-ExecutionPolicy -List` in PowerShell: both `MachinePolicy` and
`UserPolicy` must be `Undefined`. If they are not, ask IT to allow
`launch_matlab_hidden.ps1`; the old `.vbs` helper is in the git history
(commit `9657797`) as a stopgap while VBScript still exists.

For Python saved-data tools, see the
[offline analysis overview](../../../docs/analysis.md).

Use the original Load Scan ..., Load Image ..., Load Two Color Scan ...,
and Export data to workspace controls. Current HDF5 input is adapted internally.
Load Image selects one recorded frame; Load Scan retains repetitions; Load
Two Color Scan uses metadata-ordered step means. Trace plots update on load
and ROI selection as in the original viewer.

Export data to workspace publishes the full [x,y,sample] data array, delay,
filename, ROI variables when selected, and the single-image lineout. Reads
are batched, but normal MATLAB workspace arrays require enough RAM; export
fails clearly rather than substituting a source reference for data.

The Analysis scripts menu opens active editable copies of
CovarianceFromGUIdata.m and TConlyAnalysisFromGUIdata.m. Run sections and
functions in the same MATLAB workspace as in the original lab workflow.
The MATLAB workspace menu opens the desktop only on explicit request.
The supplied originals remain unchanged in matlab/reference. Calibration and
FFT sections depending on missing helpers remain documented in
INACTIVE_FEATURES.txt; making scripts active does not invent those helpers.

## Active functions

| Supplied functionality | Integrated location / behavior |
| --- | --- |
| TXT + BIN scan loading, numerically sorted delays | Legacy binary inputs submenu; original big-endian uint32-to-uint16 reader |
| PIC + TXT single image | Legacy binary inputs submenu |
| TCS + BIN two-color scan | Legacy binary inputs submenu; original 14-character filename suffix convention |
| Current camera HDF5 | Primary input; schema 2.0, complete/count/axis/metadata checks; bounded hyperslab reads, no raw-stack loading |
| Current multi-step HDF5 scan | Explicit menu; sorted by metadata step index, matched run/camera/exposure/ROI; one derived mean of all repetitions per step |
| Frame navigation / current delay | Original main slider and labels; HDF5 is explicitly labeled as frame index |
| Linear / logarithmic image and spectrum | Original radio controls, color limits and `log10(value + 0.1)` image convention |
| Full image / spatially integrated spectrum / intensity vs delay | Original axes; original image orientation retained |
| ROI selection, clearing, preview, integrated trace and counts | Original controls; bounded selection and consistent `width*height` pixels |
| Zoom and data cursor | Original controls |
| Figure PNG | Original PNG button; current MATLAB `exportapp` replaces unsupported legacy `print` |
| Workspace / disk exports | Full original data/delay/filename/ROI contract in workspace; separate batched MAT export also available; original legacy workspace exporter retained |
| Use / discard background | Original method for every input: each load subtracts 0.95 × the workspace variable `bg` (if present and non-zero) from the loaded copy and sets negatives to 0. Use background copies the shown image into `bg`; Discard sets `bg = 0`. Both affect the next load only. TC coherent-only subtraction uses its own frozen reference. |
| Harmonic masks, yields, delay traces | Original `.msk` controls and CSV export; mask `[H,x,y,width,height]`, bottom-origin, one-based |
| Harmonic pixel arrays / prefixes / stored masks | Original exports; fractional harmonic variable names are made valid consistently |
| Full-image, user ROI, fixed relevant ROI, harmonic-mask per-pixel Fourier | Recreated per-pixel views from original exported data; explicit method below |
| Binning before pixel Fourier | Original even-or-one bin rule, vectorized block sums, remainder cropping and uint16 saturation; not applied to raw files |
| DC mean image | Menu; source logarithmic colors, limits 90–200 |
| Spectral Pearson / covariance / calibrated correlation | Menu; selected spatial **mean**, centered sample covariance `N-1`, source display conventions |
| Repeat heatmap, flipped Pearson, spectrum overlays and harmonic guides | Menu; source limits, flips, red overlays and guide styles |
| Covariance diagonal / Pearson slice | Menu; configurable row, source default 400 where in range |
| Pixel variance / spectral variance | Menu; source single precision for pixel variance, sample normalization |
| Legacy “space cov” block | Menu; preserved actual calculation, which averages spatially and correlates a **spectral subset**, despite its heading |
| Spatial / spectral PCA | Menu; source observations/reductions, weighted components, unweighted spatial components and explained fractions |
| TC delay map and coherent-only subtraction | Menu; source empirical 1600 nm calibration, explicit step and reference choice |
| Three complete grating-fit variants | One menu with distinct source presets; original model, initial values, bounds and MATLAB fitting functions |
| Saved harmonic-axis reuse | Import a monotonic, finite `xW` vector from MAT, with source provenance |
| Normalization utilities | Active original `normalizeData` and `normalizeDataWRT`; original constant-input NaN behavior retained |
| Source scripts / original sections | Review original scripts menu; all originals archived with checksums |
| Derived results and settings | Export result + settings to a new MAT file; existing files are not overwritten |

Inactive and dependency-limited features have their own durable checklist in
[`INACTIVE_FEATURES.txt`](../INACTIVE_FEATURES.txt). Buttons with empty original
callbacks remain visible and disabled. Unknown scientific behavior is not
silently inferred.

## Methods and appearance

The source MATLAB covariance script computes statistics on the **spatial mean**
in each frame. Spatial ranges are one-based inclusive raw-array rows, as in
`dataNow(spacePix,:,:)`. They are not the bottom-origin displayed ROI coordinates.
The former Python covariance API spatially sums pixels. For `m` spatial pixels,
its covariance is `m²` times mean-based covariance; Pearson is unchanged by that
constant factor. Do not compare differently reduced covariance amplitudes.

Single-step **frame mode** treats repeats as statistical observations, never
as physical delay samples. Explicit **step-means mode** keeps scan steps
separate and computes a derived image from all repetitions in each step;
statistics then describe those step means. Source frame counts and sample mode
are saved. A physical TC axis requires explicit confirmation of mechanical mm.
No timestamps, filenames or frame indices substitute for verified setpoints.

The prominent load buttons open current HDF5 data. Legacy loaders remain in
their compatibility submenu. The original GUIDE `.fig` is used directly,
including its saved colormap and axes. Script figures retain their separate
MATLAB session-default palette. Plots retain their original `imagesc`/`pcolor`, `hold on`,
flips, linear/log settings and shading. `pcolor` flat intentionally omits its
last row/column of cells, matching the source; it does not remove stored pixels.
Default script limits remain 90–200 for DC, 90–130 for repeats, -1–1 for Pearson,
0–20 for pixel variance and 0–2500 for the TC map. The repeat zoom 1200–1600 is
used only when that many repeats exist. Harmonic display limits are configurable.
The complete GUIDE canvas scales to fit the screen and remains resizable;
short labels and filename tooltips keep controls usable on smaller displays.

The Devon RGB table is bundled with its upstream MIT license and citation in
`matlab/colourmaps/`. The supplied lab helper version was unavailable; the
bundle records its source. It is available without installing `crameri`.

PCA uses MATLAB `pca` when installed. Otherwise, base MATLAB centered SVD
produces the same sample-covariance eigensystem for finite observations, with
`latent = singular_value²/(N-1)`. Scores, coefficients and the method are saved.
Repeated or zero eigenvalues can have different equally valid basis vectors.
No frames are omitted to make PCA succeed.

The recreated per-pixel Fourier view explicitly computes
`abs(fft(double(data),[],3))` and displays bins `0:floor(N/2)`, at `k/(N*abs(dt))`.
It applies no window, DC removal, padding, normalization, amplitude doubling,
resampling or integration. It shows a chosen pixel's trace and transform, plus
the image at a chosen Fourier bin. These are documented replacements for a
deducible purpose, not claims about the absent original helpers' conventions.
Unknown integrated Fourier aggregation remains inactive by user decision.

The TC map retains the source calibration
`delay_fs = (1:N) * step_mm/(0.001*5.8*4) * 2.67`.
Supported historical steps are 0.001, 0.002, 0.003, 0.005, 0.010 and 0.050 mm.
It requires verified uniformly spaced mechanical positions. HDF5 shot indices
never become TC positions automatically. To attach a verified axis explicitly,
call `hhg_analysis_set_tc_axis(fig, delay_mm)` in MATLAB. Coherent-only subtraction
retains source MATLAB arithmetic; uint16 inputs saturate at zero. It does not
reinterpret this as signed floating-point subtraction.

## Safety, stability and performance

The supplied originals live in `matlab/reference/` with a SHA-256 manifest.
Startup adds `matlab/` and `matlab/active/` to the MATLAB path. The latter
contains the selected scripts and active GUIDE analyzer.

Legacy loaders deliberately retain the source analysis behavior: big-endian
uint32 reading into uint16, first-pixel replacement in scans, a fixed crop for
1392×1040 data, and optional `0.95*bg` subtraction with uint16 saturation. These
are **derived legacy analysis operations**. Startup prints that behavior.
HDF5 import reads raw values unless a workspace `bg` exists; then it applies
the same `0.95*bg` subtraction to the loaded copy. Raw uint16 frames saturate at
0 exactly as the original; step means stay double, with negatives set to 0. A
`bg` whose size differs from the data stops the load with a message. The files
on disk are never changed. Check the recorded processing settings when comparing
corrected exports across sample modes.

Current HDF5 inputs remain on disk. The viewer reads one selected frame, and
trace calculation is explicit so opening a large recording does not scan its
entire stack. Reductions use up to eight raw frames / about 32 MiB per read.
Spatial means are vectorized, and covariance uses 256-spectrum matrix products
and parallel/Welford merges independently of the smaller disk-read batches.
Reusable reduced spectra, covariance and image
moments are cached rather than raw stacks. DC/variance and non-covariance views
avoid computing an unnecessary covariance matrix. Pixel variance uses stable
batched moments returned as single precision; rounding can differ slightly
from a whole-stack `var(single(...))` call.

Reduced-spectrum/PCA/Fourier workspaces have explicit limits (256 MiB for
retained spectra and up to 1 GiB for larger numerical workspaces). No frames are
silently discarded. The legacy binary loader remains an in-memory compatibility
path. MATLAB runs in its own process so computation cannot block the camera GUI.

New data invalidate cached axes, analysis ranges, TC-axis confirmation and
the last result. A deliberately captured TC reference stays frozen, and its
shape is checked before use. Pixel selections are bounded; slider limits work
for a one-frame file. The original ROI off-by-one discrepancy between preview
and export is corrected so both use the exported width/height convention.

## Duplicate selection

`ShowScanGUI.m/.fig` is the reference explicitly selected by the user. The
edited GUIDE version changes radio controls and slider steps but adds no
numerical feature. `ShowScanGUI_App_1` contains converted source but refers to
radiobutton properties absent from its component declarations; the remaining
App Designer files are migration placeholders or incomplete containers.

`wAxis_Calibration.m` is the general parameterized helper-based function;
its `.txt` is byte-identical. The conflicted copy has fewer arguments but
contains a complete FWHM/direct-fit variant, so that behavior is retained as
its own preset. The old unsmoothed and newer smoothed calibration scripts
remain distinct presets instead of being discarded as filename duplicates.

## Validation and development

See the [historical validation report](validation_report.md) for the synthetic
checks and the [agent handoff](../../../docs/analysis_agent_handoff.md) for the
current baseline, measurement fixtures and open work.
