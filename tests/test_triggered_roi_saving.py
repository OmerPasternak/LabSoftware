"""Offline tests for the disk speed test and the triggered ROI saving test (plan B).

The simulated camera models the laser trigger: frame time grows with ROI
height, so at 1 kHz and 0.5 ms exposure 40 and 56 rows catch every pulse and
60 rows only every 2nd one. No hardware is used.
"""

import json
import os
from collections import namedtuple

import h5py
import numpy as np
import pytest

from hhg_control.camera.drivers.base_camera import TriggerMode
from tests.fakes.triggered_camera import SimulatedTriggerCamera, encode_bcd_timestamp
from hhg_control.camera.drivers.pco_timestamp import decode_bcd_timestamp
from hhg_control.camera.sequencer.scan_manager import CameraScanManager
from hhg_control.scan import disk_speed, triggered_roi
from hhg_control.scan.triggered_roi import (
    NO_TRIGGER_MESSAGE, TriggeredRoiConfig, TriggeredRoiRefused, count_missed_pulses, default_heights,
    format_triggered_roi, run_triggered_roi_test,
)

ORIGINAL_ROI = (0, 1000, 256, 1160)
DISK = {"report_file": "disk_speed_test.json", "summary": {"sustained_mb_s": 5000.0},
        "settings": {"drive": "X:\\"}, "written": "2026-12-09T10:00:00"}
Usage = namedtuple("Usage", "total used free")


def _setup(tmp_path, **camera_options):
    camera = SimulatedTriggerCamera(**camera_options)
    camera.connect()
    camera.set_exposure_time(0.0005)
    camera.set_roi(ORIGINAL_ROI)
    manager = CameraScanManager(camera, tmp_path / "data")
    return camera, manager


def _config(**changes):
    settings = dict(heights=(56, 40, 60, 64), x_range=(0, 256), frames_per_height=40, repeats=2,
                    include_soak=False, soak_target_bytes=100 * 56 * 256 * 2, probe_timeout_s=0.05)
    settings.update(changes)
    return TriggeredRoiConfig(**settings)


def _assert_restored(camera, manager, tmp_path):
    assert camera.get_roi() == ORIGINAL_ROI
    assert camera.get_trigger_mode() == TriggerMode.AUTO_SEQUENCE
    assert manager.storage_dir == tmp_path / "data"
    assert manager.state == "IDLE"


# ---- pure functions -----------------------------------------------------------------
def test_bcd_timestamp_round_trip_and_rejects_image_data():
    pixels = encode_bcd_timestamp(12345678, 851_234_567_890_123)
    assert pixels.dtype == np.uint16 and pixels.shape == (14,)
    assert decode_bcd_timestamp(pixels) == (12345678, 851_234_567_890_123)
    assert decode_bcd_timestamp(pixels.astype(np.uint16) << 8) == (12345678, 851_234_567_890_123)
    dark = np.full(14, 100, dtype=np.uint16)  # 0x64: valid digits, impossible date
    assert decode_bcd_timestamp(dark) is None
    assert decode_bcd_timestamp(np.full(14, 1234, dtype=np.uint16)) is None
    assert decode_bcd_timestamp(pixels[:10]) is None


def test_pulse_counting_from_frame_times():
    counted = count_missed_pulses([0, 1000, 2000, 4000, 5000, 8000], 1000.0)
    assert counted["missed_pulses"] == 3 and counted["irregular_intervals"] == 2
    assert counted["max_interval_periods"] == 3
    every_second = count_missed_pulses([0, 2000, 4000, 6010], 1000.0, divider=2)
    assert every_second["irregular_intervals"] == 0 and every_second["missed_pulses"] == 3
    assert count_missed_pulses([0, 1000, 1000], 1000.0)["nonpositive_intervals"] == 1
    assert default_heights(1000) == [40, 48, 52, 56, 60, 64]
    assert default_heights(500) == [80, 96, 104, 112, 120, 128]


def test_simulated_trigger_catches_every_pulse_only_for_short_rois(tmp_path):
    camera, _manager = _setup(tmp_path)
    camera.set_trigger_mode(TriggerMode.EXTERNAL_EXPOSURE_START)
    for rows, expected_periods in ((56, 1), (60, 2)):
        camera.set_roi((0, 1000, 256, 1000 + rows))
        images, metadata = camera.acquire_frames(5)
        times = [decode_bcd_timestamp(frame[0])[1] for frame in images]
        assert set(np.diff(times)) == {1000 * expected_periods}
        assert [decode_bcd_timestamp(frame[0])[0] for frame in images] == [m["frame_id"] for m in metadata]


