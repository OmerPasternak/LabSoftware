# Final verification: new software vs LabVIEW on plain HHG

This checks that the new acquisition software gives the same plain-HHG data as
the legacy LabVIEW program. The same light is recorded with both programs in
interleaved blocks, and a script compares them. Each difference is judged
against the block-to-block scatter of the source, with slow drift removed.

The script only reads the saved files. It never changes them.

## The idea in one paragraph

The camera can be driven by only one program at a time, so the two programs
never see the same laser shots. Laser and gas-jet drift are usually much larger
than any software effect. The two programs therefore alternate, LabVIEW, new,
new, LabVIEW, ... (an "ABBA" order). Each quantity is measured per block and
fitted as `value = a + b·(block order) + Δ·(new software)`. The drift term `b`
absorbs slow changes. `Δ` is the program difference, with a 95 % interval.

- **PASS:** the whole interval lies inside the tolerance agreed beforehand.
- **DIFFERENT:** the interval excludes zero and `Δ` exceeds the tolerance.
- **INCONCLUSIVE:** anything else: too few blocks, or too much scatter to decide.

Exact checks (image size, orientation, frame counts, missing frames) are PASS
or FAIL directly.

## A. Before the lab day

1. Agree on the tolerances (table below). Write any changes into a
   `tolerances.json` **before** measuring, so the data cannot steer them.
2. Find out what one LabVIEW `.bin` file holds. Open one dark `.bin` in MATLAB
   (`hhg_analysis_read_legacy_bin`) and look at the typical value:
   - about the dark level (around 100 ADU): one frame per file, so use
     `--labview-image single` (the default);
   - about N times that: a sum of N frames, so use `--labview-image sum:N`;
   - about the dark level, but with pixel noise about √N times smaller than
     in a single frame: a mean of N frames, so use `mean:N`.

   If unsure, ask whoever wrote the LabVIEW VI. The single-frame checks
   (missing or repeated frames, bit depth, saturation) only work for LabVIEW
   when its files hold single frames.
3. If the LabVIEW VI can set the camera's timestamp mode, set it to
   **binary**, as the new software does. Both programs' files then carry the
   camera's frame counter in row 0, columns 0–13. The script uses it to find
   missing, repeated or reordered frames.
4. Make one folder per program, for example `D:\parity\LabVIEW` and
   `D:\parity\New software`. Every block goes into its own subfolder of its
   program's folder. Put `dark` (or `bg`) in the name of every dark block;
   every other block counts as plain HHG. In the new software, set the
   storage folder to `D:\parity\New software` and type `dark` or `hhg` in
   **Header:**; each measurement then gets its own subfolder (`dark`,
   `dark_2`, `hhg`, ...). The printable list of blocks is
   `PARITY_CHECK_MEASUREMENTS.txt` in the repository root.
5. The script finds the recording order from the recording times: the start
   time in each `.h5` file, and the modification time of each LabVIEW image.
   Both programs run on the lab PC, so both come from the same clock. Copying
   the files keeps these times; re-saving or exporting them does not.

   If the folders cannot be laid out like this, write a manifest by hand
   instead (one row per block, in order):

   ```powershell
   .\.venv\Scripts\python.exe scripts\compare_labview_and_new_software.py --write-template D:\parity\manifest.csv
   ```

## B. Fix and record the settings (start of the lab day)

Fill this in for **both** programs. Every line must be the same.

| Setting | LabVIEW | New software |
| --- | --- | --- |
| Exposure time | | |
| ROI (x0, y0, x1, y1), same pixels | | |
| Pixel rate / readout mode | | |
| Trigger mode and source | | |
| Timestamp mode (binary) | | |
| Noise filter (off) | | |
| Sensor temperature at start | | |
| Frames per block | | |
| MCP voltage, phosphor, gas pressure, laser power | | |

The new software records most of these in every `.h5` file, and the report
lists them. LabVIEW's `.txt` header is printed in the report for comparison by
eye.

Only one program may hold the camera. **Close LabVIEW completely before
connecting the new software, and the reverse.** Do the switch the same way
every time and note how long it takes.

## C. The measurements

