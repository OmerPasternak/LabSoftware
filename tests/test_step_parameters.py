"""The first step's .verification.json lists every parameter of the measurement."""

import json

import h5py
import numpy as np
import pytest

from hhg_control import program_version
from hhg_control.camera.sequencer import capture_pipeline as pipeline
from hhg_control.camera.sequencer.scan_manager import CameraScanManager
from hhg_control.camera.sequencer.step_parameters import NOT_READ, read_step_parameters
from hhg_control.safe_io import filesystem_path
from hhg_control.scan.scan_metadata import scan_metadata_attrs
from tests.fakes.camera import MockPcoCamera
from tests.test_production_capture_pipeline import save_source


def _status(path):
    return json.loads(filesystem_path(path.with_suffix(".verification.json")).read_text(encoding="utf-8"))


@pytest.fixture
def camera():
    camera = MockPcoCamera()
    camera.connect()
    camera.set_exposure_time(0.001)
    camera.set_roi((800, 1016, 1056, 1144))
    yield camera
    camera.close()


def test_only_the_first_status_file_lists_the_parameters_and_they_match_the_file(camera, tmp_path):
    attrs = scan_metadata_attrs({"cell_1": "Kr", "laser_power": "4.2", "comments": "קריפטון"})
    rows = list(CameraScanManager(camera, tmp_path).execute_scan(
        "Parameters", "p", 1.0, 0.5, 3, 4, continuous=True, measurement_attrs=attrs, run_id="run",
        standing_motor={"position_mm": 26.7, "read_utc": "2026-12-29T10:00:00.000+00:00"}))
    first, second, third = (_status(row[2]) for row in rows)
    assert [item["status"] for item in (first, second, third)] == ["VERIFIED"] * 3
    assert "parameters" not in second and "parameters" not in third
    assert list(first)[:3] == ["status", "file", "parameters"]  # at the top of the file
    found = first["parameters"]
    assert found["measurement"] == "Parameters" and found["run_id"] == "run"
    assert found["frames"] == {"per_step": 4, "steps": 3, "saved_in_this_file": 4}
    assert found["roi"] == {"x": [800, 1056], "y": [1016, 1144], "columns": 256, "rows": 128,
                            "camera_columns_from_1": [801, 1056], "camera_rows_from_1": [1017, 1144]}
    assert found["motor"] == {"position_mm": 26.7, "moved_by_program": False,
                              "read_utc": "2026-12-29T10:00:00.000+00:00"}
    assert found["scan"] == {"parameter": "p", "start": 1.0, "step": 0.5, "steps": 3, "values_are_only_labels": True}
    assert found["metadata"]["cell_1"] == "Kr" and found["metadata"]["comments"] == "קריפטון"
    assert found["program_version"] == program_version.PROGRAM_VERSION
    with h5py.File(filesystem_path(rows[0][2]), "r") as h5:
        saved = dict(h5.attrs)
    camera_part = found["camera"]
    assert camera_part["exposure_ms"] == pytest.approx(saved["exposure_time_s"] * 1e3)
    assert camera_part["exposure_requested_ms"] == 1.0
    assert camera_part["shutter"] == saved["readout_mode"] and camera_part["trigger"] == saved["trigger_mode"]
    assert camera_part["serial"] == saved["camera_serial"]
    assert camera_part["all_settings_read_back"] == json.loads(saved["camera_configuration_json"])
    # Nothing new in the folder, and the data file has no motor attribute.
    assert {"".join(path.suffixes[-2:]) for path in tmp_path.rglob("*step_*")} == {
        ".h5", ".verification.json", ".sha256.jsonl"}
    assert not [key for key in saved if "motor" in key]


def test_a_continued_measurement_does_not_repeat_them(camera, tmp_path):
    [(_, _, path, _)] = CameraScanManager(camera, tmp_path).execute_scan(
        "Continue", "p", 0.0, 1.0, 2, 2, start_step=1, run_id="run")
    assert _status(path)["status"] == "VERIFIED" and "parameters" not in _status(path)


def test_missing_and_impossible_values_are_null(tmp_path):
    path = tmp_path / "old.h5"
    with h5py.File(path, "w") as h5:
        h5.attrs["motor_setpoint_mm"] = 5.0
        h5.attrs["motor_position_before_acquisition_mm"] = 5.00002
        h5.attrs["motor_position_after_acquisition_mm"] = np.nan  # the readback failed
        h5.attrs["exposure_time_s"] = 0.0010004
    found = read_step_parameters(path, standing_motor={"position_mm": 1.0})
    json.dumps(found, allow_nan=False)  # MATLAB's jsondecode needs valid JSON
    assert found["motor"] == {"position_mm": 5.00002, "moved_by_program": True, "target_mm": 5.0,
                              "position_after_recording_mm": None}
    assert found["camera"]["exposure_ms"] == 1.0004 and found["roi"] is None and found["metadata"] == {}
    assert not found["scan"]["values_are_only_labels"]


