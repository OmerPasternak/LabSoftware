# Final verification: new software vs LabVIEW

This checks that the new acquisition software gives the same data as the
legacy LabVIEW program, for plain HHG and for TC (two-colour) scans. The same
light is recorded with both programs and compared in five separate parts, each
with its own report: **Dark**, **HHG**, **TC dark**, **TC scan** and
**External trigger**.

Everything here only reads the saved files. It never changes them, and it
never moves the motor.

## The idea in one paragraph

The camera can be driven by only one program at a time, so the two programs
never see the same laser shots. Laser and gas-jet drift are usually much larger
than any software effect. The report therefore starts with a **raw look**
(pictures, curves and simple numbers, with nothing subtracted or fitted), and
then compares each quantity as `Δ` = new − LabVIEW with a 95 % interval:

- **Fewer than 5 recordings of a kind:** each recording is split into 4
  consecutive parts. The interval is the scatter between the parts, plus half
  the difference between repeats of the same program.
- **5 or more:** a fit over the recordings, `value = a + b·(order) + Δ·(new
  software)`. The drift term `b` absorbs slow changes.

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
4. File and folder names do not matter: the box a recording is added to says
   what it is. One exception: LabVIEW TC files hold the motor position only in
   their names, so do not rename those.
5. The recording order comes from the recording times: the start time in each
   `.h5` file, and the modification time of each LabVIEW image. Both programs
   run on the lab PC, so both come from the same clock. Copying the files
   keeps these times; re-saving or exporting them does not.

   For full control over the order, write a manifest by hand (plain HHG only,
   one row per recording) and give it to the script:

   ```powershell
   .\.venv\Scripts\python.exe parity_check\compare_labview_and_new_software.py --write-template D:\parity\manifest.csv
   ```

## B. Fix and record the settings (start of the lab day)

Fill this in for **both** programs. Every line must be the same.

| Setting | LabVIEW | New software |
| --- | --- | --- |
| Exposure time | | |
| Delay from the trigger to the exposure | | |
| ROI (x0, y0, x1, y1), same rows; X may differ (see "Different picture sizes") | | |
| Pixel rate / readout mode | | |
| Trigger mode and source | | |
| Timestamp mode (binary) | | |
| Noise filter (off) | | |
| Sensor temperature at start | | |
| Frames per block | | |
| MCP voltage, phosphor, gas pressure, laser power | | |

The new software records most of these in every `.h5` file, and the report
lists them. LabVIEW's `.txt` header is printed in the report for comparison by
eye, but it holds neither the exposure, the trigger delay nor the noise filter.
Read those back from the camera:

1. Record with LabVIEW, then close it. Leave the camera on and do not open the
   new software.
2. Double-click `read_camera_settings.bat` and type 1 (also saved in
   `camera_settings.txt`).
3. Check the ROI line. If it is the ROI set in LabVIEW, the delay and exposure
   are LabVIEW's too. If it is the whole sensor, LabVIEW reset the camera on
   closing and the reading says nothing.
4. The noise filter must be off. If it is on, open the new software, press GO
   and close it (it switches the filter off), then record with LabVIEW again.

This is not needed for the new software: the settings it recorded with are in
its files. Type 2 reads the camera after it closed, when the exposure is
already back at 100 ms, so lines that differ there do not mean that the
recordings differ.

It only asks the camera; it changes no setting and records nothing. It shows
the delay that was **set**. When the exposure really opens has to be measured
with an oscilloscope on the camera's exposure output.

Only one program may hold the camera. **Close LabVIEW completely before
connecting the new software, and the reverse.** Do the switch the same way
every time and note how long it takes.

## C. The measurements