# ---- triggered ROI test ---------------------------------------------------------------
def test_sweep_is_ascending_stops_at_first_failure_and_soaks_the_tallest_pass(tmp_path):
    camera, manager = _setup(tmp_path)
    rows_seen = []
    report = run_triggered_roi_test(manager, _config(include_soak=True), tmp_path / "data", disk_report=DISK,
                                    on_row=rows_seen.append)
    assert report["state"] == "complete", report["message"]
    heights = report["heights"]
    assert [h["rows"] for h in heights] == [40, 56, 60] == [r["rows"] for r in rows_seen]  # 64 never ran
    assert [h["passed"] for h in heights] == [True, True, False]
    assert "missed pulses" in heights[2]["fail_reasons"]
    sweep = [f for f in report["files"] if f["kind"] == "sweep"]
    assert len(sweep) == 6 and all(f["integrity"] == "VERIFIED" for f in sweep)
    assert all(f["timestamp_method"] == "camera_bcd" for f in sweep)
    assert [f["missed_pulses"] for f in sweep] == [0, 0, 0, 0, 39, 39]
    assert sweep[0]["captured_fps"] == pytest.approx(1000.0)
    assert sweep[4]["captured_fps"] == pytest.approx(500.0)
    summary = report["summary"]
    assert summary["tallest_passing_rows"] == 56 and summary["soak_passed"] is True
    soak = report["soak"]
    assert soak["rows"] == 56 and soak["files"] == 3 and soak["frames"] == 120 and soak["missed_pulses"] == 0
    assert soak["bytes"] >= 100 * 56 * 256 * 2
    assert summary["files_saved"] == 9  # every file kept: 3 heights x 2 repeats + 3 soak files
    assert report["disk_test"]["file"] == "disk_speed_test.json"
    # One MATLAB-readable report; NaN never appears (null instead).
    path = tmp_path / "data" / "triggered_roi_tests"
    saved = json.loads(next(path.rglob("triggered_roi_report.json")).read_text(encoding="utf-8"))
    assert saved["summary"]["tallest_passing_rows"] == 56 and "NaN" not in json.dumps(saved)
    # Raw pixels are saved as the camera produced them, timestamp pixels included.
    with h5py.File(sweep[0]["file"], "r") as h5:
        assert h5["images"].shape == (40, 40, 256) and h5.attrs["test_roi_rows"] == 40
        assert decode_bcd_timestamp(h5["images"][0, 0, :14]) is not None
    assert "Tallest passing height at 1000 Hz: 56 rows" in format_triggered_roi(report)
    _assert_restored(camera, manager, tmp_path)


def test_every_second_pulse_mode_passes_a_height_that_catches_every_2nd_pulse(tmp_path):
    camera, manager = _setup(tmp_path)
    report = run_triggered_roi_test(manager, _config(heights=(60,), repeats=1, every_second_pulse=True),
                                    tmp_path / "data", disk_report=DISK)
    assert report["heights"][0]["passed"], report["heights"][0]["fail_reasons"]
    assert report["files"][0]["captured_fps"] == pytest.approx(500.0)
    _assert_restored(camera, manager, tmp_path)


def test_no_trigger_stops_with_a_clear_message_and_records_nothing(tmp_path):
    camera, manager = _setup(tmp_path, pulse_rate_hz=None)
    report = run_triggered_roi_test(manager, _config(), tmp_path / "data", disk_report=DISK)
    assert report["state"] == "no trigger" and report["message"] == NO_TRIGGER_MESSAGE
    assert report["heights"] == [] and report["files"] == []
    assert not list((tmp_path / "data").rglob("*.h5*"))
    assert [p.name for p in (tmp_path / "data").rglob("*") if p.is_file()] == ["triggered_roi_report.json"]
    assert NO_TRIGGER_MESSAGE in format_triggered_roi(report)
    _assert_restored(camera, manager, tmp_path)


