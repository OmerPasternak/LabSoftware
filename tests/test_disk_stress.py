"""Offline tests for the disk stress test (scan-like files, read-back, cleanup). No hardware."""

import os
from collections import namedtuple

import pytest

from hhg_control.scan import disk_speed, disk_stress

Usage = namedtuple("Usage", "total used free")
SMALL = dict(roi=(0, 0, 256, 56), step_bytes=2**20, chunk_bytes=64 * 2**10)


@pytest.fixture
def plenty_of_space(monkeypatch):
    """Report 500 GiB free so the tests do not depend on the CI drive."""
    monkeypatch.setattr(disk_stress.shutil, "disk_usage", lambda _path: Usage(1000 * 2**30, 0, 500 * 2**30))


def _leftovers(root):
    return list(disk_speed.disk_test_folder(root).glob(f"{disk_stress.SCRATCH_FOLDER_PREFIX}*"))


def test_sizes_and_threshold_follow_the_roi():
    roi = (0, 1018, 2560, 1114)  # 96 rows at full width, as in the long scan
    assert disk_stress.step_file_bytes(roi) == 5000 * 2560 * 96 * 2
    assert disk_stress.step_file_bytes((0, 0, 2560, 2160)) == disk_stress.MAX_STEP_BYTES
    assert disk_stress.step_file_bytes((0, 0, 16, 16)) == disk_stress.MIN_STEP_BYTES
    assert disk_stress.required_rate_mb_s(roi) == pytest.approx(1.5 * 2560 * 2 * 455 * 128 / 1e6)  # ~447 MB/s
    assert disk_stress.free_space_margin_bytes(100 * 2**30) == 10 * 2**30
    assert disk_stress.free_space_margin_bytes(2000 * 2**30) == 100 * 2**30


def test_files_are_written_verified_and_only_its_own_are_deleted(tmp_path, plenty_of_space):
    folder = disk_speed.disk_test_folder(tmp_path)
    folder.mkdir()
    neighbour = folder / "disk_stress_scratch_19990101_000000_1"  # same pattern, not ours
    neighbour.mkdir()
    (neighbour / "step_00000.tmp").write_bytes(b"keep")
    (tmp_path / "data.h5").write_bytes(b"keep")
    report = disk_stress.run_disk_stress_test(tmp_path, 3 * 2**20 + 1000, required_mb_s=0.0, **SMALL)
    summary = report["summary"]
    assert report["state"] == "complete" and summary["passed"] and summary["all_verified"]
    assert [s["bytes"] for s in report["samples"]] == [2**20, 2**20, 2**20, 1000]
    assert summary["files_written"] == 4 and summary["bytes_written"] == 3 * 2**20 + 1000
    assert summary["min_file_mb_s"] > 0 and summary["files_below_required"] == 0
    assert summary["scratch_deleted"] and not os.path.exists(report["settings"]["scratch_folder"])
    assert (neighbour / "step_00000.tmp").read_bytes() == b"keep"
    assert (tmp_path / "data.h5").read_bytes() == b"keep"
    assert os.path.exists(report["report_file"])
    assert disk_speed.latest_disk_report(tmp_path) is None  # a stress report never counts as a speed result
    assert "Stress test PASS" in disk_stress.format_stress_report(report)


def test_one_slow_file_fails_the_test(tmp_path, plenty_of_space):
    report = disk_stress.run_disk_stress_test(tmp_path, 2 * 2**20, required_mb_s=1e12, **SMALL)
    assert report["state"] == "complete" and report["summary"]["all_verified"]
    assert not report["summary"]["passed"] and report["summary"]["files_below_required"] == 2
    assert "Stress test FAIL" in disk_stress.format_stress_report(report)


def test_read_back_catches_changed_short_and_long_files(tmp_path):
    buffer = bytearray(os.urandom(64 * 2**10))
    path = tmp_path / "step.tmp"
    size = 200_000
    written, _fsync_s, aborted = disk_stress._write_file(path, 7, size, buffer, lambda: False)
    assert written == size and not aborted and path.stat().st_size == size
    assert disk_stress._verify_file(path, 7, size, buffer)
    assert not disk_stress._verify_file(path, 8, size, buffer)  # another file's content
    data = bytearray(path.read_bytes())
    data[150_000] ^= 1
    path.write_bytes(bytes(data))
    assert not disk_stress._verify_file(path, 7, size, buffer)
    data[150_000] ^= 1
    path.write_bytes(bytes(data[:-1]))
    assert not disk_stress._verify_file(path, 7, size, buffer)
    path.write_bytes(bytes(data) + b"x")
    assert not disk_stress._verify_file(path, 7, size, buffer)