| Session | Recordings | What it tells you |
| --- | --- | --- |
| Raw look | one recording of anything, from one program | what was saved, no comparison |
| Dark | 1 dark per program | image size, orientation, bit depth, offset, noise, hot pixels, frame order |
| **HHG, minimum** | 1 HHG per program | harmonic positions, widths, fluctuations. A brightness difference may still be laser drift |
| **HHG, recommended** | LabVIEW, new, LabVIEW again | also separates a brightness difference from drift |
| TC dark | 1 per program, with the TC scan settings | as Dark, in the TC scan mode |
| **TC scan, minimum** | 1 scan per program | motor positions, scan direction, oscillation period |
| **TC scan, recommended** | LabVIEW, new, LabVIEW again | also oscillation depth and shift along the motor axis |
| External trigger | 1 dark per program with the trigger signal running | whether the images follow the trigger, how many triggers were skipped, and the jitter |
| Tight limits | 4 darks and 8 HHG, LabVIEW, new, new, LabVIEW, ... (12) | drift fitted and removed; smallest intervals |

Darks: laser blocked, everything else as for HHG. Their order does not matter.
Use the same number of frames in every recording (3000–5000 at 1 kHz, as for
real data). More rounds help more than longer recordings.

TC scans: use the same start, step, number of steps and scan direction in both
programs. About 100 steps of 0.001 mm give 17 oscillations with about 6 points
each (the old analysis script puts one oscillation at 5.8 µm of motor travel
for 1600 nm). 200 images per step are plenty; thousands only make the files
slow to read.

Before you start, check in each program's live view that no pixel saturates.
The report also counts saturated pixels.

## D. The analysis chain (same files, old vs new analysis)

This separates "the data differ" from "the analysis differs". Take one LabVIEW
HHG block and one new-software HHG block.

1. Load the LabVIEW scan in the lab-PC ShowScanGUI and in the new analysis
   window (**Fundamental Analysis** in the camera GUI; legacy binary inputs
   submenu), with the same `bg` in the workspace (or none). Export the
   workspace from each and save it:
   `save('old.mat','data')` and `save('new.mat','data')`.
2. Compare:

   ```matlab
   a = load('old.mat'); b = load('new.mat');
   isequal(a.data, b.data)                % must be true
   max(abs(double(a.data(:)) - double(b.data(:))))   % must be 0
   ```

3. Run the same analysis script (harmonic yields, covariance) on both exports
   and check that the results agree to floating-point precision.
4. Load the new-software block in the new analysis window. Check that
   the image orientation on screen matches the LabVIEW block (same harmonic on
   the same side).

## E. Run the comparison

Double-click `run_parity_check.bat` in the `parity_check` folder. A window opens
with one box per part. In each box:

1. Add the LabVIEW recordings on the left and the new-software recordings on
   the right. For LabVIEW, **Add header** takes the `.txt` (or `.tcs`) as in
   ShowScanGUI: the `.bin` files next to it whose names start with the header's
   name are read, and refused if one does not have the size the header gives.
   **Add folder** adds every recording in the folder and its sub-folders, and
   **Add file** the one recording an `.h5` file belongs to. The list shows
   exactly what will be compared; **Remove** takes entries off the list.
2. Press **Compare**. The report opens in the browser. With recordings from
   one program only, the button says **Show raw look** and nothing is compared.

The HHG and TC scan boxes subtract the darks listed in the box to their left,
from both programs or from neither, and say so; untick the box to switch that
off.

The same from PowerShell, with options:

```powershell
.\.venv\Scripts\python.exe parity_check\compare_labview_and_new_software.py --part hhg --labview D:\a D:\b --new D:\c --labview-dark D:\d --new-dark D:\e --harmonics D:\harmonics.json --tolerances D:\tolerances.json --open
```

Each path is a folder or any file of a recording. `--part` is `dark`, `hhg`,
`tc-dark`, `tc-scan` or `trigger`.

- `--labview-image`: what one LabVIEW image holds (part A, step 2). If the
  LabVIEW dark level comes out a whole multiple of the new one, the report
  says so and suggests `sum:N`.
- `--harmonics`: reviewed harmonic windows from
  `scripts\mark_harmonic_limits.py`, made on a new-software HHG block.
  Without it, peaks are found automatically. That is fine for a first look,
  but use reviewed windows for the final report.
- `--rows START STOP`: the rows summed into each spectrum (zero-based,
  half-open, counted from the first compared row). The default is all rows
  except row 0, which holds the timestamp.
- `--labview-shape WIDTH HEIGHT`: only if the `.txt` header cannot be read.
- `--labview-start X Y`: LabVIEW's first camera pixel, counted from 1; normally
  found by itself (see "Different picture sizes").