def test_a_problem_with_the_parameters_never_fails_the_images(camera, tmp_path):
    path, manifest, _ = save_source(camera, tmp_path)
    workers = pipeline.ClosedFilePipeline()
    try:
        workers.start()
        workers.submit(path, manifest, describe={"no_such_option": 1})
        workers.finish()
    finally:
        workers.close()
    assert _status(path)["status"] == "VERIFIED" and "could not be read" in _status(path)["parameters"]["error"]


def test_parameters_that_cannot_be_written_never_fail_the_images(tmp_path, monkeypatch):
    """The sync worker's step, run here: a bad value, then a status file that cannot be written."""
    task = {"path": "x.h5", "report": str(tmp_path / "x.verification.json"), "describe": {}}
    for bad in ({"value": object()}, {"value": "\ud800"}):  # no JSON type; no UTF-8 text
        monkeypatch.setattr(pipeline, "read_step_parameters", lambda path, bad=bad: bad)
        found = pipeline._describe(task)
        assert "could not be read" in found["parameters"]["error"]
        assert json.loads((tmp_path / "x.verification.json").read_text(encoding="utf-8")) == {
            "status": "PENDING", "file": "x.h5", **found}
    monkeypatch.setattr(pipeline, "read_step_parameters", lambda path: {"value": 1})
    assert pipeline._describe({**task, "report": str(tmp_path / "missing" / "x.json")}) == {"parameters": {"value": 1}}


def test_a_failed_check_keeps_the_parameters(camera, tmp_path):
    path, manifest, _ = save_source(camera, tmp_path)
    with h5py.File(filesystem_path(path), "r+") as h5:
        h5["images"][1, 5, 5] ^= np.uint16(1)
    workers = pipeline.ClosedFilePipeline()
    try:
        workers.start()
        workers.submit(path, manifest, describe={})
        with pytest.raises(pipeline.FileVerificationError):
            workers.finish()
    finally:
        workers.close()
    assert _status(path)["status"] == "FAILED"
    assert _status(path)["parameters"]["motor"] == {"position_mm": None, "moved_by_program": False, "note": NOT_READ}


def test_an_unfinished_check_keeps_the_parameters(camera, tmp_path):
    path, manifest, _ = save_source(camera, tmp_path)
    workers = pipeline.ClosedFilePipeline()
    try:
        workers.start()
        workers.submit(path, manifest, describe={})
        assert workers.results.get(timeout=60)[0] == "synced"  # the re-read of the images is never started
        assert _status(path)["status"] == "PENDING" and "parameters" in _status(path)
    finally:
        workers.close()
    assert _status(path)["status"] == "UNVERIFIED" and _status(path)["parameters"]["frames"]["per_step"] == 19


REVISION = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize("kind", ["loose", "packed", "detached", "worktree", "none", "broken"])
def test_program_version_is_read_without_git(tmp_path, kind):
    root, git = tmp_path / "checkout", tmp_path / "checkout" / ".git"
    git.mkdir(parents=True)
    (git / "HEAD").write_text(REVISION if kind == "detached" else "ref: refs/heads/main\n")
    if kind in ("loose", "worktree"):
        (git / "refs" / "heads").mkdir(parents=True)
        (git / "refs" / "heads" / "main").write_text(REVISION + "\n")
    if kind == "packed":
        (git / "packed-refs").write_text(
            f"# pack-refs with: peeled\n{'f' * 40} refs/heads/other\n{REVISION} refs/heads/main\n")
    if kind == "broken":
        (git / "HEAD").write_text("something else")
    if kind == "worktree":
        linked = git / "worktrees" / "second"
        linked.mkdir(parents=True)
        (linked / "HEAD").write_text("ref: refs/heads/main\n")
        (linked / "commondir").write_text("../..\n")
        root = tmp_path / "second"
        root.mkdir()
        (root / ".git").write_text(f"gitdir: {linked}\n")
    expected = program_version.UNKNOWN if kind in ("none", "broken") else REVISION[:7]
    assert program_version.read_program_version(root) == expected
