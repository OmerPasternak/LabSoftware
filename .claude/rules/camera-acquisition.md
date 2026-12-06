---
paths:
  - "**/src/hhg_control/camera/drivers/**"
  - "**/src/hhg_control/camera/sequencer/**"
  - "**/src/hhg_control/scan/**"
---

# Camera acquisition and saving

- Read `docs/raw_data_integrity_policy.md` before changing anything that touches
  the acquisition payload, and `docs/hdf5_camera_schema.md` before changing what
  is saved.
- The payload is exactly what the SDK returned: same pixels, dtype, frame order
  and frame count. No preprocessing, frame rejection or lossy storage, even for
  speed or display. Previews and analysis read separate copies.
- Integrity checks (pixel verification, frame counters, fsync) are never
  weakened to make a test or a benchmark pass.
- Every recording saves its metadata (timestamps, camera settings, scan and
  per-step parameters) next to the raw data, in a layout MATLAB can read with
  `h5read`/`h5info`.
- `pco` is optional: keep the module symbol defined when the import fails
  (`pco = None`) so offline tests and CI work without the SDK.