- `--trigger-rate HZ`: the trigger rate for `--part trigger` (default 1000).
- `--no-drift-model`: compare plain means (not recommended).

The report goes to a new folder `parity_report_<part>_<UTC time>` next to the
data:

- `report.html`: the raw look, then the checks and every figure, on one page;
- `report.md`: the same as text;
- `raw_look.h5`: the arrays behind the raw pictures, per recording (MATLAB:
  `h5read('raw_look.h5', '/block_01_labview_dark/average_image')`; TC scans:
  `/scan_01_labview/counts_by_column`, the raw scan map, and `motor_position_mm`);
- `figures/`: the graphs as PNG;
- `results.json`: every number (MATLAB: `jsondecode(fileread('results.json'))`);
- `harmonic_windows.json`: the windows used (HHG);
- `ALL_IN_ONE_<report folder>.zip`: exact copies of all of the above in one file,
  to pass on. It also holds the reports made earlier in the same window (so the
  newest one is enough), the first `.verification.json` of each new-software
  recording and the last `read_camera_settings.bat` reading. Its `START_HERE.md`
  says what is inside. The recorded images are not in it.

Notes about the recordings (no dark from one program, HHG not interleaved)
appear at the top of the report. The exit code is 0 for PASS, 2 for DIFFERENT
or FAIL, 3 for INCONCLUSIVE or NOT COMPARED, and 1 for an error.

## Different picture sizes

The programs may read different parts of the sensor, for example LabVIEW X 1 to
2500 and the new software all 2560 columns. Only the camera pixels that both
saved are compared, and the report says which.

The new software stores its ROI in every file; LabVIEW's header gives only the
size. LabVIEW's picture is first assumed to start at X 1, with its rows centred
on the new software's. A dark from each program then checks this: every pixel
has its own small offset, so the two average darks fit together at one place
only. If that is another place, it is used and reported. For HHG and TC scans,
the darks in the box to the left are used as well; in the light recordings the
smooth light is removed first. Every recording is placed on its own, in case the
ROI was changed in between, and the "Blocks" table lists the camera pixels each
one saved.

If the pattern is too weak to tell, the window asks for the ROI start you set in
LabVIEW (X and Y as on its panel, counted from 1). With **Not sure**, or without
the window, the assumption is used and "Same camera pixels" says NOT CHECKED.

LabVIEW's camera setting "binary & ascii" writes the time as readable text (0
and 65535) over the top 8 rows. Those are not measured pixels, so these rows are
left out for both programs, and the report says which. The files keep them. With
the timestamp set to **binary** in LabVIEW, nothing is lost.

Pictures of the same size but from other camera pixels are reported as FAIL,
because then one program did not read the ROI you set.

## Raw difference against noise

This section comes first in the reports of the Dark, HHG, TC dark and External
trigger boxes. It needs recordings from both programs.

- **Pixels:** the difference of the two average pictures, divided for each pixel
  by the noise expected from its own image-to-image scatter. Pure noise puts
  68.3 / 95.4 / 99.7 % of the pixels within 1 / 2 / 3 times the noise. The second
  half of each recording minus its first half shows how much one program differs
  from itself. "Beyond noise" is what is left in ADU after the noise is taken off.
- **Whole rows:** offset of each row, and whether it is mirrored about the middle
  of the sensor, as an offset from the camera's two-sided readout would be.
- **Areas beyond noise:** averages over 10 × 6 pixels that differ by more than
  chance allows anywhere in the picture (5 % for one false alarm), with a map and
  a list of places.
- **Light of each harmonic** in every recording, relative to the first LabVIEW
  recording. If LabVIEW was repeated, its change stands next to the new
  software's. The background beside each harmonic is taken off, so this works
  without darks.
- **Kind of change:** how much of the difference on the harmonics is one common
  brightness factor (exposure, gain or a weaker laser), and how much is a factor
  per harmonic, a shift, a tilt or a change of width (only the light can do that).
- **Along the recording:** light of all harmonics and position of the brightest
  one, in 20 groups of images.
