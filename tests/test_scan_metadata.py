"""Operator scan metadata (the LabVIEW "Scan metadata" box): attributes in every
step file, one scan_metadata.txt per measurement folder, and the camera-window fields."""

import h5py
import numpy as np
import pytest

from tests.fakes.camera import MockPcoCamera
from hhg_control.camera.sequencer.scan_manager import CameraScanManager
from hhg_control.scan.motor_scan import MotorScanPlan, run_motor_camera_scan
from tests.fakes.motor import SIMULATED_SCAN_MOTOR_LIMITS
from hhg_control.scan.scan_metadata import (
    FIELD_KEYS,
    SCAN_METADATA_FIELDS,
    SCAN_METADATA_VERSION,
    SIDECAR_NAME,
    clean_scan_metadata,
    format_scan_metadata,
    scan_metadata_attrs,
    write_scan_metadata_sidecar,
)
from tests.fakes.motor import MockMotor
from hhg_control.tc_motor.sequencer import MotorSequencer

VALUES = {
    "cell_1": "Kr", "cell_2_nozzle": "Kr", "int_cell": "He", "laser_power": "4.3",
    "laser_rep_rate": "500", "mcp_voltage": "1.2", "slit": "0.2", "filter": "Al",
    "comments": "Try\nsecond line",
}


def _camera(tmp_path):
    camera = MockPcoCamera()
    camera.connect()
    camera.set_exposure_time(0.001)
    camera.set_roi((1024, 1072, 1536, 1088))
    return camera, CameraScanManager(camera, tmp_path, writer_queue_byte_budget=64 * 2**20,
                                     writer_memory_reserve_bytes=0)


def test_fields_keep_the_labview_names_and_order():
    assert [field.label for field in SCAN_METADATA_FIELDS] == [
        "Cell 1", "Cell 2 (nozzle)", "Int Cell", "Laser power", "Laser Rep rate",
        "MCP voltage", "slit", "Filter", "Comments"]
    assert [field.key for field in SCAN_METADATA_FIELDS if field.multiline] == ["comments"]


def test_values_are_trimmed_text_and_bad_input_is_refused():
    cleaned = clean_scan_metadata({"cell_1": "  Kr \n", "comments": "a\r\nb\r"})
    assert list(cleaned) == list(FIELD_KEYS)  # missing fields are saved as ""
    assert cleaned["cell_1"] == "Kr" and cleaned["comments"] == "a\nb" and cleaned["slit"] == ""
    attrs = scan_metadata_attrs(VALUES)
    assert attrs["scan_metadata_version"] == SCAN_METADATA_VERSION
    assert attrs["meta_cell_2_nozzle"] == "Kr" and attrs["meta_comments"] == "Try\nsecond line"
    with pytest.raises(ValueError, match="Unknown"):
        clean_scan_metadata({"gas": "Kr"})
    with pytest.raises(ValueError, match="NUL"):
        clean_scan_metadata({"filter": "A\x00l"})
    with pytest.raises(TypeError):
        clean_scan_metadata({"laser_power": 4.3})
    with pytest.raises(ValueError, match="UTF-8"):
        clean_scan_metadata({"comments": "bad \udc80 text"})


def test_sidecar_is_readable_text_written_once(tmp_path):
    path = write_scan_metadata_sidecar(tmp_path, VALUES, run_id="run7")
    text = path.read_text(encoding="utf-8")
    assert path.name == SIDECAR_NAME and "run7" in text and tmp_path.name in text
    assert "Cell 2 (nozzle):  Kr" in text and "MCP voltage:      1.2" in text
    assert "Comments:\n  Try\n  second line\n" in text
    assert not list(tmp_path.glob("*.partial"))
    with pytest.raises(FileExistsError):
        write_scan_metadata_sidecar(tmp_path, {}, run_id="other")
    assert path.read_text(encoding="utf-8") == text
    assert "Comments:\n  \n" in format_scan_metadata({})


def test_empty_and_non_ascii_fields_read_back_unchanged(tmp_path):
    camera, manager = _camera(tmp_path)
    attrs = scan_metadata_attrs({"comments": "ניסוי\nשורה 2"})
    (_, _, path, _), = manager.execute_scan("Empty", "p", 0.0, 1.0, 1, 1, measurement_attrs=attrs)
    with h5py.File(path, "r") as h5f:
        assert h5f.attrs["meta_slit"] == ""
        assert h5f.attrs["meta_comments"] == "ניסוי\nשורה 2"
    camera.close()


def test_every_label_scan_step_file_carries_the_metadata(tmp_path):
    camera, manager = _camera(tmp_path)
    attrs = scan_metadata_attrs(VALUES)
    rows = list(manager.execute_scan("Meta", "p", 0.0, 1.0, 3, 4, continuous=True,
                                     measurement_attrs=attrs))
    assert len(rows) == 3
    for _, _, path, _ in rows:
        with h5py.File(path, "r") as h5f:
            assert h5f.attrs["complete"] and h5f["images"].shape[0] == 4
            assert h5f.attrs["schema_version"] == "2.0"
            for key, value in attrs.items():
                assert h5f.attrs[key] == value
    camera.close()


def test_metadata_may_not_replace_camera_or_step_attributes(tmp_path):
    camera, manager = _camera(tmp_path)
    for key in ("schema_version", "complete"):  # refused before anything is recorded
        with pytest.raises(ValueError, match="may not replace"):
            next(manager.execute_scan("X", "p", 0, 1, 2, 1, measurement_attrs={key: "x"},
                                      on_step_start=lambda *_: pytest.fail("step started")))
    with pytest.raises(ValueError, match="may not replace"):
        next(manager.execute_scan("X", "p", 0, 1, 2, 1, measurement_attrs={"exposure_time_s": "1"}))
    with pytest.raises(ValueError, match="may not replace step attributes"):
        next(manager.execute_scan("X", "p", 0, 1, 2, 1, measurement_attrs={"a": "1"},
                                  step_attrs=lambda step, value: {"a": 2}))
    camera.close()