Use the same number of frames in every block. The suggested number is the one
used for real data (3000–5000 frames at 1 kHz). Save every block into its own
subfolder (part A, step 4) and note anything unusual, such as a laser hiccup,
on paper.

**Session 1, dark** (laser blocked, everything else as for HHG):

| Order | Program |
| --- | --- |
| 1 | LabVIEW |
| 2 | new |
| 3 | new |
| 4 | LabVIEW |

**Session 2, plain HHG** (standard conditions, no harmonic saturated):

| Order | Program |
| --- | --- |
| 5 | LabVIEW |
| 6 | new |
| 7 | new |
| 8 | LabVIEW |
| 9 | LabVIEW |
| 10 | new |
| 11 | new |
| 12 | LabVIEW |

More rounds narrow the intervals. If the source drifts a lot, add rounds rather
than longer blocks. Optionally record two more darks at the end (LabVIEW, new),
to check that the dark level did not drift.

Before you start, check in each program's live view that no pixel saturates.
The report also counts saturated pixels.

## D. The analysis chain (same files, old vs new analysis)

This separates "the data differ" from "the analysis differs". Take one LabVIEW
HHG block and one new-software HHG block.

1. Load the LabVIEW scan in the lab-PC ShowScanGUI and in the new Data
   Analysis window (legacy binary inputs submenu), with the same `bg` in the
   workspace (or none). Export the workspace from each and save it:
   `save('old.mat','data')` and `save('new.mat','data')`.
2. Compare:

   ```matlab
   a = load('old.mat'); b = load('new.mat');
   isequal(a.data, b.data)                % must be true
   max(abs(double(a.data(:)) - double(b.data(:))))   % must be 0
   ```

3. Run the same analysis script (harmonic yields, covariance) on both exports
   and check that the results agree to floating-point precision.
4. Load the new-software block in the new Data Analysis window. Check that
   the image orientation on screen matches the LabVIEW block (same harmonic on
   the same side).

## E. Run the comparison

Double-click `run_parity_check.bat` in the repository root. It asks for the
LabVIEW folder, then the new-software folder, prints the blocks it found
(order, program, dark or HHG), runs every comparison and opens `report.html`
in the browser. Check the printed block list first.

The same from PowerShell, with options:

```powershell
.\.venv\Scripts\python.exe scripts\compare_labview_and_new_software.py --labview D:\parity\LabVIEW --new "D:\parity\New software" --harmonics D:\parity\harmonics.json --tolerances D:\parity\tolerances.json --open
```

Options also pass through the launcher, for example
`run_parity_check.bat --labview-image sum:10`. With a hand-written manifest,
give its path instead of `--labview`/`--new`.

- `--labview-image`: what one LabVIEW image holds (part A, step 2). If the
  LabVIEW dark level comes out a whole multiple of the new one, the report
  says so and suggests `sum:N`.
- `--harmonics`: reviewed harmonic windows from
  `scripts\mark_harmonic_limits.py`, made on a new-software HHG block.
  Without it, peaks are found automatically. That is fine for a first look,
  but use reviewed windows for the final report.
- `--rows START STOP`: the rows summed into each spectrum (zero-based,
  half-open). The default is all rows except row 0, which holds the timestamp.
- `--labview-shape WIDTH HEIGHT`: only if the `.txt` header cannot be read.
- `--no-drift-model`: compare plain means (not recommended).

The report goes to a new folder `parity_report_<UTC time>` next to the two
program folders (or next to the manifest):

- `report.html`: verdicts, tables and every figure on one page (any browser);
- `report.md`: the same as text;
- `figures/`: the graphs as PNG;
- `results.json`: every number (MATLAB: `jsondecode(fileread('results.json'))`);
- `harmonic_windows.json`: the windows used;
- `blocks_used.csv`: the blocks with their kind and order. To correct one,
  edit this file and give it to the script as a manifest.

Warnings about the block list (too few blocks, darks from one program only,
blocks not interleaved) appear at the top of the report. The exit code is 0
for PASS, 2 for DIFFERENT, 3 for INCONCLUSIVE and 1 for an error.

## What the report checks

