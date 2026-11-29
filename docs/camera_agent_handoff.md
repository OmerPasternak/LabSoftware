# Camera and GUI agent handoff

Snapshot prepared 2026-11-29. Start with the [camera guide](camera_gui.md),
[repository instructions](../AGENTS.md) and
[raw-data integrity policy](raw_data_integrity_policy.md).

## Reference revisions

The reference base for these docs is the local `origin/main` at
[`36c3ff6`](https://github.com/OmerPasternak/LabSoftware/commit/36c3ff65047d954abc093b974652b5dcd7ef6213).
Check the installed SHA when interpreting a lab report. The revisions below
explain why the same GUI action can behave differently across checkouts.

| Reference | What to carry forward |
| --- | --- |
| Main baseline `36c3ff6` | Contains [acquisition and recovery integration](https://github.com/OmerPasternak/LabSoftware/commit/b25e32d2e6b319d17088c3a928d3e38bfed8a689), camera delay diagnostics and [shutter readback changes](https://github.com/OmerPasternak/LabSoftware/commit/4691ee86fb760ee1ad48d37d2c79adcead4e0690). Apply ROI programs the sensor and the measurement shows a final frame per step. |
| `codex/smc100-motor-control` at `424b1c8` | Committed history contains [measurement preview and display-only Apply ROI](https://github.com/OmerPasternak/LabSoftware/commit/9667589265c1444db5937796811859de0f92da9b) and [unknown-state STOP recovery](https://github.com/OmerPasternak/LabSoftware/commit/81a23d632e81d01b4f6e746e4bfa6ffa82e34639). Those commits are outside the recorded main ancestry. The originating worktree also had uncommitted source and test changes. |
| `origin/optimized` at `6089135` | Historical F01–F43 dispositions and offline checks. Read `docs/final_handoff_disposition_2026-11-10.md` at that revision. Reproduce a suspected defect on the selected base before reopening it. |
| `origin/Scan` at `6190c37`; local `Scan` at `1b7b7a4` | Local Scan contains the guarded motor-camera GUI integration and is ahead of the recorded remote branch. It uses a separate actuator workflow with per-visit attribution. |

## Behavior references

Use these notes to interpret a report or choose a test after an assignment
is defined.

| Area | Context |
| --- | --- |
| STOP, close and shutter switching | The SDK-owning worker must release the handle before disconnect. Pending work can include a live resume, configuration change or acquisition. An unknown state blocks acquisition until verified recovery. Shutter changes require a reboot, with final readbacks after settings are restored and the camera is armed. See the [readout contract](camera_readout_switching.md) and the branch table above. |
| Raw frames and completion | Writer failures and STOP may leave partial files, partial manifests and recovery artifacts. Read-ahead tails can be unassigned. A successful GUI run requires sync and independent verification in addition to the HDF5 completion flag. See [recovery](acquisition_recovery.md) and the [HDF5 schema](hdf5_camera_schema.md). |
| Measurement preview and ROI | Main shows a frame at step completion and applies the sensor ROI through the button. The preview reference commit implements a bounded, nonblocking display handoff and independent view controls, with entered X/Y applied on measurement start. A display frame may be skipped under load. Saved pixels, frame identity and the camera read path must be preserved. |
| Throughput, trigger and finalization | Compare equivalent rate windows and matched settings. Record exact ROI position and applied bounds, shutter, exposure, trigger, pixel rate, USB path, frame count, destination, entry point and SHA. Use the [acceptance notebook](../application%20tests/lab_computer_acceptance.ipynb), [storage diagnostics](storage_diagnostics_and_pixel_verification_plan.md) and [4H timing definitions](external_trigger_validation.md) for the corresponding measurement paths. Electrical trigger acceptance requires input/exposure edges and saved-frame counts. |
| Actuator scans | The Scan branch is a separate reference. Frames are attributed using verified recording/visit context established before exposure. The next visit waits for verification of the preceding file. |

## Historical evidence

| Path and run | Observation | Interpretation limits |
| --- | --- | --- |
| Vendor table, pco.edge 5.5 USB Global Shutter | 455 FPS at 2560 × 128 and 117 FPS at 2560 × 512. Use the exact chart row where one exists. [Excelitas datasheet](https://www.excelitas.com/assets/product/document/pcoedge-55-usb-datasheet.pdf?file=26806.pdf) | Camera references use different timing boundaries from GUI durable throughput. |
| Physical notebook section 4, E: drive, 10,000 frames | About 443 FPS through file close, 422 FPS through sync, with about 1.1 s in final fsync. | Repeat on the installed GUI revision and separate fixed finalization from per-frame cost. |
| Physical 4F benchmark, E: drive, 43,065 frames | 455.1 host, 452.2 durable and 433.8 verified FPS. All frames verified. | Benchmark reader differs from the GUI button. |
| Physical 4G rolling benchmark, E: drive, 274,320 frames across 90 recycled files | 455.0 host, 454.1 durable and 451.2 verified FPS. Overall **FAILED**. Cleanup reported Global Shutter setup 2 after requesting Rolling Shutter setup 1. | Verify cleanup before another long run. Recycled files do not establish retained-volume or unattended acceptance. |
| Physical notebook 4H, earlier recorded result, 10,000 frames at nominal 1 kHz input | 333.17 host and 318.21 durable FPS through the production sequencer. CamWare reportedly showed about 333 FPS. | Obtain the report and matching scope edges before inferring accepted pulses or applying these rates to the GUI. |
| GUI observations reported by the operator | About 420 durable FPS at 10,000 free-running frames and 384 at 3,000. A separate 1 ms, 500-row free-running run reported 83 FPS. | Capture the GUI log and exact ROI position, width, settings and frame count for the 83 FPS run. The cause is unresolved. |
| Physical native PCO file-mode report | SDK pixel readback returned `0x80123004`. The trial also reported failed shutter cleanup. | Recorder counts alone leave pixel fidelity unverified. Keep HDF5 as the comparison baseline. |

Historical lab reports are external artifacts. The November E: reports were
checked for this handoff. Ask the lab for the originals when reproducing or
comparing results:

- Section 4: `section_4_20261111T122349_083890Z.json`
- 4F: `section_4f_20261111T132709_623783Z_small_2560x128_concurrent.json`
- 4G: `section_4g_20261111T132946_349031Z_small_2560x128_concurrent.json`
- 4H: `section_4h_20261021T080006_360676Z_external_2560x128.json`
- Native file mode: `pco_filemode_20261111T122633_519877Z.json`