def test_motor_scan_files_carry_metadata_next_to_motor_readbacks(tmp_path):
    camera, manager = _camera(tmp_path)
    motor = MotorSequencer(MockMotor(SIMULATED_SCAN_MOTOR_LIMITS, initial_position_mm=5.0),
                           poll_interval_s=0.01)
    motor.connect()
    plan = MotorScanPlan(5.0, 0.01, 2, 3, settle_s=0.0)
    rows = list(run_motor_camera_scan(manager, motor, plan, experiment_name="Meta",
                                      motor_source="simulated",
                                      measurement_attrs=scan_metadata_attrs(VALUES)))
    for row in rows:
        with h5py.File(row[2], "r") as h5f:
            assert h5f.attrs["meta_cell_1"] == "Kr" and h5f.attrs["meta_filter"] == "Al"
            assert h5f.attrs["motor_setpoint_mm"] == pytest.approx(row[1])
            assert h5f["images"].dtype == np.uint16
    motor.disconnect()
    camera.close()


# --- camera window -------------------------------------------------------------

def _window(qtbot, tmp_path, **kwargs):
    pytest.importorskip("pytestqt")
    from hhg_control.gui.camera.camera_panel import CameraMainWindow
    from tests.fakes.window import connect_window, record_without_motor

    camera = MockPcoCamera()
    camera.connect()
    camera.set_exposure_time(0.001)
    camera.set_roi((800, 1052, 1056, 1108))
    window = CameraMainWindow(**kwargs)
    qtbot.addWidget(window)
    window.txt_storage_dir.setText(str(tmp_path / "data"))
    window.spn_roi_x0.setValue(800)
    window.spn_roi_x1.setValue(1056)
    window.spn_roi_y0.setValue(1052)
    window.spn_roi_y1.setValue(1108)
    connect_window(qtbot, window, camera)
    record_without_motor(window)
    return window


def _fill(window, values):
    for key, value in values.items():
        widget = window.scan_metadata_inputs[key]
        widget.setPlainText(value) if hasattr(widget, "setPlainText") else widget.setText(value)


def test_window_has_the_labview_box_and_saves_both_copies(qtbot, tmp_path):
    from PyQt6.QtWidgets import QLabel

    window = _window(qtbot, tmp_path)
    labels = {label.text() for label in window.findChildren(QLabel)}
    assert {field.label for field in SCAN_METADATA_FIELDS} <= labels
    assert list(window.scan_metadata_inputs) == list(FIELD_KEYS)
    _fill(window, VALUES)
    window.txt_file_header.setText("Meta run")
    window.spn_frames.setValue(2)
    window.spn_num_steps.setValue(2)
    window._toggle_measurement_scan()
    assert not any(widget.isEnabled() for widget in window.scan_metadata_inputs.values())
    qtbot.waitUntil(lambda: window.active_scan_task is None
                    and window.lbl_scan_progress.text().startswith("Scan Progress: Completed"), timeout=30000)
    assert all(widget.isEnabled() for widget in window.scan_metadata_inputs.values())
    folder = tmp_path / "data" / "Meta_run"
    assert "Comments:\n  Try\n  second line" in (folder / SIDECAR_NAME).read_text(encoding="utf-8")
    files = sorted(folder.glob("*.h5"))
    assert len(files) == 2
    for path in files:
        with h5py.File(path, "r") as h5f:
            assert h5f.attrs["meta_laser_rep_rate"] == "500"
            assert h5f.attrs["meta_comments"] == "Try\nsecond line"


def test_unwritable_metadata_file_blocks_the_scan(qtbot, tmp_path, monkeypatch):
    import hhg_control.gui.camera.camera_panel as camera_panel

    window = _window(qtbot, tmp_path)
    warnings = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: warnings.append(args[2]))

    def fail(*args, **kwargs):
        raise PermissionError("read-only folder")

    monkeypatch.setattr(camera_panel, "write_scan_metadata_sidecar", fail)
    window._toggle_measurement_scan()
    assert window.active_scan_task is None
    assert warnings and "read-only folder" in warnings[0]
    assert not list(tmp_path.rglob("*.h5"))


def test_changing_metadata_while_paused_starts_a_new_run(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    before = window._measurement_fingerprint()
    _fill(window, {"filter": "Zr"})
    assert window._measurement_fingerprint() != before


def test_values_are_remembered_only_with_settings(qtbot, tmp_path):
    from PyQt6.QtCore import QSettings

    settings = QSettings(str(tmp_path / "camera.ini"), QSettings.Format.IniFormat)
    window = _window(qtbot, tmp_path, metadata_settings=settings)
    _fill(window, VALUES)
    window.spn_frames.setValue(1)
    window.spn_num_steps.setValue(1)
    window._toggle_measurement_scan()
    qtbot.waitUntil(lambda: window.active_scan_task is None
                    and window.lbl_scan_progress.text().startswith("Scan Progress: Completed"), timeout=30000)
    reopened = _window(qtbot, tmp_path, metadata_settings=settings)
    assert reopened._scan_metadata_values() == VALUES
    assert all(value == "" for value in _window(qtbot, tmp_path)._scan_metadata_values().values())