- **Noise against light:** the variance of a pixel grows in proportion to its
  light. The slope is the camera gain and must be the same in both programs.

The harmonics are found in the average pictures: columns at least 0.5 ADU
brighter than their surroundings and 6 times the ripple of the background.

## Motor position

The report starts with where the TC motor stood in every recording, and
`results.json` has the same as its first entry, `motor_position`. For the new
software it is the motor's readback in the `.h5` file, or, if the recording did
not move the motor, the position in the first `.verification.json` (recordings
since 2026-12-29). LabVIEW's files do not hold it: compare with **Current TCS
position** on its panel. It changes no verdict.

## What the raw look shows

Nothing is subtracted, normalized, smoothed or lined up. Every graph is a pair
with the same axes, LabVIEW on the left and the new software on the right. If
one program's values are more than 3 times the other's (LabVIEW sums), each
side gets its own scale and the titles say so.

- **Numbers:** average, darkest and brightest pixel, pixel noise, total counts,
  brightest column and row, frame rate.
- **Images:** the first image as saved and the average image.
- **Graphs:** one row of the first image; the counts summed over the rows; the
  total counts of every single image; the histogram of all pixel values, up to
  the brightest pixel (on a logarithmic axis if that one is more than 10 times
  the darkest).
- **TC scans:** the map of x pixel against motor position; against motor
  position, the total counts and the counts in the three brightest harmonics'
  columns; the average spectrum; the motor position at every step.

A few pixel values come with the MATLAB lines that read them from the saved
files.

## What the report checks

| Check | How | Catches |
| --- | --- | --- |
| LabVIEW header and image files | every `.bin` has the size the header gives | a wrong header, incomplete files |
| Image size | rows × columns per program; if they differ, the common pixels are compared (INFO) | different ROI or binning |
| Same camera pixels | the per-pixel dark pattern of both programs | a ROI that is off by a few pixels |
| Darks fit (HHG, TC scan) | the darks to subtract: complete, no lost images, same image size, exposure, ROI, pixel rate and readout as the light recordings | a wrong or damaged dark |
| Orientation and position (HHG) | best flip and shift between mean spectra (x and y) | mirrored, transposed or shifted images |
| Orientation (dark fixed pattern) | correlation of the per-pixel dark maps as saved vs flipped | mirrored images, even without light |
| Frame count and order | `expected_frames`, the in-image camera counter, the `frame_id` metadata | dropped, repeated or reordered frames |
| New-software settings constant | camera readback in every `.h5` | a setting changed during the session |
| Noise filter off | new software: the setting in every `.h5`; LabVIEW: how many pixels of the average picture stick out from their neighbours by 12 ADU (about 130 of 100 000, with the filter 1) | a camera that replaces such pixels before they are saved |
| Raw pixels within noise | difference of the average pictures between the harmonics, beyond the expected noise | anything done to the pixels, offsets |
| Regions beyond noise | areas of 10 × 6 pixels (INFO) | where the pictures differ |
| Camera gain | slope of the pixel variance against the light; INFO if there is too little light to tell | gain, scaling, bit shifts |
| Dark mean and noise | per block, drift-corrected | offset or readout-mode differences |
| Dark map, pixel by pixel | the difference of the average darks beyond noise, split into single pixels and the smooth rest (rows, columns, patches of 8 × 8 pixels) | pixel shuffling, per-pixel corrections, row offsets |
| Sensor pattern unchanged (darks) | the sensor's fixed pattern in one program against the other: its strength, how much of the neighbours is mixed into a pixel, whether it moved, the height of the hot pixels | filters, smoothing, interpolation, corrections, a gain, from about 2 % on |
| Hot pixels | same positions (Jaccard overlap) | geometry or a hot-pixel correction in one program |
| Bit depth | odd-value fraction and unused codes in the dark histogram | bit shifts, 12- vs 16-bit handling |
| Light of each harmonic | background beside the harmonic taken off, per harmonic | a change of the light, also without darks |
| Harmonic yield, position, widths (x, y) | per window, dark and background taken off (see "Dark drift"), drift-corrected | scaling, offsets, geometry |
| Shot-to-shot fluctuation, lag-1 autocorrelation | per harmonic and total | averaging, frame mixing, timing |
| Harmonic–harmonic correlations | Pearson matrix between programs vs within one program | frame mixing, overlapping exposures |
| Fluctuation spectrum | averaged periodogram of the total yield (INFO) | timing artifacts at specific frequencies |
| Harmonics above noise | count with yield above 5 × the dark noise in that window | cutoff differences |
| Saturated pixels | fraction at or above `--saturation-adu` | different gain or bit alignment |

