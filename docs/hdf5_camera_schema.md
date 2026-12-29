# Camera scan HDF5 format (schema 2.0)

**Raw `/images` values must never be manipulated.** Preserve every SDK-returned
pixel and frame identity. Derived analysis belongs in separate outputs; follow
the [raw-data integrity policy](raw_data_integrity_policy.md).

Each measurement started from the camera window is saved in its own folder,
named after the measurement's header (`<storage folder>/<header>`, or
`<header>_2`, `_3`... if that name exists). Each completed scan step is one
`.h5` file in that folder; "Continue from step N" keeps writing into it. Acquisition writes to a matching
`.h5.partial` file first and renames it after the camera, metadata, and file
close complete. A partial file is evidence of an interrupted or failed step;
readers should only treat completed `.h5` files as scan inputs.

```text
/
├── images                 uint16 [frame, y, x]
└── frame_metadata/
    └── json               one UTF-8 JSON record per frame
```

`/images` contains raw camera counts (ADU), without display color scaling. The
dataset attributes `dimension_order` and `data_dimension_ordering` describe the
Python axis order. Chunks stay within one frame and 1 MiB, and tile the frame
without padding at its edges.
New scans default to uncompressed HDF5 to avoid a CPU bottleneck; optional gzip
level 1 with shuffle remains available for slower scans. Both use schema 2.0,
and the `storage_compression` root attribute records the chosen setting. Frames
are acquired in bounded batches and passed to a bounded writer queue. A full
queue pauses the replay sources used by benchmarks and tests until storage
catches up. The camera fails the step and retains a `.partial` file rather than silently dropping frames.