| Check | How | Catches |
| --- | --- | --- |
| Image size | rows × columns per program | different ROI or binning |
| Orientation and position (HHG) | best flip and shift between mean spectra (x and y) | mirrored, transposed or shifted images |
| Orientation (dark fixed pattern) | correlation of the per-pixel dark maps as saved vs flipped | mirrored images, even without light |
| Frame count and order | `expected_frames`, the in-image camera counter, the `frame_id` metadata | dropped, repeated or reordered frames |
| New-software settings constant | camera readback in every `.h5` | a setting changed during the session |
| Dark mean and noise | per block, drift-corrected | offset or readout-mode differences |
| Dark map, pixel by pixel | RMS difference between programs vs within one program | pixel shuffling, per-pixel corrections |
| Hot pixels | same positions (Jaccard overlap) | geometry or a hot-pixel correction in one program |
| Bit depth | odd-value fraction and unused codes in the dark histogram | bit shifts, 12- vs 16-bit handling |
| Harmonic yield, position, widths (x, y) | per window, dark-subtracted, drift-corrected | scaling, offsets, geometry |
| Shot-to-shot fluctuation, lag-1 autocorrelation | per harmonic and total | averaging, frame mixing, timing |
| Harmonic–harmonic correlations | Pearson matrix between programs vs within one program | frame mixing, overlapping exposures |
| Fluctuation spectrum | averaged periodogram of the total yield (INFO) | timing artifacts at specific frequencies |
| Harmonics above noise | count with yield above 5 × the dark noise in that window | cutoff differences |
| Saturated pixels | fraction at or above `--saturation-adu` | different gain or bit alignment |

## Tolerances (suggested; agree before measuring)

| Name | Default | Meaning |
| --- | --- | --- |
| `dark_mean_adu` | ±0.5 ADU | mean dark level |
| `dark_noise_adu` | ±5 % | median per-pixel dark noise |
| `harmonic_yield_adu`, `total_yield_adu` | ±5 % | mean yield per image |
| `harmonic_centroid_x_px` | ±0.2 px | harmonic position along the spectrum |
| `harmonic_width_x_px` | ±0.3 px | rms width along the spectrum |
| `harmonic_centroid_y_px`, `harmonic_width_y_px` | ±0.5 px | vertical (divergence) profile |
| `harmonic_rel_fluctuation`, `total_rel_fluctuation` | ±10 % | std/mean of the per-image yield |
| `harmonic_lag1_autocorrelation`, `total_lag1_autocorrelation` | ±0.05 | correlation of consecutive images |
| `harmonics_above_noise` | ±1 | cutoff |
| `saturated_pixel_fraction` | ±1e-4 | |
| `dark_map_rms_ratio` | ≤ 1.5 | between-program over within-program RMS |
| `pearson_matrix_ratio` | ≤ 1.5 | the same for the harmonic correlation matrix |
| `hot_pixel_jaccard` | ≥ 0.5 | overlap of hot-pixel positions |
| `lsb_fraction_difference` | ≤ 0.1 | histogram traits |

Example `tolerances.json`: `{"harmonic_yield_adu": 0.03, "dark_mean_adu": ["abs", 0.3]}`.
A plain number keeps the kind (abs/rel) and changes the value.

## Reading the result

- **PASS** everywhere: the programs agree within the agreed limits. Archive the
  report folder with the data.
- **FAIL** on size, orientation or frame order: fix the setup or the
  software, then re-measure. The other numbers are only diagnostic then.
- **DIFFERENT** on a metric: look at `harmonic_yields_vs_order.png`. If the
  orange and blue points separate consistently, the difference is real. If
  one block is an outlier (a laser hiccup), note it, and consider repeating
  that round.
- **INCONCLUSIVE:** the source scattered too much for the tolerance. Add
  rounds, or check that the tolerance is realistic.

The analysis is a derived copy. Dark subtraction, sums over windows and the
flip used to line the programs up are applied to copies, never to the files.
Pixels in row 0, columns 0–13 (the camera timestamp) are left out of the
per-pixel dark comparisons, and row 0 is left out of the spectra by default.

Not covered: two-colour scans and motor steps (repeat the frame checks on a
short two-colour scan later), and the MATLAB analysis chain (part D, by hand).