TC scans have the image-size and orientation checks above, and:

| Check | How | Catches |
| --- | --- | --- |
| Motor positions | commanded positions of both programs, step by step, within 0.5 µm | wrong start or step, missing steps |
| Motor reached its positions (new software) | position read before each recording against the commanded one | moves that did not finish |
| Scan direction | position against time | a reversed scan |
| Files and image order | camera counter within each motor step, requested against saved images, motor movement while recording | lost images, a moving motor |
| Oscillation period | a line plus a cosine fitted to each harmonic's counts | wrong motor units or step size; laser drift cannot cause it |
| Oscillation depth | amplitude / mean of the same fit | recording before the motor settled, images saved at the wrong step |
| Shift along the motor axis | position of the maximum, relative to the first LabVIEW scan | motor offset, backlash |

External trigger has all dark checks, and:

| Check | How | Catches |
| --- | --- | --- |
| Recorded with external trigger (new software) | trigger mode in the files | a free-running recording |
| Follows the trigger | time between images (camera clock) is a whole number of trigger periods; skipped triggers are counted but do not fail | a camera that runs on its own, a wrong trigger rate, images without a trigger |
| Trigger jitter | scatter of the time between images: at most 1.5 × LabVIEW's plus 2 µs | unsteady triggering |

The camera is not expected to reach the trigger rate: with 126 rows it needs
about 2.2 ms per image, so at 1 kHz it takes every third pulse. The report says
how many triggers gave no image. Images that were taken and then lost still
fail, under "Frame count and order".

A camera that runs on its own is caught unless its own image time happens to be
a whole number of trigger periods. Images that always come 10 or more periods
apart are therefore NOT CHECKED: use a short exposure (0.5 ms) for this dark.

It needs the camera's binary timestamp in the images. Without it LabVIEW's
timing is NOT CHECKED, and the verdict says so. It cannot show when the
exposure opens relative to the laser pulse; that needs an oscilloscope
(`docs/external_trigger_validation.md`).

The period, depth and shift of TC scans do not depend on whether a LabVIEW image is a
single image, a sum or an average. If no motor position can be read from
LabVIEW's file names, the scans are compared by step number.

## Tolerances (suggested; agree before measuring)