Root attributes include `schema_version`, `complete`, `frames_written`,
`experiment_name`, `run_id`, `scan_step_index`, `scan_parameter_name`,
`scan_parameter_value`, `exposure_time_s`, `roi_bounds`, camera identity,
readout mode, and an acquisition UTC timestamp. `exposure_time_s` (and each
frame's `exposure_s`) is the exposure the camera actually used: its SDK readback
after arming. The pco.edge rounds the request onto its sensor timing grid when
armed, so this can be slightly shorter than the value typed in the GUI, which is
stored as `exposure_time_requested_s` (additive; older files lack it). The
driver accepts a difference of at most 56 µs (two slow-scan line times). Each frame's JSON record also
contains its timestamp source: the camera SDK when available, or an explicitly
marked host fallback (`host_fallback`). A scan parameter's unit is currently part of
its display name, such as `Delay Stage (mm)`; a dedicated machine-readable
unit field should be added before automated cross-instrument analysis.

Camera-delay characterization additionally stores `frame_acquisition_context_json`
at the root and the matching `acquisition_context` object in each frame's JSON.
It records `run_id`, `delay_point_index`, `actual_delay_ns`, `trigger_mode`, and
`delay_assignment`. The delay is read back before an isolated recording and
held fixed until its frames and writer finish; it is not inferred from host
receipt timestamps. Recorder IDs may restart in a new recording, so interpret
them together with the run and point IDs. This optional metadata does not change
the raw pixel payload or the schema-2.0 dataset layout.

For MATLAB, inspect the dataset size and attributes with `h5info`, then read
`/images` with `h5read`. MATLAB and Python may present HDF5 dimensions in a
different order, so verify the resulting array shape against the stored axis
attributes before indexing frames. The `frame_metadata/json` values are UTF-8
JSON strings that can be decoded separately.

## Reading metadata in MATLAB (`hhg_analysis_read_metadata`)

```matlab
[attrs, frames] = hhg_analysis_read_metadata('step_0003.h5');          % all frames
[attrs, frames] = hhg_analysis_read_metadata('step_0003.h5', 1, 100);  % frames 1..100
```

- `attrs` is a struct of all root attributes; each `*_json` attribute is also
  decoded into `<name>_decoded`.
- `frames` is a struct array, one element per frame, decoded from
  `/frame_metadata/json`. Index is 1-based (`frames(k)` is `images(:,:,k)` in
  `[x y frame]` order); `frame_id` is the camera recorder number, not an index.
- The per-frame JSON is strict JSON: non-finite numbers (NaN, Infinity) are
  written as `null`, so `jsondecode` always works.
- `raw_meta` (the PCO SDK's per-frame metadata) is a nested JSON object with the
  SDK's own keys and values (older files stored a Python `repr` string, which
  MATLAB cannot parse). Mapping: numpy numbers become plain numbers, arrays
  become lists, `bytes` become a lowercase hex string, dates and times become
  ISO 8601 strings, NaN/Infinity become `null`, and any unknown object becomes its
  `repr` string. Keys such as `"recorder image number"` become
  `recorderImageNumber` in MATLAB.

## Camera settings attributes (additive)

Every scan step file records the camera settings that affect pixels or image
rows, read back from the camera while idle (once per step, before the recording
starts; never during a recording). Files from before this change lack them. The
lab's wanted values live in `camera/drivers/camera_defaults.py`
(`REQUIRED_CAMERA_SETTINGS`); connecting is refused if the camera does not
report them.

| Attribute | Meaning |
| --- | --- |
| `camera_configuration_json` | JSON object: full `pco.Camera.configuration` readback (exposure and delay in s, `roi` one-based inclusive, `timestamp`, `pixel rate` in Hz, `noise filter` if supported, trigger, acquire, metadata, binning, ...). |
| `camera_timestamp_mode` | SDK timestamp mode: `binary` (the lab setting), `off`, `ascii` or `binary & ascii`. |
| `camera_noise_filter` | `off` (the lab setting), `on`, `on & hot pixel correction`, or `not supported` when the camera has no noise filter. |
| `camera_pixel_rate_hz` | Sensor pixel rate in Hz as the camera reports it (not forced by the software). |
| `camera_timestamp_pixels` | Which pixels the camera timestamp overwrites: `row 0, columns 0-13: camera BCD timestamp` for `binary`, `none` for `off`. |

With `binary`, the first 14 pixels of row 0 (columns 0-13) of every frame hold
the camera's BCD timestamp, not light; exclude them in analysis. MATLAB:
`h5readatt(file, '/', 'camera_timestamp_mode')`.

## Scan metadata (additive, `scan_metadata_version` 1.0)

The camera window's **Scan metadata** box holds the same free-text fields as
the LabVIEW front panel. When a measurement starts, its values are written as
root attributes in **every** step file (schema stays 2.0; older files lack
them) and once as `scan_metadata.txt` in the measurement folder for a quick
look. A continued measurement keeps the values it started with; editing a
field while paused starts a new run, like editing the header.

| Field (GUI) | Attribute |
| --- | --- |
| Cell 1 | `meta_cell_1` |
| Cell 2 (nozzle) | `meta_cell_2_nozzle` |
| Int Cell | `meta_int_cell` |
| Laser power | `meta_laser_power` |
| Laser Rep rate | `meta_laser_rep_rate` |
| MCP voltage | `meta_mcp_voltage` |
| slit | `meta_slit` |
| Filter | `meta_filter` |
| Comments | `meta_comments` (may contain line breaks) |

All values are UTF-8 text as typed (outer whitespace trimmed; an empty field is
`""`); no units are parsed. MATLAB: `h5readatt(file, '/', 'meta_cell_1')`.
Field definitions live in `hhg_control/scan/scan_metadata.py`.

## TC motor scan step attributes (additive, `motor_step_metadata_version` 1.0)

Take Measurement (and the benchmark and long scan in the Tests window) moves the
stage to each setpoint before that step is recorded (one FIFO recording per
step; the camera never records while the stage moves). The schema stays 2.0;
these root attributes are added to every step file. They are absent when the
operator chose "Record without moving": those setpoints are labels only and
nothing moved:

| Attribute | Meaning |
| --- | --- |
| `motor_setpoint_mm` | Commanded position (start + i·step, rounded to 1 nm). |
| `motor_position_before_acquisition_mm` | Readback after arrival was confirmed (two agreeing READY readbacks) and the settle time elapsed. |
| `motor_position_after_acquisition_mm` | Readback once the recording stopped, before the file closed. NaN if the read failed. |
| `motor_drift_during_acquisition_mm`, `motor_drift_exceeded` | After − before, and whether it exceeds `motor_drift_tolerance_mm`. Flagged frames are kept, never dropped. |
| `motor_state_*_acquisition`, `motor_error_code_*_acquisition`, `motor_moving_after_acquisition` | Controller state at both readbacks. |
| `motor_reply_recoveries_during_step` | SMC100 serial re-asks during this step (−1 if not counted). |
| `motor_settle_s` | The lab-wide settle time (`hhg_control.tc_motor.lab_settings.MOTOR_SETTLE_S`), not a GUI setting. |
| `motor_move_timeout_s`, `motor_arrival_tolerance_mm`, `motor_approach_*` | Settings used. Before the first recorded step the stage stops `motor_approach_mm` short of it, opposite the scan direction, so every point is approached from the same side. |
| `motor_move_confirm_settle_s` | Move start → arrival confirmed and settled. |
| `timing_motor_move_started_perf_ns`, `timing_motor_ready_perf_ns`, `timing_acquisition_finished_perf_ns` | PC `perf_counter` ns, the same clock as each frame's `host_frame_read_monotonic_ns`. |
| `motor_source`, `motor_limits_json`, `motor_scan_plan_json` | `physical` (files made with an earlier simulated mode say `simulated`), the reviewed limits, and the whole scan plan. |
| `motor_post_check_error` | Present only if the readback after recording failed or showed a fault; the scan stops before the next move. |

`hhg_control.scan.scan_report.summarize_motor_scan(paths)` reads only these
attributes and the first/last frame records to report average FPS, duty cycle
and per-step overhead.

The older `/entry/...` layout described in some general lab examples is not
this camera schema. Do not silently mix the two layouts in one analysis path;
introduce a new schema version and reader migration if the storage hierarchy
changes.

## GUI measurement pipeline (4F/4G conclusions)

The measurement button calls `CameraScanManager.execute_scan`. This path uses
uncompressed HDF5 and batches of four frames by default, preserving the existing
one-file-per-step schema, naming, resume behavior and final-frame preview.
An explicitly configured gzip manager remains supported for slower workflows.
The underlying `acquire_and_save_step` method remains the camera-to-writer
primitive used by diagnostics; callers using it directly must arrange their
own durability/verification as the diagnostic suites already do.

For a GUI measurement, a dedicated reader owns one SDK iterator across its
files, including the final FIFO/error check and stop. It retrieves continuously into a bounded RAM queue;
hashing, HDF5 writes and closed-file work do not run in that reader. The GUI's
16 GiB RAM budget is shared between this queue and a one-batch HDF5 queue.
The GUI has no RAM-buffer control; agents can change `APPLICATION_WRITER_QUEUE_GIB`
in `src/hhg_control/gui/camera/camera_panel.py`. A smaller acquisition plans only the
memory needed for its frame count. The queue does not have to hold the whole
recording, because frames are written while the camera runs. With little free
memory it is therefore made smaller, and the recording is not refused:

- 16 GiB (`APPLICATION_WRITER_MEMORY_RESERVE_GIB`) stay free for Windows and other
  programs, and the queue gets what is free above that.
- If that is less than 512 MiB (`SMALL_QUEUE_BYTES` in
  `src/hhg_control/camera/sequencer/capture_pipeline.py`), the queue is 512 MiB, the
  size short recordings may always use without the reserve.
- A recording is refused only when not even that fits.

Buffers allocate only as data arrives. While recording, a backlog above 512 MiB may
not use the reserve. A smaller queue tolerates a slow disk for less time: when it
fills up, the recording stops with an error that names the buffer size. The camera
window shows that error at once. When the images still in memory are saved, a
measurement also opens its error dialog, and a benchmark records the error in its
result row. FIFO/recorder
errors, frame-ID gaps, exhausted RAM and physical queue overflow fail explicitly and
retain partial files; frames are never dropped to continue. For a completed file,
`<file>.verification.json` stores the planned and the wanted queue size under
`acquisition` → `reader` (`capacity_bytes`, `wanted_capacity_bytes`).

One frame is copied for the existing step-completion preview. Pixels are never
display-scaled or binned for storage. Exposure, ROI, shutter and trigger remain
the selected, verified settings. **Record without moving** only labels the
setpoints; it explicitly selects `execute_scan(continuous=True)`, so camera reads
can advance ahead of the next file's metadata callback. Motor scans (**Take
Measurement**) and default API calls use `continuous=False`: a new reader starts after
each step-start callback, preserving the required setpoint boundary. Never use continuous
metadata mode to assign frames across a physical instrument state change.
The camera remains connected; no constructor, reconnect or shutter reset is
introduced by this pipeline.