def test_exposure_that_does_not_fit_the_pulse_period_is_refused(tmp_path):
    camera, manager = _setup(tmp_path)
    camera.set_exposure_time(0.00098)  # 0.98 ms x 1.03 > 1 ms
    with pytest.raises(TriggeredRoiRefused, match="does not fit the 1.000 ms pulse period"):
        run_triggered_roi_test(manager, _config(), tmp_path / "data", disk_report=DISK)
    assert not (tmp_path / "data" / "triggered_roi_tests").exists()
    assert camera.get_trigger_mode() == TriggerMode.AUTO_SEQUENCE and camera.get_roi() == ORIGINAL_ROI
    # The same exposure fits when only every 2nd pulse is expected.
    triggered_roi.preflight(manager, _config(every_second_pulse=True), tmp_path / "data")


def test_too_little_disk_space_is_refused(tmp_path, monkeypatch):
    camera, manager = _setup(tmp_path)
    monkeypatch.setattr(triggered_roi.shutil, "disk_usage", lambda _path: Usage(10 * 2**30, 0, 2 * 2**30))
    with pytest.raises(TriggeredRoiRefused, match="only 2.0 GiB is free"):
        run_triggered_roi_test(manager, _config(), tmp_path / "data", disk_report=DISK)
    assert not (tmp_path / "data" / "triggered_roi_tests").exists()
    assert camera.get_roi() == ORIGINAL_ROI


def test_fifo_overflow_fails_the_height_cleanly_and_restores_settings(tmp_path):
    camera, manager = _setup(tmp_path, fifo_overflow_from_rows=56)
    report = run_triggered_roi_test(manager, _config(include_soak=True), tmp_path / "data", disk_report=DISK)
    assert report["state"] == "complete", report["message"]
    assert [h["passed"] for h in report["heights"]] == [True, False]
    assert report["heights"][1]["fifo_overflows"] == 1 and "FIFO overflow" in report["heights"][1]["fail_reasons"]
    assert report["soak"]["rows"] == 40  # the tallest height that passed
    _assert_restored(camera, manager, tmp_path)


def test_driver_lockout_ends_the_test_without_reconnecting(tmp_path):
    camera, manager = _setup(tmp_path, fifo_overflow_from_rows=56, lockout_on_overflow=True)
    report = run_triggered_roi_test(manager, _config(include_soak=True), tmp_path / "data", disk_report=DISK)
    assert report["state"] == "camera lockout" and "did not reconnect" in report["message"]
    assert report["soak"] is None and len(report["heights"]) == 2
    assert not report["restore"]["roi_restored"] and "unknown state" in report["restore"]["error"]
    assert camera.state_unknown and camera.is_connected  # left for the operator, as found
    assert camera.get_roi() == (0, 1052, 256, 1108)  # nothing sent after the lockout
    assert camera.get_trigger_mode() == TriggerMode.EXTERNAL_EXPOSURE_START
    assert manager.storage_dir == tmp_path / "data"


def test_stop_and_errors_restore_roi_and_trigger(tmp_path, monkeypatch):
    camera, manager = _setup(tmp_path)
    stop = []
    report = run_triggered_roi_test(manager, _config(include_soak=True), tmp_path / "data", disk_report=DISK,
                                    on_row=stop.append, abort_check=lambda: bool(stop))
    assert report["state"] == "stopped" and [h["rows"] for h in report["heights"]] == [40]
    assert report["soak"] is None
    _assert_restored(camera, manager, tmp_path)

    def broken(*_args, **_kwargs):
        raise RuntimeError("analysis failed")

    monkeypatch.setattr(triggered_roi, "analyze_file", broken)
    report = run_triggered_roi_test(manager, _config(), tmp_path / "data", disk_report=DISK)
    assert report["state"] == "error" and "analysis failed" in report["message"]
    assert report["restore"]["roi_restored"] and report["restore"]["trigger_restored"]
    _assert_restored(camera, manager, tmp_path)


def test_without_camera_timestamps_the_host_clock_estimate_never_passes(tmp_path):
    camera, manager = _setup(tmp_path, timestamp_in_image=False)
    report = run_triggered_roi_test(manager, _config(heights=(40,), repeats=1), tmp_path / "data", disk_report=DISK)
    row = report["files"][0]
    assert row["timestamp_method"] == "host_clock_count" and row["integrity"] == "VERIFIED"
    assert not row["passed"] and "host-clock estimate only" in row["fail_reasons"]
    _assert_restored(camera, manager, tmp_path)


