"""Camera-window TC motor scans with the simulated camera and simulated motor."""

import csv

import h5py
import pytest

pytest.importorskip("pytestqt")

from hhg_control.camera.drivers.base_camera import TriggerMode
from hhg_control.camera.drivers.mock_camera import MockPcoCamera
from hhg_control.gui.camera.camera_panel import CameraMainWindow
import hhg_control.gui.camera.camera_panel as camera_panel
from hhg_control.tc_motor.lab_settings import MOTOR_SETTLE_S


def _connected_window(qtbot, tmp_path):
    """Window after a simulated camera connection; the simulated motor connects with it."""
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
    window._on_camera_connected(camera, True, 0.0)
    return window


def test_motor_connects_with_camera_from_the_same_source(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    assert window.motor is not None and window._motor_source == "simulated"
    assert "5.0000 mm" in window.lbl_motor_status.text()
    assert not window.btn_motor_connect.isEnabled()  # retry only after a failed connection
    window._on_camera_disconnected()
    assert window.motor is None


def test_motor_scan_saves_readbacks_in_a_folder_named_after_the_measurement(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    window.cmb_scan_axis.setCurrentIndex(window.cmb_scan_axis.findData("tc_motor"))
    assert window.txt_scan_param.isReadOnly()
    window.txt_file_header.setText("Delay scan A")
    window.spn_frames.setValue(2)
    window.spn_num_steps.setValue(3)
    window.spn_start_val.setValue(5.0)
    window.spn_step_size.setValue(0.01)
    for expected_folder in ("Delay_scan_A", "Delay_scan_A_2"):
        window._toggle_measurement_scan()
        qtbot.waitUntil(lambda: window.active_scan_task is None and window._scan_preview_timer.isActive() is False
                        and window.lbl_scan_progress.text().startswith("Scan Progress: Completed"), timeout=30000)
        folder = tmp_path / expected_folder
        files = sorted(folder.glob("*.h5"))
        assert len(files) == 3, list(tmp_path.rglob("*"))
        with h5py.File(files[-1], "r") as h5f:
            assert h5f.attrs["motor_setpoint_mm"] == pytest.approx(5.02)
            assert h5f.attrs["motor_settle_s"] == MOTOR_SETTLE_S  # one lab-wide value, not a GUI field
            assert h5f.attrs["motor_position_after_acquisition_mm"] == pytest.approx(5.02, abs=1e-3)
        window.lbl_scan_progress.setText("")
    assert window.txt_activity_log.toPlainText().count("[MOTOR] Step") == 6
    assert "5.0200 mm" in window.lbl_motor_status.text()


def test_motor_axis_without_motor_is_blocked_before_recording(qtbot, tmp_path, monkeypatch):
    window = _connected_window(qtbot, tmp_path)
    window._disconnect_motor()
    warnings = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    window.cmb_scan_axis.setCurrentIndex(window.cmb_scan_axis.findData("tc_motor"))
    window._toggle_measurement_scan()
    assert window.active_scan_task is None
    assert warnings and "no motor is connected" in warnings[0]
    assert not list(tmp_path.rglob("*.h5"))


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
    dialog._run_benchmark()
    qtbot.waitUntil(lambda: window.active_scan_task is None
                    and "Benchmark complete" in dialog.lbl_result.text(), timeout=60000)
    assert dialog.table.rowCount() == 2
    folder = tmp_path / "Bench"
    with (folder / "benchmark_results.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert [row["status"] for row in rows] == ["ok", "ok"]
    assert [row["step_um"] for row in rows] == ["0.0", "10.0"]
    assert all(float(row["average_fps"]) > 0 for row in rows)
    assert len(list(folder.rglob("*.h5"))) == 4  # every step file is kept, one subfolder per scan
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
    assert "0.00 s" in dialog.lbl_result.text()  # the simulated stage does not ring
    assert list((tmp_path / "settle_time_tests").glob("settle_test_*.json"))
    assert dialog.btn_settle.text() == "Find settle time"
    assert window.active_scan_task is None


def test_tests_dialog_has_one_tab_per_test(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    window._open_scan_phase_tests()
    dialog = window._phase_dialog
    assert [dialog.tabs.tabText(i) for i in range(dialog.tabs.count())] == [
        "1. Offline check", "2. ROI speed", "3. Benchmark", "4. Motor settle", "5. Saved data"]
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
