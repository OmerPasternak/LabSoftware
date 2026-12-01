"""The pixel-mismatch diagnosis recognises each corruption pattern on copies of a simulated step file."""

import json
import shutil

import h5py
import numpy as np
import pytest

from hhg_control.camera.drivers.mock_camera import MockPcoCamera
from hhg_control.camera.sequencer.scan_manager import CameraScanManager
import scripts.diagnose_pixel_mismatch as diagnose


@pytest.fixture(scope="module")
def step_file(tmp_path_factory):
    """One verified 24-frame step (6 fingerprinted blocks of 4) written by the real pipeline."""
    folder = tmp_path_factory.mktemp("source")
    camera = MockPcoCamera()
    camera.connect()
    camera.set_exposure_time(0.001)
    camera.set_roi((1024, 1072, 1536, 1088))  # inside the simulated beam: every row is fresh noise
    manager = CameraScanManager(camera, folder, writer_queue_byte_budget=64 * 2**20, writer_memory_reserve_bytes=0)
    (_, _, path, _), = list(manager.execute_scan("Diag", "p", 0.0, 1.0, 1, 24))
    camera.close()
    return path


def _copy(step, folder, name):
    target = folder / f"{name}.h5"
    shutil.copy(step, target)
    shutil.copy(step.with_suffix(".pixels.sha256.jsonl"), target.with_suffix(".pixels.sha256.jsonl"))
    return target


def _edit(path, change):
    with h5py.File(path, "r+") as h5:  # test copies only; the diagnosis itself never writes
        images = h5["images"][...]
        change(images)
        h5["images"][...] = images


def test_intact_file_matches_source(step_file, tmp_path):
    report = diagnose.diagnose_step(_copy(step_file, tmp_path, "intact"))
    assert report["verdict"] == "MATCHES_SOURCE" and report["mismatched_blocks"] == []


def test_flipped_bit_is_confirmed_by_reproducing_the_fingerprint(step_file, tmp_path):
    path = _copy(step_file, tmp_path, "bitflip")

    def flip(images):
        steadiest = np.unravel_index(np.argmin(images.astype(float).std(axis=0)), images.shape[1:])
        images[5][steadiest] ^= np.uint16(1 << 13)

    _edit(path, flip)
    report = diagnose.diagnose_step(path)
    assert report["verdict"] == "BIT_FLIPS_CONFIRMED", report
    block, = report["mismatched_blocks"]
    assert block["frames"] == [4, 8] and block["flip_back_reproduces_source"]


def test_frame_overwritten_by_another_frame_is_a_duplicate(step_file, tmp_path):
    path = _copy(step_file, tmp_path, "duplicate")
    _edit(path, lambda images: images.__setitem__(5, images[20]))
    report = diagnose.diagnose_step(path)
    assert report["verdict"] == "DUPLICATE_FRAMES"
    frame5, = [c for c in report["mismatched_blocks"][0]["frame_checks"] if c["frame"] == 5]
    assert frame5["exact_copy_of_frames"] == [20]


def test_rows_copied_from_a_neighbour_are_torn(step_file, tmp_path):
    path = _copy(step_file, tmp_path, "torn")

    def tear(images):
        images[5, :4] = images[9, :4]

    _edit(path, tear)
    report = diagnose.diagnose_step(path)
    assert report["verdict"] == "TORN_ROWS"
    frame5, = [c for c in report["mismatched_blocks"][0]["frame_checks"] if c["frame"] == 5]
    assert frame5["torn_row_count"] == 4 and frame5["torn_rows"][0]["copied_from_frame"] == 9


def test_unstable_reads_are_reported_first(step_file, tmp_path, monkeypatch):
    path = _copy(step_file, tmp_path, "unstable")
    _edit(path, lambda images: images.__setitem__((5, 0, 0), images[5, 0, 0] ^ 1))
    original = diagnose.read_block
    calls = {"n": 0}

    def flaky(step, start, stop):
        data = original(step, start, stop)
        calls["n"] += 1
        if calls["n"] == 2:
            data = data.copy()
            data[0, 0, 0] ^= 2
        return data

    monkeypatch.setattr(diagnose, "read_block", flaky)
    assert diagnose.diagnose_step(path)["verdict"] == "READ_UNSTABLE"


def test_folder_search_finds_failed_steps_and_writes_a_report(step_file, tmp_path, capsys):
    (tmp_path / "scan").mkdir()
    path = _copy(step_file, tmp_path / "scan", "failed")
    _edit(path, lambda images: images.__setitem__(5, images[20]))
    path.with_suffix(".verification.json").write_text(json.dumps({"status": "FAILED", "error": "x"}),
                                                      encoding="utf-8")
    ok = _copy(step_file, tmp_path / "scan", "ok")
    ok.with_suffix(".verification.json").write_text(json.dumps({"status": "VERIFIED"}), encoding="utf-8")
    assert diagnose.find_steps(tmp_path) == [path]
    assert diagnose.main([str(tmp_path), "--report", str(tmp_path / "out" / "diagnosis.json")]) == 0
    saved = json.loads((tmp_path / "out" / "diagnosis.json").read_text(encoding="utf-8"))
    assert saved[0]["verdict"] == "DUPLICATE_FRAMES"
    assert "DUPLICATE_FRAMES" in capsys.readouterr().out