def test_without_a_disk_result_no_height_passes_and_a_width_is_not_suggested(tmp_path):
    camera, manager = _setup(tmp_path)
    report = run_triggered_roi_test(manager, _config(heights=(40,), repeats=1, include_soak=True),
                                    tmp_path / "data", disk_report=None)
    assert report["heights"][0]["fail_reasons"].endswith("no disk speed test result")
    assert report["summary"]["tallest_passing_rows"] is None and report["soak"] is None
    assert report["summary"]["narrower_width"] is None and report["disk_test"] is None


def test_slow_disk_suggests_a_narrower_width(tmp_path):
    camera, manager = _setup(tmp_path)
    slow = {**DISK, "summary": {"sustained_mb_s": 10.0}}  # 40 rows x 256 px at 1 kHz is 20.5 MB/s
    report = run_triggered_roi_test(manager, _config(heights=(40,), repeats=1), tmp_path / "data", disk_report=slow)
    assert "disk 10 MB/s < 1.5 x data rate" in report["heights"][0]["fail_reasons"]
    width = report["summary"]["narrower_width"]
    assert width["rows"] == 40 and width["max_width_px"] == 80  # 10e6 / 1.5 / (40 * 2 * 1000) = 83 -> step 4
    _assert_restored(camera, manager, tmp_path)


# ---- disk speed test ----------------------------------------------------------------
@pytest.fixture
def plenty_of_space(monkeypatch):
    """Report 500 GiB free so the disk tests do not depend on the CI drive."""
    monkeypatch.setattr(disk_speed.shutil, "disk_usage", lambda _path: Usage(1000 * 2**30, 0, 500 * 2**30))


def test_disk_test_measures_and_deletes_only_its_own_scratch_file(tmp_path, plenty_of_space):
    folder = disk_speed.disk_test_folder(tmp_path)
    folder.mkdir()
    neighbour = folder / "disk_speed_scratch_19990101_000000_1.tmp"  # same pattern, not ours
    neighbour.write_bytes(b"keep")
    (tmp_path / "data.h5").write_bytes(b"keep")
    report = disk_speed.run_disk_speed_test(tmp_path, 3 * 2**20, roi=(0, 1052, 256, 1108),
                                            chunk_bytes=64 * 2**10, fsync_every_bytes=2**20)
    assert report["state"] == "complete" and report["summary"]["scratch_deleted"]
    assert len(report["samples"]) == 3 and report["summary"]["bytes_written"] == 3 * 2**20
    assert report["summary"]["sustained_mb_s"] > 0
    assert [c["mode"] for c in report["camera_comparison"]][0] == "triggered 1000 Hz, every pulse"
    assert report["camera_comparison"][0]["data_mb_s"] == pytest.approx(256 * 56 * 2 * 1000 / 1e6)
    assert not os.path.exists(report["settings"]["scratch_file"])
    assert neighbour.read_bytes() == b"keep" and (tmp_path / "data.h5").read_bytes() == b"keep"
    assert sorted(p.name for p in folder.iterdir()) == sorted([neighbour.name, os.path.basename(report["report_file"])])
    latest = disk_speed.latest_disk_report(tmp_path, drive=report["settings"]["drive"])
    assert latest["report_file"] == report["report_file"]
    assert disk_speed.latest_disk_report(tmp_path, drive="Q:\\") is None
    assert "sustained" in disk_speed.format_disk_report(report)


def test_disk_test_deletes_its_scratch_file_on_stop_and_on_error(tmp_path, monkeypatch, plenty_of_space):
    calls = []
    report = disk_speed.run_disk_speed_test(tmp_path, 4 * 2**20, roi=(0, 0, 256, 56), chunk_bytes=64 * 2**10,
                                            fsync_every_bytes=2**20,
                                            abort_check=lambda: calls.append(1) or len(calls) > 20)
    assert report["state"] == "stopped" and report["summary"]["scratch_deleted"]
    assert not os.path.exists(report["settings"]["scratch_file"])

    real_fsync, failures = os.fsync, []

    def failing_fsync(descriptor):
        if not failures:  # the scratch file's first fsync fails; the report's fsync works
            failures.append(descriptor)
            raise OSError("simulated disk error")
        real_fsync(descriptor)

    monkeypatch.setattr(disk_speed.os, "fsync", failing_fsync)
    report = disk_speed.run_disk_speed_test(tmp_path, 4 * 2**20, roi=(0, 0, 256, 56), chunk_bytes=64 * 2**10,
                                            fsync_every_bytes=2**20)
    assert report["state"] == "error" and "simulated disk error" in report["error"]
    assert report["summary"]["scratch_deleted"] and not os.path.exists(report["settings"]["scratch_file"])
    assert os.path.exists(report["report_file"])
    assert disk_speed.latest_disk_report(tmp_path) is None  # stopped and failed runs never count
    assert not list(disk_speed.disk_test_folder(tmp_path).glob("*.tmp"))