The consumer computes SHA-256 source hashes after the reader queue and before
HDF5 writing, using canonical little-endian uint16 pixels. Source references
are streamed to `<stem>.pixels.sha256.jsonl`, not accumulated as a whole-run
Python list. The header records shape and acquisition settings; each subsequent
line records a contiguous source range, digest and first/last SDK frame ID.
Interrupted manifests retain `.partial`. Keep the completed manifest beside
its HDF5 file if later source comparisons are needed.

Two independent spawned processes handle closed files: one fsyncs HDF5 and its
manifest; the other verifies every saved pixel, consecutive IDs, exact counts,
completion and acquisition settings. They receive paths/plain metadata only,
never a camera, Qt object or open HDF5 handle. Verification reads at most
64 MiB of pixels at a time (or one frame if larger). At most five files await
checks. At a file boundary it can wait for a verification slot. The continuous
GUI reader keeps draining into RAM during that wait and stops with an error if
the bounded queue fills; a gated actuator scan instead starts exposures only
after a slot is available. No measurement file is recycled or deleted.

Each file gets `<stem>.verification.json` with PENDING, VERIFIED, FAILED or
UNVERIFIED status. Verified reports retain source/reader/queue/write timings,
minimum available RAM, FIFO capacity and independent durable/verified rates.
Those rates begin at that file's preparation and include downstream queue waits.
With continuous read-ahead they describe per-file processing throughput, not
independent sensor cadence. Reader counters are for the whole recording;
writer counters are file-local. Overlapping stage times must not be summed. `complete=True` in
HDF5 still means capture/write completion;
the sidecar separately establishes durability request and source-pixel fidelity.

