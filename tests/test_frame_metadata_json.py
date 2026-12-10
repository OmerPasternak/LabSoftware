"""Per-frame metadata must be strict JSON and raw_meta a JSON object (MATLAB-readable)."""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

import hhg_control.drivers.pco_edge as pco_edge
from hhg_control.camera.strict_json import to_strict_json
from hhg_control.sequencer.scan_manager import CameraScanManager
from tests.test_pco_driver_contract import FakePcoCamera


def _reject(token):
    raise ValueError(f"non-standard JSON token {token}")


def _write_step(monkeypatch, tmp_path):
    """Write one step file through the real PCO driver with a fake SDK."""
    fake = FakePcoCamera("USB 3.0")
    numbers = iter(range(10, 15))
    fake.rec = SimpleNamespace(get_status=lambda: {"bFIFOOverflow": False, "dwLastError": 0})
    fake.image = lambda image_index=0: (np.ones((16, 64), dtype=np.uint16), {
        "recorder image number": next(numbers),
        "timestamp": {"year": 2026, "second": np.float64(10.5), "bad": float("nan")},
        "blob": b"\x01\xff", "counts": np.array([1, 2, 3], dtype=np.uint16),
    })
    monkeypatch.setattr(pco_edge, "pco", SimpleNamespace(Camera=lambda interface, serial: fake))
    monkeypatch.setattr(pco_edge, "PCO_AVAILABLE", True)
    camera = pco_edge.PcoEdgeCamera(serial="12345")
    camera.connect()
    try:
        manager = CameraScanManager(camera=camera, storage_dir=tmp_path)
        path, _ = manager.acquire_and_save_step(
            experiment_name="meta_test", step_index=0, param_name="delay_ps",
            param_value=float("nan"), num_frames=5)
    finally:
        camera.close()
    return path


def test_raw_meta_is_object_and_json_is_strict(monkeypatch, tmp_path):
    path = _write_step(monkeypatch, tmp_path)
    with h5py.File(path, "r") as f:
        records = [r.decode() if isinstance(r, bytes) else r for r in f["frame_metadata/json"][:]]
    assert len(records) == 5
    for index, text in enumerate(records):
        item = json.loads(text, parse_constant=_reject)
        raw = item["raw_meta"]
        assert isinstance(raw, dict)
        assert raw["recorder image number"] == 10 + index
        assert raw["timestamp"]["second"] == 10.5
        assert raw["timestamp"]["bad"] is None
        assert raw["blob"] == "01ff"
        assert raw["counts"] == [1, 2, 3]


def test_to_strict_json_mapping():
    import datetime
    out = to_strict_json({1: np.int64(3), "t": datetime.datetime(2026, 1, 2, 3, 4, 5),
                          "x": [float("inf"), np.float32(0.5)], "o": object})
    assert out["1"] == 3 and out["t"] == "2026-01-02T03:04:05"
    assert out["x"] == [None, 0.5] and isinstance(out["o"], str)
    json.dumps(out, allow_nan=False)


@pytest.mark.skipif(shutil.which("matlab") is None, reason="MATLAB is not installed")
def test_matlab_metadata_reader(monkeypatch, tmp_path, run_killing_tree):
    root = Path(__file__).resolve().parents[1]
    path = _write_step(monkeypatch, tmp_path)
    literal = lambda p: str(p).replace("'", "''")
    command = (f"addpath('{literal(root / 'tests/matlab')}'); "
               f"test_hhg_analysis_read_metadata('{literal(root)}','{literal(path)}')")
    result = run_killing_tree([shutil.which("matlab"), "-batch", command], timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "HHG_METADATA_READER_CHECKS_PASSED" in result.stdout