def test_disk_test_refuses_without_free_space_and_sizes_from_ram(tmp_path, monkeypatch):
    monkeypatch.setattr(disk_speed.shutil, "disk_usage", lambda _path: Usage(100 * 2**30, 0, 15 * 2**30))
    size = disk_speed.default_test_bytes(tmp_path, ram_bytes=2**30)
    assert size["total_bytes"] == 2 * 2**30 and not size["capped"] and size["margin_bytes"] == 10 * 2**30
    assert disk_speed.default_test_bytes(tmp_path, ram_bytes=4 * 2**30)["total_bytes"] == 5 * 2**30  # capped
    with pytest.raises(disk_speed.DiskSpeedRefused, match="only 15.0 GiB is free"):
        disk_speed.run_disk_speed_test(tmp_path, 15 * 2**30, roi=(0, 0, 256, 56))
    assert not list(disk_speed.disk_test_folder(tmp_path).glob("*"))


# ---- Tests dialog tabs ----------------------------------------------------------------
def _window(qtbot, tmp_path, camera):
    pytest.importorskip("pytestqt")
    from hhg_control.gui.camera.camera_panel import CameraMainWindow
    from tests.fakes.window import connect_window

    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.txt_storage_dir.setText(str(tmp_path))
    window.spn_roi_x0.setValue(800)
    window.spn_roi_x1.setValue(1056)
    window.spn_roi_y0.setValue(1052)
    window.spn_roi_y1.setValue(1108)
    connect_window(qtbot, window, camera)
    window._open_scan_phase_tests()
    return window, window._phase_dialog


def _yes(monkeypatch):
    from hhg_control.gui.camera import saving_tests

    monkeypatch.setattr(saving_tests.QMessageBox, "question",
                        lambda *args, **kwargs: saving_tests.QMessageBox.StandardButton.Yes)
    shown = []
    monkeypatch.setattr(saving_tests.QMessageBox, "information", lambda *args: shown.append(args[-1]))
    monkeypatch.setattr(saving_tests.QMessageBox, "warning", lambda *args: shown.append(args[-1]))
    return shown


def test_disk_tab_runs_one_test_and_the_triggered_tab_sees_its_result(qtbot, tmp_path, monkeypatch,
                                                                     plenty_of_space):
    camera = SimulatedTriggerCamera()
    camera.connect()
    window, dialog = _window(qtbot, tmp_path, camera)
    _yes(monkeypatch)
    tabs = dialog.saving_tests
    assert "No disk speed test" in tabs.lbl_disk_status.text()
    tabs.spn_disk_gib.setValue(0.002)
    tabs.btn_disk.click()
    assert tabs.btn_disk.text() == "Stop disk test" and dialog.is_busy()
    qtbot.waitUntil(lambda: tabs.disk_task is None, timeout=30000)
    assert "Disk test complete: sustained" in tabs.txt_disk_result.toPlainText()
    assert "Disk test used:" in tabs.lbl_disk_status.text()
    assert not list((tmp_path / "disk_speed_tests").glob("*.tmp"))
    tabs.rad_500.setChecked(True)
    assert tabs.txt_trig_heights.text() == "80, 96, 104, 112, 120, 128"
    tabs.rad_1000.setChecked(True)
    assert tabs.txt_trig_heights.text() == "40, 48, 52, 56, 60, 64"