The sidecar of the first step (`step_0000`, so once per measurement and once per
TC scan) also has a `parameters` block near its top, for a quick look without
opening the HDF5 file:

| Group | Content |
| --- | --- |
| `measurement`, `run_id`, `recorded_utc`, `program_version` | Name, run, start time and the program's git commit (`unknown` if it cannot be read; uncommitted edits are not visible) |
| `frames` | Frames per step, number of steps, frames in this file |
| `roi` | `x`, `y` as in the window (from 0, end excluded), size, and the camera's own columns and rows counted from 1 |
| `camera` | Exposure (read back and requested), delay, shutter, trigger, pixel rate, noise filter, timestamp mode, model, serial, and all settings the camera reported |
| `motor` | `position_mm`: where the TC motor stood for the first step, and whether the program moved it |
| `scan` | Parameter name, start, step, steps; `values_are_only_labels` is true when nothing moved |
| `metadata` | The operator's scan metadata |

The sync process reads it from the root attributes of the closed file after the
fsync, so recording never waits for it and it always agrees with the file. A
problem with it is written into the block and never fails the measurement. Only
`program_version` and the position of a motor that was not moved are not in the
HDF5 file. That position is the last one shown in the window when the
measurement was launched (`read_utc` says when; it refreshes every 0.5 s), not a
new query. It is null with a `note` if the motor was not connected, busy, not
answering, or last read more than 5 s before. MATLAB:
`s = jsondecode(fileread(file)); s.parameters.motor.position_mm`.
Existing step-completed GUI signals mean the file has closed. The existing
scan-finished signal is emitted only after every completed step passes sync
and verification. Errors use the existing GUI error path. STOP stops retrieval
and retains a partial step, then completes checks for already closed steps.
Frames already buffered ahead of the stopped file are counted as unsaved in
reader diagnostics; they are never relabelled as a completed measurement step.

Successful completion also logs `Durable FPS: <value>`: total synced frames in
the current scan segment divided by first-file acquisition preparation through
final-file sync completion. File transitions count; worker startup and the
verification tail do not. A continuation is labelled `resumed segment` and
excludes earlier segments and pauses. Calculating the rate adds no image work.

This preserves older MATLAB/Python readers: `/images`, `/frame_metadata/json`,
root metadata and schema version 2.0 are unchanged. Sidecar names do not match
the readers' `*.h5` scan-file pattern. Timing totals/maxima remain exact;
percentiles use at most the latest 4,096 batches to bound diagnostic RAM.

Fsync and cached readback do not prove persistence through power loss. Pixel
equality compares saved images with host source pixels; it cannot establish
sensor accuracy or one image per external trigger. The 4F/4G physical evidence
supports the scheduling strategy, but this integrated GUI path still needs a
short physical run followed by sustained acceptance on the actual data drive.
For very large individual steps, sync/readback starts after that step's file
closes; automatic file splitting would require an explicit reader/schema plan.
