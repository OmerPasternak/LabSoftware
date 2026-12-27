"""Camera-window TC motor group and Tests-window motor scans, with the fake camera and motor."""

import json
import threading
import types

import h5py
import pytest

pytest.importorskip("pytestqt")

from hhg_control.camera.drivers.base_camera import TriggerMode
from tests.fakes.camera import MockPcoCamera
from tests.fakes.motor import SIMULATED_SCAN_MOTOR_LIMITS, MockMotor
from tests.fakes.window import connect_window
from hhg_control.gui.camera.camera_panel import CameraMainWindow
import hhg_control.gui.camera.camera_panel as camera_panel
from hhg_control.tc_motor.drivers.base import MotorStatus
from hhg_control.tc_motor.lab_settings import MOTOR_SETTLE_S
from hhg_control.tc_motor.sequencer import MotorSequencer


def _connected_window(qtbot, tmp_path):
    """Window connected to the fake camera; the fake motor connects with it."""
    camera = MockPcoCamera()
    camera.connect()
    camera.set_exposure_time(0.001)
    camera.set_roi((800, 1052, 1056, 1108))
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.txt_storage_dir.setText(str(tmp_path))
    window.spn_roi_x0.setValue(800)
    window.spn_roi_x1.setValue(1056)
    window.spn_roi_y0.setValue(1052)
    window.spn_roi_y1.setValue(1108)
    connect_window(qtbot, window, camera)
    return window


def _disconnect_motor(qtbot, window):
    window._disconnect_motor()
    qtbot.waitUntil(lambda: window.motor is None and window.active_motor_task is None, timeout=5000)


