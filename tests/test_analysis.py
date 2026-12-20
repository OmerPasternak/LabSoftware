"""
Tests for the HDF5 IO loaders of the analysis package.

Beam-profiling maths is checked exactly in test_handoff_regressions.py.
"""

import numpy as np

from hhg_control.camera.analysis import get_scan_metadata, load_full_scan, load_scan_step
from hhg_control.camera.drivers.mock_camera import MockPcoCamera
from hhg_control.camera.sequencer.scan_manager import CameraScanManager


def test_analysis_hdf5_loaders_read_saved_steps_unchanged(tmp_path):
    cam = MockPcoCamera()
    cam.connect()
    cam.set_roi((1200, 1064, 1264, 1096))  # 64 x 32 pixels: small, still a real mock frame
    scan_mgr = CameraScanManager(camera=cam, storage_dir=tmp_path)
    saved = []
    try:
        for step in range(3):
            filepath, _ = scan_mgr.acquire_and_save_step(
                experiment_name="analysis_test",
                step_index=step,
                param_name="delay_stage_mm",
                param_value=float(step * 0.2),
                num_frames=2, run_id="analysis_test",
            )
            saved.append(filepath)
    finally:
        cam.close()

    # get_scan_metadata reads attributes without loading the image stack.
    meta = get_scan_metadata(saved[0])
    assert meta["scan_step_index"] == 0
    assert meta["dataset_shape"] == (2, 32, 64)

    # load_scan_step returns the saved pixels unchanged (dtype and values).
    images, step_meta = load_scan_step(saved[0])
    assert images.shape == (2, 32, 64)
    assert images.dtype == np.uint16
    assert step_meta["scan_step_index"] == 0

    full_scan = load_full_scan(tmp_path, experiment_prefix="analysis_test")
    assert full_scan["step_indices"] == [0, 1, 2]
    assert np.allclose(full_scan["setpoints"], [0.0, 0.2, 0.4])
    assert full_scan["mean_frames"].shape == (3, 32, 64)
    for step, path in enumerate(saved):
        step_images, _ = load_scan_step(path)
        np.testing.assert_allclose(full_scan["mean_frames"][step], step_images.mean(axis=0))
