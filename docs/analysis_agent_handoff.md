# HHG analysis agent handoff

Reviewed 2026-11-29. Scope is offline analysis of saved HHG/BSV measurements in
LabSoftware. For launch and estimator choices, start at the
[analysis overview](analysis.md).

## Establish the baseline

1. Read [AGENTS.md](../AGENTS.md) and the [raw-data policy](raw_data_integrity_policy.md).
   Run `git status --short --branch`, `git rev-parse HEAD` and
   `git diff --name-status`. Record the tree and input provenance for each result.
2. At review time the checked-out branch was `codex/smc100-motor-control` at
   [`424b1c8`](https://github.com/OmerPasternak/LabSoftware/commit/424b1c8f588e0b922ccd1b9ff0234e7ae02ed815),
   matching the local `origin/codex/smc100-motor-control` tracking ref.
   The checkout also had tracked and untracked fixes, including MATLAB export
   provenance, stable axis Pearson and stricter Python HDF5 pairing. A clean
   clone of that SHA lacks those working-tree edits.
3. The November 10 F01–F43 checkpoint at `6089135` is published on
   [`optimized`](https://github.com/OmerPasternak/LabSoftware/tree/optimized).
   It also contains acquisition and motor changes. Compare its analysis paths
   against the assigned baseline before porting fixes and keep the required
   helpers, tests and package metadata together. Use isolated worktrees on an
   agreed baseline and preserve the live checkout's existing edits.
4. The November 4 [validation report](../src/HHG%20analysis/docs/validation_report.md)
   and the November 10 review counts are historical. On November 29 the ten
   focused test files below passed all 65 tests on the working tree, including
   MATLAB R2026b. The restricted runner hit `WinError 5` during pytest temp
   setup. The successful rerun used normal filesystem access, a fresh
   `--basetemp` and the cache plugin disabled. This covers the tested local tree.
   Use saved data or synthetic fixtures and keep analysis products at separate
   paths. Preserve the original MATLAB archive and source-file hashes.

## Parallel work

Assign one owner per lane. Start the fixture, Fourier and Python investigations
in parallel once the baseline is recorded. The integrator owns shared reader
changes and lands baseline regressions before method or performance changes.

| Priority and lane | Start here | First output and acceptance |
| --- | --- | --- |
| P0 · Integration and file contracts | [Python HDF5 reader](../src/hhg_control/camera/analysis/hdf5_io.py), [MATLAB HDF5 loader](../src/HHG%20analysis/matlab/hhg_analysis_load_hdf5.m), [loader tests](../tests/test_hhg_analysis_matlab.py) | Inventory which November 10 analysis fixes are in the baseline. Reproduce missing fixes before porting. Exercise completed, partial, count-mismatched, mixed-run, duplicate-step, ROI and trigger mismatch cases through the supported entry points. Check that failed MATLAB loads and exports preserve prior state and that source hashes match. Coordinate with the other lanes before editing shared readers. |
| P0 · Measurement parity and reference set | [HDF5 schema](hdf5_camera_schema.md), [ShowScanGUI guide](../src/HHG%20analysis/docs/feature_guide.md), [source manifest](../src/HHG%20analysis/matlab/source_manifest.json) | Assemble the fixture manifest below and calculate independent oracles on synthetic inputs immediately. With approved representative files, compare Python and MATLAB only after matching the same frames, coordinate origin, binning, spatial reduction and corrections. Review axes, masks, calibration and expected plots with the lab. Record tolerances before interpreting differences. |
| P1 · TC Fourier and calibration | [Inactive checklist](../src/HHG%20analysis/INACTIVE_FEATURES.txt), [original TC script](../src/HHG%20analysis/matlab/reference/TConlyAnalysisFromGUIdata.m), [active pixel FFT](../src/HHG%20analysis/matlab/hhg_analysis_pixel_fft.m) | On the original lab MATLAB setup, run `which fftPerCell -all` and `which wAxis_fromLocs -all`. If found, record the exact file, version and provenance and check permission to share it. Compare explicit even/odd sample counts, DC handling, axis ordering and frequency grid against an independent calculation. Use an out-of-phase two-pixel fixture to distinguish summing before FFT from averaging pixel magnitudes. Keep IA-001/002/005 inactive pending original evidence or a user-approved scientific definition. Check the direct grating presets with the licensed toolboxes and an agreed calibration fixture. |
| P1 · Python g² reporting and uncertainty | [Saved-step CLI](../scripts/analyze_saved_scan_g2.py), [harmonic estimator](../src/hhg_control/camera/analysis/harmonic_statistics.py), [estimator tests](../tests/test_harmonic_statistics.py) | Fix the reproduced dark-center CLI failure below while preserving the ADU estimator contract. For the SI fit, prototype uncertainty on synthetic shot stacks with known intercepts. Resample whole shots or time blocks independently within ON/OFF/BG, preserve spatial correlations and account for failed fits and pixel-selection sensitivity. Validate interval coverage on simulated correlations before applying it to measurements. |
| P2 · Scale and interaction | [MATLAB reductions](../src/HHG%20analysis/matlab/hhg_analysis_reduce.m), [Python spectral analysis](../src/hhg_control/camera/analysis/spectral.py) | Profile representative dimensions and frame counts first. Record peak memory, read count, elapsed time and cancellation behavior. Preserve numerical results and frame counts across batch sizes. Prioritize bounded memory and progress for full export, PCA and Fourier. Use the same benchmark before and after any change. |

### Measurement fixture manifest

Ask the lab for one approved, small completed HDF5 step with repeats, one
multi-step TC set with verified mechanical positions, and a matched
BSV ON/coherent-only/no-XUV triplet. Include the mask or reviewed harmonic
map, the odd-order anchor, and a verified `xW` calibration when available.
For legacy parity, include one original binary input and its expected crop,
orientation and background settings. These can be separate fixture sets.

Record hashes, shot counts, ordered step indices, run and camera IDs, exposure,
trigger, ROI, gain/alignment when known, calibration identity and units, and
the expected reduction and estimator. Use approved out-of-repo storage for
measurement originals and identify artifacts by hash in shared reports.
Synthetic fixtures can establish orientation, numerical parity, rejection
paths and batch invariance while lab fixtures are pending.

### Saved g² CLI reproduction

Run the saved g² CLI against the checkout source with `--data-dir` pointing
to a folder containing one completed `HHG_Scan_step_000.h5`. Use four
`uint16` frames of shape `[2,8]` filled with 100 ADU except at array row 0,
column 1, where the values are `[200,201,199,200]`. With the default 100 ADU
subtraction, the image midpoint `(x=4,y=1)` has undefined g². The CLI exits
with `TypeError: unsupported format string passed to NoneType.__format__`
while reporting that midpoint as the beam center. The regression should
confirm a successful report and export with an explicit undefined midpoint
statistic. Review the separate 5% proximity-to-unity message, which currently
labels the observed ADU ratio as a physical consistency pass.

## Reproduce and integrate

Run the focused checks from the repository root. Include the last test file
when the November 10 regression patch is present.

```powershell
$env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + $env:Path
Get-Command matlab -All
.\.venv\Scripts\python.exe -m pytest -q tests/test_analysis.py tests/test_correlation.py tests/test_spectral_analysis.py tests/test_harmonic_statistics.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_fundamental_analysis_gui.py tests/test_hhg_analysis_integration.py tests/test_hhg_analysis_hidden_launch.py tests/test_hhg_analysis_matlab.py tests/test_matlab_axis_g2.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_handoff_regressions.py
```

Default pytest runs share a configured temporary directory within each checkout.
Use separate worktrees or a unique `--basetemp` for concurrent runs. On Windows,
record filesystem errors such as `WinError 5` as environment failures and
retry with normal filesystem access before diagnosing product behavior. A
temporary-path override is diagnostic only. Record MATLAB version, toolbox
availability, skips and the [CI workflow](../.github/workflows/tests.yml)
coverage for the integrated change.

For script reproductions, set the source path as shown in the
[analysis overview](analysis.md). On this checkout, the installed wheel's
`compute_g2_from_scan` lacks the working-tree `run_id` parameter. Running the
changed script against that wheel fails before processing any frames. Record
the module origin when comparing script results with pytest or wheel results.

Each lane returns the baseline SHA, files touched, reproduction command, expected
and observed numbers, tests run, and outstanding data or scientific decisions.
The integrator reviews shared contracts, runs focused tests on the combined
state and checks both ShowScanGUI entry points. Exercise the installed wheel
outside the checkout when launcher or packaged resources change. Run the full
offline suite on the intended code state before an authorized push. Report
synthetic, representative-data and hardware evidence individually.