def test_triggered_tab_refuses_without_a_disk_test_and_runs_with_one(qtbot, tmp_path, monkeypatch):
    camera = SimulatedTriggerCamera()
    camera.connect()
    window, dialog = _window(qtbot, tmp_path, camera)
    camera.set_exposure_time(0.0005)
    shown = _yes(monkeypatch)
    tabs = dialog.saving_tests
    tabs.txt_trig_heights.setText("60, 40")
    tabs.spn_trig_frames.setValue(20)
    tabs.spn_trig_repeats.setValue(1)
    tabs.chk_soak.setChecked(False)
    tabs.btn_triggered.click()
    assert shown and "Run the disk speed test first" in shown[-1] and window.active_scan_task is None
    # A real disk test, but with a fixed speed: on a busy PC the measured one can drop below
    # the 31 MB/s that 40 rows need, and the sweep then rightly stops at the first height.
    summary = disk_speed._summary
    monkeypatch.setattr(disk_speed, "_summary", lambda *args: {**summary(*args), "sustained_mb_s": 5000.0})
    disk_speed.run_disk_speed_test(tmp_path, 2**20, roi=(800, 1052, 1056, 1108), chunk_bytes=64 * 2**10)
    roi_before, trigger_before = camera.get_roi(), camera.get_trigger_mode()
    tabs.btn_triggered.click()
    assert not tabs.btn_triggered.isEnabled()
    # The button has its own handler for the worker's end, which can run a moment after the window's.
    qtbot.waitUntil(lambda: window.active_scan_task is None and tabs.btn_triggered.isEnabled()
                    and "Triggered ROI test complete" in dialog.lbl_result.text(), timeout=60000)
    assert tabs.triggered_table.rowCount() == 2
    assert [tabs.triggered_table.item(i, 0).text() for i in range(2)] == ["40", "60"]
    assert [tabs.triggered_table.item(i, 1).text() for i in range(2)] == ["True", "False"]
    assert "Tallest passing height at 1000 Hz: 40 rows x 256 px" in dialog.lbl_result.text()
    assert camera.get_roi() == roi_before and camera.get_trigger_mode() == trigger_before
    assert tabs.btn_triggered.isEnabled()
    assert len(list((tmp_path / "triggered_roi_tests").rglob("triggered_roi_report.json"))) == 1


def test_disk_tab_stress_button_runs_and_cleans_up(qtbot, tmp_path, monkeypatch, plenty_of_space):
    camera = SimulatedTriggerCamera()
    camera.connect()
    window, dialog = _window(qtbot, tmp_path, camera)
    _yes(monkeypatch)
    tabs = dialog.saving_tests
    tabs.spn_disk_gib.setValue(0.002)
    tabs.btn_stress.click()
    assert tabs.btn_stress.text() == "Stop stress test" and not tabs.btn_disk.isEnabled() and dialog.is_busy()
    qtbot.waitUntil(lambda: tabs.disk_task is None, timeout=30000)
    text = tabs.txt_disk_result.toPlainText()
    assert text.startswith("Stress test ") and "all verified: True" in text
    assert tabs.btn_disk.isEnabled() and tabs.btn_stress.text() == "Run stress test"
    assert not list((tmp_path / "disk_speed_tests").glob("disk_stress_scratch_*"))
    assert "No disk speed test" in tabs.lbl_disk_status.text()  # a stress run is not a speed result


def test_disk_tests_and_measurements_never_overlap(qtbot, tmp_path, monkeypatch, plenty_of_space):
    camera = SimulatedTriggerCamera()
    camera.connect()
    window, dialog = _window(qtbot, tmp_path, camera)
    shown = _yes(monkeypatch)
    tabs = dialog.saving_tests
    window._paused_step = 0  # a paused, resumable scan
    tabs.btn_stress.click()
    tabs.btn_disk.click()
    assert tabs.disk_task is None and len(shown) == 2 and "Finish or cut" in shown[0]
    window._paused_step = None

    from hhg_control.gui.camera import camera_panel

    monkeypatch.setattr(camera_panel.QMessageBox, "information", lambda *args: shown.append(args[-1]))
    tabs.disk_task = object()  # a disk test is running
    try:
        assert "disk test" in window._benchmark_busy_reason()
        window._toggle_measurement_scan()
        assert window.active_scan_task is None and "disk test" in shown[-1]
    finally:
        tabs.disk_task = None


@pytest.mark.parametrize("capacity, percent", [(1000, 1.0), (40, 20.0)])
def test_queue_fill_is_judged_against_a_queue_reduced_for_lack_of_memory(capacity, percent):
    """1 batch of 8 bytes: 1 % of the 800-byte budget, but 20 % of a queue cut to 40 bytes."""
    from types import SimpleNamespace
    timing = {"reader": {"peak_pending_batches": 1, "capacity_bytes": capacity, "wanted_capacity_bytes": 800}}
    row = triggered_roi._file_row("sweep", 1, (0, 0, 1, 1), 1, None, timing, 4, None, None,
                                  SimpleNamespace(writer_queue_byte_budget=800), _config(), None)
    assert row["queue_peak_pct"] == percent
    assert row["queue_capacity_bytes"] == capacity
