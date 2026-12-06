"""Offline tests for the ROI speed test and the camera-frame settle check."""

import json
import math

import h5py
import numpy as np
import pytest

from hhg_control.camera.drivers.base_camera import TriggerMode
from hhg_control.camera.drivers.mock_camera import MockPcoCamera
from hhg_control.camera.sequencer.scan_manager import CameraScanManager
from hhg_control.scan.roi_speed import (
    centred_roi, datasheet_fps, format_roi_speed, measure_roi_speed, pulses_captured,
)
from hhg_control.scan.settle_check import camera_settle_check, format_settle_check


def test_datasheet_scaling_and_pulse_capture_rules():
    assert datasheet_fps(128) == pytest.approx(455)
    assert datasheet_fps(64) == pytest.approx(910)
    # The benchmark: ~2.0 ms frames at 1 kHz caught every 3rd pulse (334 fps).
    assert pulses_captured(0.00197, 1000) == (3, pytest.approx(333.3, abs=0.1))
    assert pulses_captured(0.00185, 1000) == (2, 500)       # under ~1.94 ms: every 2nd pulse
    assert pulses_captured(0.00185, 500) == (1, 500)        # and every pulse at 500 Hz
    assert pulses_captured(0.00090, 1000) == (1, 1000)


def test_roi_speed_centres_rois_restores_settings_and_saves_nothing(tmp_path):
    camera = MockPcoCamera()
    camera.connect()
    camera.set_exposure_time(0.001)
    camera.set_roi((0, 1000, 2560, 1160))
    camera.set_trigger_mode(TriggerMode.EXTERNAL_EXPOSURE_START)
    manager = CameraScanManager(camera, tmp_path)
    assert centred_roi(camera, camera.get_roi(), 64) == (0, 1048, 2560, 1112)
    assert centred_roi(camera, camera.get_roi(), 5)[3] - centred_roi(camera, camera.get_roi(), 5)[1] == 16
    rows = []
    result = measure_roi_speed(manager, [64, 32], frames=12, on_row=rows.append)
    assert result["state"] == "complete" and [r["rows"] for r in result["rows"]] == [64, 32]
    assert all(r["measured_fps"] > 0 and r["frames"] == 12 for r in result["rows"])
    assert rows == result["rows"]
    assert camera.get_roi() == (0, 1000, 2560, 1160)
    assert camera.get_trigger_mode() == TriggerMode.EXTERNAL_EXPOSURE_START
    assert not list(tmp_path.rglob("*"))  # timing only: no files written
    assert "ROI speed test complete" in format_roi_speed(result)
    camera.close()


def _step(folder, index, step_mm, early_bias, *, rng, frames=60, frame_s=0.004):
    """Synthetic motor-scan step: 60 frames at 250 fps; the first 0.1 s can carry a bias."""
    path = folder / f"step_{index:03d}.h5"
    ready_ns = 10_000_000_000 + index * 5_000_000_000
    first_ns = ready_ns + 400_000_000
    times = first_ns + (np.arange(frames) * frame_s * 1e9).astype(np.int64)
    images = rng.normal(1000, 30, size=(frames, 8, 16))
    early = (times - times[0]) < 0.1e9
    images[early] *= 1 + early_bias
    with h5py.File(path, "w") as h5:
        h5["images"] = images.clip(0, 65535).astype("<u2")
        h5.create_dataset("frame_metadata/json", dtype=h5py.string_dtype(encoding="utf-8"),
                          data=[json.dumps({"frame_id": i, "host_frame_read_monotonic_ns": int(t)})
                                for i, t in enumerate(times)])
        h5.attrs.update({"frames_written": frames, "scan_step_index": index,
                         "timing_motor_ready_perf_ns": ready_ns,
                         "motor_scan_plan_json": json.dumps({"step_mm": step_mm, "start_step": 0})})
    return path


@pytest.mark.parametrize("bias, expected", [(0.0, False), (0.02, True)])
def test_settle_check_flags_early_frames_only_when_they_differ(tmp_path, bias, expected):
    rng = np.random.default_rng(3)
    for i in range(8):
        _step(tmp_path, i, 0.01, bias, rng=rng)          # moving scan
    (tmp_path / "control").mkdir()
    for i in range(8):
        _step(tmp_path / "control", i, 0.0, 0.0, rng=rng)  # stationary control (step 0)
    (tmp_path / "unrelated.h5").write_bytes(b"")       # unreadable file is skipped, not fatal
    result = camera_settle_check([tmp_path])
    assert result["settling_visible"] is expected
    assert result["moved"]["steps"] == 9 and result["stationary"]["steps"] == 7  # each first step counts as moved
    assert result["files_skipped"] == 1
    assert result["median_arrival_to_first_frame_s"] == pytest.approx(0.4)
    text = format_settle_check(result)
    assert ("SETTLING VISIBLE" in text) is expected and "after confirmed arrival" in text


def test_settle_check_reports_when_no_motor_steps_exist(tmp_path):
    result = camera_settle_check([tmp_path])
    assert result["steps_analyzed"] == 0 and "no motor-scan steps" in format_settle_check(result)
    assert math.isnan(result["median_arrival_to_first_frame_s"])