| Name | Default | Meaning |
| --- | --- | --- |
| `dark_mean_adu` | ±0.5 ADU | mean dark level |
| `dark_noise_adu` | ±5 % | median per-pixel dark noise |
| `beyond_noise_adu` | ≤ 0.5 ADU | typical pixel difference left after the noise is taken off (one image has about 4 ADU of noise) |
| `gain_ratio` | ±0.1 | new / LabVIEW slope of noise against light |
| `harmonic_light_adu` | ±5 % | light of each harmonic per image, background taken off |
| `harmonic_yield_adu`, `total_yield_adu` | ±5 % | mean yield per image |
| `harmonic_centroid_x_px` | ±0.2 px | harmonic position along the spectrum |
| `harmonic_width_x_px` | ±0.3 px | rms width along the spectrum |
| `harmonic_centroid_y_px`, `harmonic_width_y_px` | ±0.5 px | vertical (divergence) profile |
| `harmonic_rel_fluctuation`, `total_rel_fluctuation` | ±10 % | std/mean of the per-image yield |
| `harmonic_lag1_autocorrelation`, `total_lag1_autocorrelation` | ±0.15 | correlation of consecutive images (mixing 13 % of the neighbouring frame gives 0.15; 3000 images resolve about ±0.06) |
| `harmonics_above_noise` | ±1 | cutoff |
| `saturated_pixel_fraction` | ±1e-4 | |
| `tc_period_um` | ±2 % | oscillation period in µm of motor travel |
| `tc_depth` | ±0.05 | oscillation amplitude / mean |
| `tc_shift_um` | ±0.5 µm | shift along the motor axis (about a tenth of a period) |
| `dark_pixels_adu` | ≤ 0.25 ADU | single pixels of the dark difference, beyond noise (equal darks: up to 0.14, 0.17 at 10 ms) |
| `dark_smooth_adu` | ≤ 0.25 ADU | its rows, columns and patches (equal darks: up to 0.09) |
| `dark_pattern_share` | ≤ 0.02 | change of the pattern's strength, or share of the neighbours mixed in (equal darks: up to 0.005, 0.009 at 10 ms) |
| `dark_pattern_shift_px` | ≤ 0.02 px | movement of the pattern (equal darks: 0.001) |
| `dark_hot_share` | ≤ 0.10 | change of the hot pixels' typical height (equal darks: up to 0.035) |
| `dark_hot_changed_share` | ≤ 0.01 | share of the hot or cold pixels that changed by more than 30 % (equal darks: up to 0.002, 0.004 at 10 ms) |
| `pearson_matrix_ratio` | ≤ 1.5 | difference of the harmonic correlation matrices between the programs over that within one; a difference that chance alone gives with this many images passes |
| `hot_pixel_jaccard` | ≥ 0.5 | overlap of hot-pixel positions |
| `lsb_fraction_difference` | ≤ 0.1 | histogram traits |

Example `tolerances.json`: `{"harmonic_yield_adu": 0.03, "dark_mean_adu": ["abs", 0.3]}`.
A plain number keeps the kind (abs/rel) and changes the value.

**Dark drift.** The camera's dark changes from one recording to the next, in both
programs. In the lab (2026-12-24 to 31, equal settings) that was one level for the
whole picture (up to 0.36 ADU), an offset per row and a slow change along x
(together 0.1 ADU), and single pixels (0.14 ADU). One dark per program is enough,
because each of these is treated on its own
(`parity_check/software_parity_background.py`):

- **Between two darks,** the smooth part and the single pixels have their own
  limits. A program that changes pixels also changes the sensor's fixed pattern,
  which drift does not: that check finds 2 %, far less than the drift itself.
  Columns with light are left out.
- **Under a harmonic,** every row's own offset comes from all columns without
  light, and the level and its slope from the 60 nearest ones on each side. If the
  two darks agree, their average is subtracted from both programs, so the dark's
  own noise and drift cancel between them.
- **Position and width** use the pixels with more than 5 % of the harmonic's peak,
  the same ones for both programs.
- **What is left** is measured in the same pictures, where they have no light. A
  harmonic is DIFFERENT only if it differs by more than the tolerance plus that.
  A harmonic of a few 1000 counts can be too faint to check its position; the
  report then says NOT CHECKED and which one.

Only a shift of the whole dark level by less than 0.5 ADU cannot be told from
drift. It does not change the harmonics.

## Reading the result

- **PASS** everywhere: the programs agree within the agreed limits. Archive the
  report folder with the data.
- **FAIL** on size, orientation or frame order: fix the setup or the
  software, then re-measure. The other numbers are only diagnostic then.
- **DIFFERENT** on a metric: look at `harmonic_yields_vs_order.png`. If the
  orange and blue points separate consistently, the difference is real. If
  one block is an outlier (a laser hiccup), note it, and consider repeating
  that round.
- **INCONCLUSIVE:** the source scattered too much for the tolerance, or a
  brightness difference may be laser drift (the check says so). Record the
  first program's HHG once more, add rounds, or check that the tolerance is
  realistic. "Too faint for this limit": more light helps, more images hardly do.
- **FAIL** on "Noise filter off": the camera changed pixels before saving. The top
  of the report says what to do; record again with the filter off.

The analysis is a derived copy. Dark subtraction, sums over windows and the
flip used to line the programs up are applied to copies, never to the files.
Pixels in row 0, columns 0–13 (the camera timestamp) are left out of the
per-pixel dark comparisons, and row 0 is left out of the spectra by default.

Not covered: the MATLAB analysis chain (part D, by hand).