def test_motor_connects_with_camera(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    assert window.motor is not None
    assert window.lbl_motor_status.text() == "5.0000"
    assert not window.btn_motor_connect.isEnabled()  # retry only after a failed connection
    window._on_camera_disconnected()
    qtbot.waitUntil(lambda: window.motor is None and window.active_motor_task is None, timeout=5000)


def test_start_opens_at_the_motor_position(qtbot, tmp_path, monkeypatch):
    """Start used to open at 0, so a measurement could be taken away from the motor's position."""
    window = _connected_window(qtbot, tmp_path)  # the fake motor stands at 5 mm
    assert window.spn_start_val.value() == 5.0
    assert window.spn_end_val.value() == pytest.approx(5.0 + 9 * 0.05)  # Step and Steps unchanged
    assert window.motor.snapshot().position_mm == pytest.approx(5.0)  # connecting moved nothing
    # Another program may move the motor in between: the next GO reads it again.
    _disconnect_motor(qtbot, window)
    moved = MotorSequencer(MockMotor(SIMULATED_SCAN_MOTOR_LIMITS, initial_position_mm=7.25))
    moved.connect()
    monkeypatch.setattr(camera_panel, "create_scan_motor", lambda: moved)
    window._connect_motor()
    qtbot.waitUntil(lambda: window.motor is moved and window.active_motor_task is None, timeout=5000)
    assert window.spn_start_val.value() == 7.25


@pytest.mark.parametrize("box, value", [("spn_start_val", 12.0), ("spn_end_val", 13.5)])
def test_a_range_typed_before_the_motor_connects_is_kept(qtbot, tmp_path, box, value):
    window = CameraMainWindow()
    qtbot.addWidget(window)
    getattr(window, box).setValue(value)
    typed = window.spn_start_val.value(), window.spn_step_size.value(), window.spn_end_val.value()
    camera = MockPcoCamera()
    camera.connect()
    connect_window(qtbot, window, camera)
    assert (window.spn_start_val.value(), window.spn_step_size.value(), window.spn_end_val.value()) == typed


def test_reconnecting_keeps_the_range_of_a_paused_measurement(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    window._paused_step = 2
    window._open_start_at_motor(9.0)
    assert window.spn_start_val.value() == 5.0


def _wait_motor_idle(qtbot, window):
    qtbot.waitUntil(lambda: window.active_motor_task is None, timeout=15000)


def test_motor_group_moves_and_steps_with_position_readback(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    assert window.btn_motor_move.isEnabled() and window.btn_motor_plus.isEnabled()
    window.spn_motor_target.setValue(5.5)
    window.btn_motor_move.click()
    assert not window.btn_motor_move.isEnabled()  # one motor command at a time
    _wait_motor_idle(qtbot, window)
    assert window.lbl_motor_status.text() == "5.5000"
    window.spn_motor_step.setValue(0.01)
    window.btn_motor_plus.click()
    _wait_motor_idle(qtbot, window)
    assert window.lbl_motor_status.text() == "5.5100"
    window.btn_motor_minus.click()
    window.btn_motor_minus.click()  # ignored: the first step is still running
    _wait_motor_idle(qtbot, window)
    assert window.lbl_motor_status.text() == "5.5000"
    assert window.motor.snapshot().position_mm == pytest.approx(5.5, abs=1e-6)
    assert window.btn_motor_move.isEnabled()


@pytest.mark.parametrize("target", [0.0, 40.0, -1.0, 45.0])
def test_target_at_or_past_an_end_shows_a_message_and_does_not_move(qtbot, tmp_path, monkeypatch, target):
    window = _connected_window(qtbot, tmp_path)
    messages = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: messages.append(args[-1]))
    monkeypatch.setattr(window.motor.driver, "move_to", lambda *_: pytest.fail("a move was sent"))
    window.spn_motor_target.setValue(target)
    assert window.spn_motor_target.value() == target  # it can be typed, so the message can explain
    window.btn_motor_move.click()
    assert messages == ["Choose a value between 0 and 40"]
    assert window.active_motor_task is None and not window.motor.stop_requested
    assert window.btn_motor_move.isEnabled()


@pytest.mark.parametrize("target", [0.0001, 0.05, 0.1])
def test_targets_just_above_zero_are_allowed(qtbot, tmp_path, target):
    window = _connected_window(qtbot, tmp_path)
    window._move_motor(target_mm=1.0)
    _wait_motor_idle(qtbot, window)
    window.spn_motor_target.setValue(target)
    window.btn_motor_move.click()
    _wait_motor_idle(qtbot, window)
    assert window.motor.snapshot().position_mm == pytest.approx(target, abs=1e-6)
    messages = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(camera_panel.QMessageBox, "warning", lambda *args: messages.append(args[-1]))
        window._move_motor(delta_mm=-0.2)  # a step past 0
    assert messages == ["Choose a value between 0 and 40"] and window.active_motor_task is None


def test_motor_move_controls_need_a_connected_idle_motor(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    _disconnect_motor(qtbot, window)
    for control in window._motor_move_controls:
        assert not control.isEnabled()
    assert window.lbl_motor_state.text().startswith("Not connected")


def test_manual_move_clears_a_stop_latched_by_an_earlier_failure(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    window.motor.request_stop()
    assert window.motor.stop_requested
    window._move_motor(target_mm=5.2)
    _wait_motor_idle(qtbot, window)
    assert not window.motor.stop_requested
    assert window.lbl_motor_status.text() == "5.2000"
    assert "latched STOP was acknowledged" in window.txt_activity_log.toPlainText()


def test_paused_scan_blocks_manual_moves(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    window._paused_step = 2  # as after 'Stop Measurement' mid-scan
    window._refresh_motor_controls()
    assert not window.btn_motor_move.isEnabled()
    window._move_motor(target_mm=6.0)
    assert window.active_motor_task is None
    window._clear_paused_scan()
    assert window.btn_motor_move.isEnabled()


def test_failed_manual_move_is_reported_without_moving(qtbot, tmp_path, monkeypatch):
    window = _connected_window(qtbot, tmp_path)
    monkeypatch.setattr(window.motor.driver, "move_to",
                        lambda *_: (_ for _ in ()).throw(RuntimeError("no reply")))
    window._move_motor(target_mm=6.0)
    _wait_motor_idle(qtbot, window)
    assert "move failed" in window.lbl_motor_state.text()
    assert "[MOTOR ERROR] Move motor" in window.txt_activity_log.toPlainText()
    assert window.motor.snapshot().position_mm == pytest.approx(5.0, abs=1e-6)


def test_disconnect_waits_for_a_running_manual_move(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    window._move_motor(target_mm=7.0)
    assert window.active_motor_task is not None
    window._on_camera_disconnected()
    qtbot.waitUntil(lambda: window.motor is None and window.active_motor_task is None, timeout=15000)
    assert "Disconnect waits" in window.txt_activity_log.toPlainText()


@pytest.mark.parametrize("run", ["_run_benchmark", "_run_long_scan"])
def test_motor_scan_needs_a_yes_before_any_motion(qtbot, tmp_path, monkeypatch, run):
    window = _connected_window(qtbot, tmp_path)
    questions = []

    def answer(*args, **kwargs):
        questions.append(args[2])
        return camera_panel.QMessageBox.StandardButton.No

    monkeypatch.setattr(camera_panel.QMessageBox, "question", answer)
    # The long scan's disk check needs a few GB; the answer must not depend on this PC's drive.
    monkeypatch.setattr(camera_panel.shutil, "disk_usage", lambda _p: type("U", (), {"free": 10**13})())
    dispatched = []
    window.motor.driver.move_to = dispatched.append
    window._open_scan_phase_tests()
    getattr(window._phase_dialog, run)()
    assert len(questions) == 1 and "The TC motor will move" in questions[0]
    assert window.active_scan_task is None and not list(tmp_path.rglob("*.h5"))
    assert dispatched == []
    assert "Cancelled before any motion" in window.txt_activity_log.toPlainText()


@pytest.mark.parametrize("run", ["_run_benchmark", "_run_long_scan"])
def test_motor_scan_without_motor_is_blocked_before_recording(qtbot, tmp_path, monkeypatch, run):
    window = _connected_window(qtbot, tmp_path)
    _disconnect_motor(qtbot, window)
    shown = []
    monkeypatch.setattr(camera_panel.QMessageBox, "information", lambda *args: shown.append(args[2]))
    window._open_scan_phase_tests()
    getattr(window._phase_dialog, run)()
    assert window.active_scan_task is None
    assert shown and "motor is not connected" in shown[0]
    assert not list(tmp_path.rglob("*.h5"))


def test_benchmark_past_the_motor_limit_is_refused_before_any_folder(qtbot, tmp_path, monkeypatch):
    window = _connected_window(qtbot, tmp_path)
    shown = []
    monkeypatch.setattr(camera_panel.QMessageBox, "information", lambda *args: shown.append(args[2]))
    monkeypatch.setattr(camera_panel.QMessageBox, "question",
                        lambda *args, **kwargs: pytest.fail("must refuse before asking to start"))
    window.txt_file_header.setText("Endpoint")
    window._open_scan_phase_tests()
    dialog = window._phase_dialog
    dialog.txt_steps.setText("20000")  # µm: from 5 mm, the third setpoint is 45 mm
    dialog.spn_steps_per_run.setValue(3)
    dialog._run_benchmark()
    assert shown and "outside the motor limits" in shown[0]
    assert window.active_scan_task is None
    assert not (tmp_path / "Endpoint").exists()


def test_benchmark_button_fills_table_and_saves_results(qtbot, tmp_path, monkeypatch):
    window = _connected_window(qtbot, tmp_path)
    monkeypatch.setattr(camera_panel.QMessageBox, "question",
                        lambda *args, **kwargs: camera_panel.QMessageBox.StandardButton.Yes)
    window.txt_file_header.setText("Bench")
    window._open_scan_phase_tests()
    dialog = window._phase_dialog
    dialog.txt_steps.setText("0, 10")
    dialog.txt_exposures.setText("1")
    dialog.txt_frames.setText("2")
    dialog.spn_steps_per_run.setValue(2)
    dialog.chk_triggered.setChecked(False)
    assert "2 scans" in dialog.lbl_estimate.text()
    shown = []
    show = window._show_motor_status
    monkeypatch.setattr(window, "_show_motor_status",
                        lambda status=None, note="": (show(status, note), shown.append(window.lbl_motor_status.text())))
    dialog._run_benchmark()
    qtbot.waitUntil(lambda: window.active_scan_task is None
                    and "Benchmark complete" in dialog.lbl_result.text(), timeout=60000)
    assert len(set(shown)) > 3, shown  # more than the start and the two setpoints: live during the moves
    assert dialog.table.rowCount() == 2
    folder = tmp_path / "Bench"
    report = json.loads((folder / "benchmark_report.json").read_text(encoding="utf-8"))
    rows = report["runs"]
    assert [row["status"] for row in rows] == ["ok", "ok"]
    assert [row["step_um"] for row in rows] == [0.0, 10.0]
    assert all(row["average_fps"] > 0 for row in rows)
    assert len(report["steps"]) == 4
    assert "benchmark_report.json" in dialog.lbl_result.text()
    files = sorted(folder.rglob("*.h5"))
    assert len(files) == 4  # every step file is kept, one subfolder per scan
    for path in files:
        with h5py.File(path, "r") as h5f:
            setpoint = h5f.attrs["motor_setpoint_mm"]
            assert h5f.attrs["motor_settle_s"] == MOTOR_SETTLE_S  # one lab-wide value, not a GUI field
            assert h5f.attrs["motor_source"] == "physical"
            assert h5f.attrs["motor_position_before_acquisition_mm"] == pytest.approx(setpoint, abs=1e-3)
            assert h5f.attrs["motor_position_after_acquisition_mm"] == pytest.approx(setpoint, abs=1e-3)
    assert setpoint == pytest.approx(5.01)  # last step of the 10 µm run
    assert window.txt_activity_log.toPlainText().count("[MOTOR] Step") == 4
    _wait_motor_idle(qtbot, window)
    assert window.lbl_motor_status.text() == "5.0100"
    assert window.camera.get_trigger_mode() == TriggerMode.AUTO_SEQUENCE


def test_settle_test_button_reports_a_recommendation(qtbot, tmp_path, monkeypatch):
    window = _connected_window(qtbot, tmp_path)
    monkeypatch.setattr(camera_panel.QMessageBox, "question",
                        lambda *args, **kwargs: camera_panel.QMessageBox.StandardButton.Yes)
    window._open_scan_phase_tests()
    dialog = window._phase_dialog
    dialog.txt_settle_steps.setText("1, 10")
    dialog.spn_settle_repeats.setValue(1)
    dialog.spn_settle_window.setValue(0.5)
    dialog._toggle_settle_test()
    assert dialog.btn_settle.text() == "Stop settle test"
    qtbot.waitUntil(lambda: window.active_motor_task is None
                    and "Recommended settle time" in dialog.lbl_result.text(), timeout=30000)
    assert "0.00 s" in dialog.lbl_result.text()  # the fake stage does not ring
    assert list((tmp_path / "settle_time_tests").glob("settle_test_*.json"))
    assert dialog.btn_settle.text() == "Find settle time"
    assert window.active_scan_task is None


def test_tests_dialog_has_one_tab_per_test(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    window._open_scan_phase_tests()
    dialog = window._phase_dialog
    assert [dialog.tabs.tabText(i) for i in range(dialog.tabs.count())] == [
        "1. ROI speed", "2. Benchmark", "3. Motor settle", "4. Saved data",
        "Disk speed", "Triggered ROI"]
    assert dialog.chk_free.isChecked() and not dialog.chk_triggered.isChecked()


def test_roi_speed_button_fills_its_table_and_restores_the_roi(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    before = window.camera.get_roi()
    window._open_scan_phase_tests()
    dialog = window._phase_dialog
    dialog.txt_roi_rows.setText("64, 32")
    dialog.spn_roi_frames.setValue(12)
    dialog._run_roi_speed()
    assert not dialog.btn_roi_speed.isEnabled()
    qtbot.waitUntil(lambda: window.active_scan_task is None
                    and "ROI speed test complete" in dialog.lbl_result.text(), timeout=30000)
    assert dialog.roi_table.rowCount() == 2 and dialog.roi_table.item(0, 0).text() == "64"
    assert window.camera.get_roi() == before
    assert dialog.btn_roi_speed.isEnabled()
    assert not list(tmp_path.rglob("*.h5"))


def test_saved_data_buttons_report_on_a_folder(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    window._open_scan_phase_tests()
    dialog = window._phase_dialog
    dialog.txt_data_folder.setText(str(tmp_path))
    dialog._run_pixel_diagnosis()
    qtbot.waitUntil(lambda: dialog.analysis_task is None
                    and "No steps with FAILED" in dialog.txt_data_result.toPlainText(), timeout=10000)
    dialog._run_camera_settle_check()
    qtbot.waitUntil(lambda: dialog.analysis_task is None
                    and "no motor-scan steps" in dialog.txt_data_result.toPlainText(), timeout=10000)


def test_long_scan_button_runs_the_preset_after_a_disk_check(qtbot, tmp_path, monkeypatch):
    import hhg_control.scan.benchmark as benchmark

    window = _connected_window(qtbot, tmp_path)
    questions = []

    def answer(*args, **kwargs):
        questions.append(args[2])
        return camera_panel.QMessageBox.StandardButton.Yes

    monkeypatch.setattr(camera_panel.QMessageBox, "question", answer)
    monkeypatch.setattr(benchmark, "LONG_SCAN_STEPS", 2)
    monkeypatch.setattr(benchmark, "LONG_SCAN_FRAMES", 3)
    window.txt_file_header.setText("Long")
    window._open_scan_phase_tests()
    dialog = window._phase_dialog
    assert [dialog.cmb_long_step.itemData(i) for i in range(dialog.cmb_long_step.count())] == [0, 10, 100]
    dialog._run_long_scan()
    assert not dialog.btn_long_scan.isEnabled() and not dialog.btn_benchmark.isEnabled()
    qtbot.waitUntil(lambda: window.active_scan_task is None
                    and "Long scan complete" in dialog.lbl_result.text(), timeout=60000)
    assert "GB" in questions[0] and "Expected duration" in questions[0]
    report = json.loads((tmp_path / "Long" / "long_scan_report.json").read_text(encoding="utf-8"))
    assert report["preset"] == "long_scan" and len(report["steps"]) == 2
    assert report["runs"][0]["trigger"] == "free"
    assert dialog.btn_long_scan.isEnabled()


def test_long_scan_refuses_without_enough_free_disk(qtbot, tmp_path, monkeypatch):
    import hhg_control.scan.benchmark as benchmark

    window = _connected_window(qtbot, tmp_path)
    shown = []
    monkeypatch.setattr(camera_panel.QMessageBox, "information", lambda *args, **kwargs: shown.append(args[2]))
    monkeypatch.setattr(camera_panel.QMessageBox, "question",
                        lambda *a, **k: pytest.fail("must refuse before asking to start"))
    monkeypatch.setattr(benchmark.shutil, "disk_usage", lambda _p: type("U", (), {"free": 10**6})())
    window._open_scan_phase_tests()
    window._phase_dialog._run_long_scan()
    assert shown and "free" in shown[0] and "1.2" in shown[0]
    assert window.active_scan_task is None


def _shift_stage(window, position_mm):
    """Move the fake stage without the program, as creep or a knob would."""
    window.motor.driver._position = position_mm


def test_position_updates_while_idle_and_in_live_view(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    _shift_stage(window, 5.0123)
    qtbot.waitUntil(lambda: window.lbl_motor_status.text() == "5.0123", timeout=5000)
    window._start_live()
    qtbot.waitUntil(lambda: window._frame_count >= 1, timeout=5000)
    _shift_stage(window, 5.0456)
    qtbot.waitUntil(lambda: window.lbl_motor_status.text() == "5.0456", timeout=5000)
    assert window._is_live_active
    window._stop_live()
    qtbot.waitUntil(lambda: window.active_live_task is None, timeout=5000)


def test_move_waits_for_a_running_position_read(qtbot, tmp_path, monkeypatch):
    """A click during a refresh must move, not fail with 'another operation is active'."""
    window = _connected_window(qtbot, tmp_path)
    reading, release, snapshot = threading.Event(), threading.Event(), window.motor.snapshot

    def slow_snapshot():
        with window.motor._operation():  # as the real read: it owns the motor meanwhile
            reading.set()
            assert release.wait(5)
        return snapshot()

    monkeypatch.setattr(window.motor, "snapshot", slow_snapshot)
    try:
        qtbot.waitUntil(reading.is_set, timeout=5000)
        window._move_motor(target_mm=5.5)
        assert window.active_motor_task is not None
    finally:
        release.set()
    _wait_motor_idle(qtbot, window)
    assert "[MOTOR ERROR]" not in window.txt_activity_log.toPlainText()
    assert window.motor.driver.get_position() == pytest.approx(5.5)


def test_failed_refresh_is_logged_once_and_a_move_restarts_it(qtbot, tmp_path, monkeypatch):
    window = _connected_window(qtbot, tmp_path)
    calls = []

    def broken():
        calls.append(1)
        raise RuntimeError("no reply")

    with monkeypatch.context() as patch:
        patch.setattr(window.motor, "snapshot", broken)
        qtbot.waitUntil(lambda: "Position no longer updates" in window.txt_activity_log.toPlainText(), timeout=5000)
        qtbot.wait(1200)
        assert len(calls) == 1
    assert "not updating" in window.lbl_motor_state.text()
    window._move_motor(target_mm=5.2)
    _wait_motor_idle(qtbot, window)
    _shift_stage(window, 5.2111)
    qtbot.waitUntil(lambda: window.lbl_motor_status.text() == "5.2111", timeout=5000)


def test_refresh_never_touches_the_motor_during_a_scan(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    window._motor_poll_timer.stop()
    qtbot.waitUntil(lambda: window._motor_poll_task is None, timeout=5000)
    window.active_scan_task = types.SimpleNamespace(isRunning=lambda: False)
    window._poll_motor_position()
    assert window._motor_poll_task is None
    window.active_scan_task = None


@pytest.mark.parametrize("status", [
    MotorStatus(None, "Positioner error 0x0010", "0F", 0x10, False, False),
    MotorStatus(None, "Unexpected state/reference change (0A)", "0A", 0, False, False),
])
def test_motor_fault_found_by_the_refresh_is_shown(qtbot, tmp_path, monkeypatch, status):
    """The driver reports a latched fault as a status without mm, not as an exception."""
    window = _connected_window(qtbot, tmp_path)
    monkeypatch.setattr(window.motor, "snapshot", lambda: status)
    qtbot.waitUntil(lambda: status.state in window.txt_activity_log.toPlainText(), timeout=5000)
    assert "reconnect the motor" in window.txt_activity_log.toPlainText()
    assert "not updating" in window.lbl_motor_state.text()
    qtbot.wait(1200)
    assert window.txt_activity_log.toPlainText().count("Position no longer updates") == 1