def test_stop_mismatch_and_write_error_all_clean_up(tmp_path, monkeypatch, plenty_of_space):
    calls = []
    report = disk_stress.run_disk_stress_test(tmp_path, 4 * 2**20, abort_check=lambda: calls.append(1) or len(calls) > 20,
                                              required_mb_s=0.0, **SMALL)
    assert report["state"] == "stopped" and not report["summary"]["passed"]
    assert report["summary"]["scratch_deleted"] and not _leftovers(tmp_path)

    monkeypatch.setattr(disk_stress, "_verify_file", lambda *args: False)
    report = disk_stress.run_disk_stress_test(tmp_path, 3 * 2**20, required_mb_s=0.0, **SMALL)
    assert report["state"] == "error" and "mismatch in step_00000.tmp" in report["error"]
    assert report["summary"]["files_written"] == 1 and not report["summary"]["passed"]
    assert not _leftovers(tmp_path)
    monkeypatch.undo()

    monkeypatch.setattr(disk_stress.shutil, "disk_usage", lambda _path: Usage(1000 * 2**30, 0, 500 * 2**30))
    real_fsync, fsync_calls = os.fsync, []

    def failing_fsync(descriptor):
        fsync_calls.append(descriptor)
        if len(fsync_calls) == 2:  # the second step file's fsync fails; later ones (the report) work
            raise OSError("simulated disk error")
        real_fsync(descriptor)

    monkeypatch.setattr(disk_stress.os, "fsync", failing_fsync)
    report = disk_stress.run_disk_stress_test(tmp_path, 3 * 2**20, required_mb_s=0.0, **SMALL)
    assert report["state"] == "error" and "simulated disk error" in report["error"]
    assert report["summary"]["files_written"] == 1 and not report["summary"]["passed"]
    assert report["summary"]["scratch_deleted"] and not _leftovers(tmp_path)
    assert os.path.exists(report["report_file"])


def test_refuses_when_the_drive_would_get_too_full(tmp_path, monkeypatch):
    monkeypatch.setattr(disk_stress.shutil, "disk_usage", lambda _path: Usage(100 * 2**30, 0, 15 * 2**30))
    with pytest.raises(disk_speed.DiskSpeedRefused, match="keeps 10 GiB free; only 15.0 GiB is free"):
        disk_stress.run_disk_stress_test(tmp_path, 6 * 2**30, roi=(0, 0, 256, 56))
    assert not _leftovers(tmp_path)


def test_short_last_file_is_not_judged_and_small_runs_are_flagged(tmp_path, monkeypatch, plenty_of_space):
    monkeypatch.setattr(disk_stress, "_ram_or_none", lambda: 64 * 2**30)
    report = disk_stress.run_disk_stress_test(tmp_path, 2 * 2**20 + 1000, required_mb_s=0.0, **SMALL)
    summary = report["summary"]
    assert summary["files_written"] == 3 and summary["files_judged"] == 2
    assert summary["slowest_file"] in ("step_00000.tmp", "step_00001.tmp")
    assert summary["larger_than_ram"] is False
    assert "Smaller than installed RAM" in disk_stress.format_stress_report(report)
    monkeypatch.setattr(disk_stress, "_ram_or_none", lambda: 2**20)
    report = disk_stress.run_disk_stress_test(tmp_path, 2 * 2**20, required_mb_s=0.0, **SMALL)
    assert report["summary"]["larger_than_ram"] is True
    assert "Smaller than installed RAM" not in disk_stress.format_stress_report(report)


def test_stop_during_read_back_and_a_failed_create_delete_nothing_foreign(tmp_path, monkeypatch, plenty_of_space):
    real_verify = disk_stress._verify_file
    stop = []

    def verify_then_stop(path, index, size, buffer, abort):
        stop.append(1)  # Stop is pressed while the first file is read back
        return real_verify(path, index, size, buffer, abort)

    monkeypatch.setattr(disk_stress, "_verify_file", verify_then_stop)
    report = disk_stress.run_disk_stress_test(tmp_path, 3 * 2**20, abort_check=lambda: bool(stop),
                                              required_mb_s=0.0, **SMALL)
    assert report["state"] == "stopped" and report["summary"]["files_written"] == 0
    assert not report["summary"]["passed"] and not _leftovers(tmp_path)
    monkeypatch.undo()

    created = []
    foreign = tmp_path / "foreign.tmp"
    foreign.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        disk_stress._write_file(foreign, 0, 10, bytearray(64), lambda: False, created)
    assert created == [] and foreign.read_bytes() == b"keep"
