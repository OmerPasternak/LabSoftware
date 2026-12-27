"""Qt lifecycle tests, enabled when the pytest-qt development extra is installed."""

import threading

import pytest
import numpy as np
from types import SimpleNamespace
from PyQt6.QtCore import Qt

pytest.importorskip("pytestqt")

from tests.fakes.camera import MockPcoCamera
from tests.fakes.window import connect_window, fake_scan_motor, record_without_motor
from hhg_control.drivers.base_camera import TriggerMode
from hhg_control.sequencer.scan_manager import CameraScanManager
from hhg_control.ui.camera.camera_panel import CameraMainWindow
import hhg_control.ui.camera.camera_panel as camera_panel
from hhg_control.ui.camera.workers import LiveStreamTask


def test_typing_defers_preview_without_blocking_camera_delivery(qtbot, monkeypatch):
    """Typing edits stay local; live frames are acknowledged and repaint resumes."""
    window = CameraMainWindow()
    qtbot.addWidget(window)
    clock = [100.0]
    monkeypatch.setattr(camera_panel, "perf_counter", lambda: clock[0])
    rendered, acknowledged = [], []
    monkeypatch.setattr(window, "_update_display", lambda *args, **kwargs: rendered.append(args))
    window._is_live_active = True
    window.active_live_task = SimpleNamespace(acknowledge_frame=lambda: acknowledged.append(True))
    try:
        for spin, text in ((window.spn_exposure, "12"), (window.spn_roi_y0, "1016")):
            old_value = spin.value()
            spin.lineEdit().selectAll()
            qtbot.keyClicks(spin.lineEdit(), text)
            assert spin.value() == old_value  # No partial settings command while typing.
            window._on_live_frame_ready(np.zeros((2, 2), dtype=np.uint16), {})
        assert not rendered
        assert len(acknowledged) == 2
        clock[0] += 0.31
        window._on_live_frame_ready(np.zeros((2, 2), dtype=np.uint16), {})
        assert len(rendered) == 1
        assert len(acknowledged) == 3
        qtbot.keyPress(window.spn_roi_y0.lineEdit(), Qt.Key.Key_Return)
        assert window.spn_roi_y0.value() == 1016
        assert window.spn_roi_y1.value() == 2160
    finally:
        window._is_live_active = False
        window.active_live_task = None
        window.close()


def test_live_image_uses_fast_pixel_preserving_display(qtbot):
    """Preview avoids smooth resampling while retaining original pixels for analysis."""
    window = CameraMainWindow()
    qtbot.addWidget(window)
    frame = np.arange(64, dtype=np.uint16).reshape(8, 8)
    window._update_display(frame)
    assert window._image_artist.get_interpolation() == "nearest"
    assert window._last_frame is frame
    window.close()


def test_measurement_log_reports_complete_scan_duration(qtbot, tmp_path):
    """A mock-camera GUI scan reports elapsed capture and save time."""
    camera = MockPcoCamera()
    camera.connect()
    camera.set_roi((0, 1052, 2560, 1108))
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.camera = camera
    window.scan_manager.camera = camera
    window.txt_storage_dir.setText(str(tmp_path))
    window.spn_roi_y0.setValue(1052)
    window.spn_roi_y1.setValue(1108)
    window.spn_frames.setValue(1)
    window.spn_num_steps.setValue(2)

    window._toggle_measurement_scan()
    qtbot.waitUntil(
        lambda: "[SCAN COMPLETE]" in window.txt_activity_log.toPlainText()
        and window.active_scan_task is None,
        timeout=10000,
    )
    log = window.txt_activity_log.toPlainText()
    assert "[SCAN START][PHYSICAL]" in log
    assert "[SCAN COMPLETE][PHYSICAL]" in log
    assert "All 2 steps saved to disk. Measurement duration:" in log
    assert len(list(tmp_path.rglob("*.h5"))) == 2
    window.close()


def test_one_point_scan_keeps_endpoints_equal_and_saves_one_mock_step(qtbot, tmp_path):
    """One scan point uses a single setpoint and writes one HDF5 measurement."""
    import h5py

    camera = MockPcoCamera()
    camera.connect()
    camera.set_roi((800, 1052, 1056, 1108))
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.camera = camera
    window.scan_manager.camera = camera
    window.txt_storage_dir.setText(str(tmp_path))
    window.spn_roi_x0.setValue(800)
    window.spn_roi_x1.setValue(1056)
    window.spn_roi_y0.setValue(1052)
    window.spn_roi_y1.setValue(1108)
    window.spn_frames.setValue(1)
    window.spn_start_val.setValue(1.25)
    window.spn_step_size.setValue(0.5)

    window.spn_num_steps.setValue(1)
    assert window.spn_end_val.value() == 1.25
    assert not window.spn_step_size.isEnabled()
    window.spn_end_val.setValue(2.5)
    assert window.spn_start_val.value() == 2.5
    assert window.spn_end_val.value() == 2.5
    window.spn_start_val.setValue(3.0)
    assert window.spn_end_val.value() == 3.0

    window._toggle_measurement_scan()
    qtbot.waitUntil(
        lambda: window.active_scan_task is None and "[SCAN COMPLETE]" in window.txt_activity_log.toPlainText(),
        timeout=10000,
    )
    files = list(tmp_path.rglob("*.h5"))
    assert len(files) == 1
    with h5py.File(files[0], "r") as h5f:
        assert h5f.attrs["scan_step_index"] == 0
        assert h5f.attrs["scan_parameter_setpoint_value"] == 3.0
    assert "Completed all 1 step" in window.lbl_scan_progress.text()
    assert "All 1 step saved to disk" in window.txt_activity_log.toPlainText()
    assert not window.spn_step_size.isEnabled()

    window.spn_num_steps.setValue(2)
    assert window.spn_step_size.isEnabled()
    assert window.spn_end_val.value() == 3.5
    window.close()


def test_frames_per_step_accepts_typed_counts_above_ten_thousand(qtbot):
    """The GUI must accept long acquisitions beyond its former 1,000-frame cap."""
    window = CameraMainWindow()
    qtbot.addWidget(window)
    for count in (10_000, 50_000):
        window.spn_frames.lineEdit().selectAll()
        qtbot.keyClicks(window.spn_frames, str(count))
        qtbot.keyPress(window.spn_frames, Qt.Key.Key_Return)
        assert window.spn_frames.value() == count
    assert window.spn_frames.maximum() == 9_999_999
    window.close()


def test_external_trigger_checkbox_applies_and_reads_back_mock_mode(qtbot, tmp_path):
    """The checkbox changes an idle camera in a worker and saves the mode."""
    camera = MockPcoCamera()
    camera.connect()
    camera.set_roi((800, 1052, 1056, 1108))
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.scan_manager.set_storage_dir(tmp_path)
    window.txt_storage_dir.setText(str(tmp_path))
    connect_window(qtbot, window, camera)
    record_without_motor(window)
    window.spn_roi_x0.setValue(800)
    window.spn_roi_x1.setValue(1056)
    window.spn_roi_y0.setValue(1052)
    window.spn_roi_y1.setValue(1108)
    window.spn_frames.setValue(1)
    window.spn_num_steps.setValue(2)

    assert window.chk_external_trigger.isEnabled()
    window.chk_external_trigger.setChecked(True)
    qtbot.waitUntil(
        lambda: window.active_trigger_task is None
        and camera.get_trigger_mode() == TriggerMode.EXTERNAL_EXPOSURE_START,
        timeout=3000,
    )
    window._toggle_measurement_scan()
    qtbot.waitUntil(lambda: window.active_scan_task is None and len(list(tmp_path.rglob("*.h5"))) == 2,
                    timeout=10000)
    import h5py
    with h5py.File(sorted(tmp_path.rglob("*.h5"))[0], "r") as h5f:
        assert h5f.attrs["trigger_mode"] == TriggerMode.EXTERNAL_EXPOSURE_START.value
    window.close()


def test_external_trigger_change_pauses_and_resumes_mock_live_view(qtbot, tmp_path):
    """A live camera is never reconfigured while its reader owns the buffer."""
    camera = MockPcoCamera()
    camera.connect()
    camera.set_roi((800, 1052, 1056, 1108))
    window = CameraMainWindow()
    qtbot.addWidget(window)
    connect_window(qtbot, window, camera)
    window.scan_manager.set_storage_dir(tmp_path)
    window._start_live()
    qtbot.waitUntil(lambda: window._frame_count >= 1, timeout=3000)

    window.chk_external_trigger.setChecked(True)
    qtbot.waitUntil(
        lambda: window.active_trigger_task is None
        and window.scan_manager.state == "LIVE"
        and camera.get_trigger_mode() == TriggerMode.EXTERNAL_EXPOSURE_START,
        timeout=5000,
    )
    window._on_stop_clicked()
    qtbot.waitUntil(lambda: window.active_live_task is None, timeout=3000)
    window.close()


def test_live_view_resumes_after_mock_measurement(qtbot, tmp_path):
    """A scan returns camera ownership to the live worker after saving."""
    camera = MockPcoCamera()
    camera.connect()
    camera.set_roi((800, 1052, 1056, 1108))
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.camera = camera
    window.scan_manager = CameraScanManager(camera, tmp_path)
    window.txt_storage_dir.setText(str(tmp_path))
    window.spn_roi_x0.setValue(800)
    window.spn_roi_x1.setValue(1056)
    window.spn_roi_y0.setValue(1052)
    window.spn_roi_y1.setValue(1108)
    window.spn_frames.setValue(2)
    window.spn_num_steps.setValue(2)

    window._start_live()
    qtbot.waitUntil(lambda: window._frame_count >= 1, timeout=3000)
    window._toggle_measurement_scan()
    qtbot.waitUntil(
        lambda: window.active_scan_task is None and window._is_live_active
        and window.scan_manager.state == "LIVE"
        and "[SCAN COMPLETE]" in window.txt_activity_log.toPlainText(),
        timeout=10000,
    )
    assert len(list(tmp_path.rglob("*.h5"))) == 2
    assert window.scan_manager.state == "LIVE"
    assert "[LIVE] Resuming live view after measurement." in window.txt_activity_log.toPlainText()

    window._on_stop_clicked()
    qtbot.waitUntil(lambda: window.active_live_task is None, timeout=3000)
    assert window.scan_manager.state == "IDLE"
    window.close()


def test_live_view_returns_after_scan_storage_preflight_rejection(qtbot, tmp_path, monkeypatch):
    """Storage preflight failure leaves the prior live view available."""
    camera = MockPcoCamera()
    camera.connect()
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.camera = camera
    window.scan_manager = CameraScanManager(camera, tmp_path)
    window.spn_roi_x0.setValue(148)
    window.spn_roi_x1.setValue(2292)
    import hhg_control.gui.camera.workers as workers
    monkeypatch.setattr(getattr(workers, "shutil", camera_panel.shutil), "disk_usage", lambda *_: SimpleNamespace(free=0))
    window.txt_storage_dir.setText(str(tmp_path))
    warnings = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: warnings.append(args[-1]))

    window._start_live()
    qtbot.waitUntil(lambda: window._frame_count >= 1, timeout=3000)
    window._toggle_measurement_scan()
    qtbot.waitUntil(
        lambda: bool(warnings) and window._is_live_active
        and window.scan_manager.state == "LIVE",
        timeout=5000,
    )
    assert window.active_scan_task is None
    assert "free" in warnings[0].lower()
    assert window.scan_manager.state == "LIVE"

    window._on_stop_clicked()
    qtbot.waitUntil(lambda: window.active_live_task is None, timeout=3000)
    window.close()


def test_stop_cancels_pending_live_to_scan_handoff(qtbot, tmp_path):
    """STOP during live shutdown must not start a queued measurement."""
    camera = MockPcoCamera()
    camera.connect()
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.camera = camera
    window.scan_manager = CameraScanManager(camera, tmp_path)
    window.txt_storage_dir.setText(str(tmp_path))

    window._start_live()
    qtbot.waitUntil(lambda: window._frame_count >= 1, timeout=3000)
    window._toggle_measurement_scan()
    window._on_stop_clicked()
    qtbot.waitUntil(lambda: window.active_live_task is None, timeout=3000)
    assert window.active_scan_task is None
    assert window.scan_manager.state == "IDLE"
    assert not window._resume_live_after_scan
    assert not list(tmp_path.rglob("*.h5"))
    window.close()


@pytest.mark.parametrize("zoomed", [False, True])
def test_measurement_uses_entered_roi_without_apply(qtbot, tmp_path, monkeypatch, zoomed):
    """Zoom state never determines saved sensor bounds, including later edits."""
    import h5py
    camera = MockPcoCamera()
    camera.connect()
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.camera = camera
    window.scan_manager.camera = camera
    window.txt_storage_dir.setText(str(tmp_path))
    warnings = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    window.spn_roi_x0.setValue(800)
    window.spn_roi_x1.setValue(928)
    window.spn_roi_y0.setValue(800)
    window.spn_roi_y1.setValue(832)
    if zoomed:
        window._apply_roi()
    # Leave newly typed text uncommitted; measurement must read it without Apply.
    window.spn_roi_x1.lineEdit().setText("1056")
    window.spn_frames.setValue(3)
    window.spn_num_steps.setValue(1)
    try:
        window._toggle_measurement_scan()
        qtbot.waitUntil(lambda: window.active_scan_task is None, timeout=15000)
        assert not warnings
        paths = list(tmp_path.rglob("*.h5"))
        assert len(paths) == 1
        with h5py.File(paths[0]) as h5:
            assert tuple(h5.attrs["roi_bounds"]) == (800, 800, 1056, 832)
            assert h5["images"].shape == (3, 32, 256)
        assert window.scan_manager.last_scan_pipeline["files_verified"] == 1
        if zoomed:
            assert window.axis.get_xlim() == (800, 928)
            assert window.axis.get_ylim() == (832, 800)
    finally:
        window.close()


def test_measurement_rejects_trigger_checkbox_hardware_mismatch(qtbot, tmp_path, monkeypatch):
    """Never start a scan when the selected trigger differs from camera readback."""
    camera = MockPcoCamera()
    camera.connect()
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.camera = camera
    window.scan_manager.camera = camera
    window.txt_storage_dir.setText(str(tmp_path))
    warnings = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: warnings.append(args[-1]))

    # Simulate an out-of-band trigger mode change after GUI selection.
    camera.set_trigger_mode(TriggerMode.EXTERNAL_EXPOSURE_START)
    window._toggle_measurement_scan()

    assert window.active_scan_task is None
    assert "Trigger checkbox requests" in warnings[0]
    assert not list(tmp_path.rglob("*.h5"))
    camera.close()


def test_measurement_rejects_run_larger_than_free_space(qtbot, tmp_path, monkeypatch):
    """Check the full remaining scan size before opening its first HDF5 file."""
    camera = MockPcoCamera()
    camera.connect()
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.camera = camera
    window.scan_manager.camera = camera
    window.txt_storage_dir.setText(str(tmp_path))
    window.spn_frames.setValue(1000)
    window.spn_num_steps.setValue(10)
    warnings = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    monkeypatch.setattr(camera_panel.shutil, "disk_usage", lambda path: SimpleNamespace(free=1_000_000_000))

    window._toggle_measurement_scan()

    assert window.active_scan_task is None
    assert "only 0.9 GiB is free" in warnings[0]
    assert not list(tmp_path.rglob("*.h5"))
    camera.close()


def test_measurement_with_invalid_typed_roi_fails_without_writing(qtbot, tmp_path, monkeypatch):
    """A typed ROI the camera rejects stops the scan before any frame is saved."""
    camera = MockPcoCamera()
    camera.connect()
    camera.set_roi((0, 0, 64, 16))
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.camera = camera
    window.scan_manager = CameraScanManager(camera, tmp_path)
    window.txt_storage_dir.setText(str(tmp_path))
    window.spn_frames.setValue(2)
    window.spn_num_steps.setValue(1)
    # x0 = 2 is not on the 4-pixel horizontal grid, so validate_roi rejects it.
    for spin, value in ((window.spn_roi_x0, 2), (window.spn_roi_y0, 0),
                        (window.spn_roi_x1, 66), (window.spn_roi_y1, 16)):
        spin.setValue(value)
    warnings = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    try:
        window._toggle_measurement_scan()
        qtbot.waitUntil(lambda: window.active_scan_task is None, timeout=5000)
        assert warnings and "multiples of 4" in warnings[-1]
        assert window._scan_preflight_failed
        assert camera.get_roi() == (0, 0, 64, 16)
        assert not list(tmp_path.rglob("*.h5")) and not list(tmp_path.rglob("*.partial"))
    finally:
        window.close()
        camera.close()


def test_measurement_folder_failure_blocks_scan_and_keeps_window_usable(qtbot, tmp_path, monkeypatch):
    """An unusable storage drive is reported instead of escaping the Qt slot."""
    camera = MockPcoCamera()
    camera.connect()
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.camera = camera
    window.scan_manager = CameraScanManager(camera, tmp_path)
    window.txt_storage_dir.setText(str(tmp_path))
    window.spn_frames.setValue(2)
    window.spn_num_steps.setValue(1)
    warnings = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: warnings.append(args[-1]))

    def unavailable(*_args, **_kwargs):
        raise OSError("drive unavailable")

    monkeypatch.setattr(camera_panel, "new_measurement_folder", unavailable)
    try:
        window._toggle_measurement_scan()
        assert window.active_scan_task is None
        assert "Cannot create the measurement folder" in warnings[0]
        assert not list(tmp_path.rglob("*.h5"))
        assert window.btn_take_measurement.isEnabled()
    finally:
        window.close()
        camera.close()


def test_measurement_duration_accumulates_active_time_across_pause(qtbot, monkeypatch):
    """Resume totals exclude time spent waiting for the user between segments."""
    window = CameraMainWindow()
    qtbot.addWidget(window)
    times = iter((12.0, 25.0))
    monkeypatch.setattr(camera_panel, "perf_counter", lambda: next(times))

    window._scan_segment_started_at = 10.0
    window._on_scan_aborted(0, 2, 0.0, "Setpoint")
    window._scan_segment_started_at = 20.0
    window._on_scan_finished(2)

    log = window.txt_activity_log.toPlainText()
    assert "Active measurement duration: 2.00 s" in log
    assert "Measurement duration: 7.00 s" in log


def test_live_worker_stops_cooperatively(qtbot, tmp_path):
    camera = MockPcoCamera()
    camera.connect()
    camera.set_roi((800, 980, 1056, 1180))
    manager = CameraScanManager(camera, tmp_path)
    worker = LiveStreamTask(manager, target_fps=20.0)

    with qtbot.waitSignal(worker.frame_ready, timeout=3000):
        worker.start()
    with qtbot.waitSignal(worker.finished, timeout=3000):
        worker.stop()

    assert manager.state == "IDLE"
    camera.close()


def test_live_worker_immediate_stop_before_run_stays_stopped(qtbot, tmp_path):
    """A queued worker must not re-enable itself after STOP was requested."""
    camera = MockPcoCamera()
    camera.connect()
    manager = CameraScanManager(camera, tmp_path)
    worker = LiveStreamTask(manager)
    worker.stop()
    with qtbot.waitSignal(worker.finished, timeout=3000):
        worker.start()
    assert manager.state == "IDLE"
    camera.close()


def test_gui_reuses_plot_artists_and_frame_metadata_roi(qtbot, monkeypatch):
    """Live repaint avoids camera calls on the GUI thread and plot rebuilds."""
    window = CameraMainWindow()
    qtbot.addWidget(window)

    def unexpected_camera_call():
        raise AssertionError("GUI rendering queried the camera")

    monkeypatch.setattr(window.camera, "get_roi", unexpected_camera_call)
    frame = np.zeros((200, 256), dtype=np.uint16)
    meta = {
        "roi": (800, 980, 1056, 1180),
        "camera_time_str": "12:00:00.000",
        "timestamp_source": "host_fallback",
    }
    window._update_display(frame, meta)
    image_artist = window._image_artist
    colorbar = window._colorbar

    assert window.grp_color_scale.objectName() == "colorScaleControls"
    assert window.grp_color_scale.parent() is not window.canvas
    assert window.figure.dpi >= 120
    assert not hasattr(window, "scale_tag")
    assert window._plot_background is not None
    assert tuple(image_artist.get_extent()) == (800, 1056, 1180, 980)
    # Nothing is written over the picture; the frame's time stays in its metadata.
    assert not window.axis.texts and not window.figure.texts

    window._update_display(np.full_like(frame, 100), meta)
    assert window._image_artist is image_artist
    assert window._colorbar is colorbar
    assert window._plot_background is not None

    window._set_clim(10, 200)
    window._update_display(frame, meta)
    assert image_artist.get_clim() == (10, 200)


def test_bright_scale_endpoints_are_directly_editable_and_axis_labels_fit(qtbot):
    """The color bar touches the image; screen-native coordinate labels fit."""
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.show()
    window._update_display(
        np.zeros((216, 256), dtype=np.uint16),
        {"roi": (0, 0, 2560, 2160)},
    )
    qtbot.wait(20)

    scale_left = window.grp_color_scale.mapToGlobal(window.grp_color_scale.rect().topLeft()).x()
    canvas_right = window.canvas.mapToGlobal(window.canvas.rect().topRight()).x()
    assert 0 <= scale_left - canvas_right <= 1
    assert abs(window._colorbar.ax.bbox.x0 - window.axis.bbox.x1) < 1
    assert window.canvas.coordinate_axis is window.axis
    assert not window.axis.get_xticklabels()
    assert not window.axis.get_yticklabels()
    assert window.axis.bbox.x0 >= 0.1 * window.canvas.width()
    assert not window.canvas.grab().isNull()
    assert window.spn_clim_high.isVisible()
    assert window.spn_clim_low.isVisible()
    assert len(window._colorbar.get_ticks()) == 0

    qtbot.mouseClick(window.spn_clim_high, Qt.MouseButton.LeftButton)
    window.spn_clim_high.lineEdit().selectAll()
    qtbot.keyClicks(window.spn_clim_high, "5000")
    qtbot.keyPress(window.spn_clim_high, Qt.Key.Key_Return)
    assert window.spn_clim_high.value() == 5000
    assert window._image_artist.get_clim() == (90, 5000)


def test_typing_y_start_keeps_off_center_mock_roi(qtbot):
    """A typed Y start remains independent of the ROI's other edge."""
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.spn_roi_y0.lineEdit().selectAll()

    qtbot.keyClicks(window.spn_roi_y0, "1116")
    assert window.spn_roi_y0.lineEdit().text() == "1116"
    assert window.spn_roi_y1.value() == 2160
    qtbot.keyPress(window.spn_roi_y0, Qt.Key.Key_Return)

    assert (window.spn_roi_y0.value(), window.spn_roi_y1.value()) == (1116, 2160)
    window.camera.validate_roi((0, 1116, 2560, 2160))


def test_x_end_edit_updates_start_only_after_complete_number(qtbot):
    """Partial typed X bounds must not shift the opposite ROI edge."""
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.spn_roi_x0.setValue(1200)
    window.spn_roi_x1.lineEdit().selectAll()

    qtbot.keyClicks(window.spn_roi_x1, "1116")
    assert window.spn_roi_x0.value() == 1200
    qtbot.keyPress(window.spn_roi_x1, Qt.Key.Key_Return)

    assert (window.spn_roi_x0.value(), window.spn_roi_x1.value()) == (1052, 1116)
    window.camera.validate_roi((1052, 0, 1116, 2160))


def test_applying_roi_preserves_off_center_y_bounds(qtbot, monkeypatch):
    """Applying an entered ROI does not recenter its Y bounds."""
    window = CameraMainWindow()
    qtbot.addWidget(window)
    original_roi = window.camera.get_roi()
    monkeypatch.setattr(window.scan_manager, "set_roi", lambda *_: pytest.fail("Visual button changed hardware"))
    window.spn_roi_x0.setValue(800)
    window.spn_roi_x1.setValue(1056)
    window.spn_roi_y0.setValue(800)
    window.spn_roi_y1.setValue(1100)

    window._apply_roi()

    assert window.axis.get_xlim() == (800, 1056)
    assert window.axis.get_ylim() == (1100, 800)
    assert window.camera.get_roi() == original_roi
    window.close()


def test_roi_drag_pauses_live_frame_acknowledgements(qtbot):
    """The live worker waits during ROI dragging and resumes on release."""
    window = CameraMainWindow()
    qtbot.addWidget(window)

    class AcknowledgementCounter:
        count = 0

        def acknowledge_frame(self):
            self.count += 1

    counter = AcknowledgementCounter()
    window.active_live_task = counter
    window._is_live_active = True
    window._is_dragging_roi = True
    window._on_live_frame_ready(np.zeros((2, 2), dtype=np.uint16), {})
    assert counter.count == 0

    window._on_canvas_button_release(None)
    assert counter.count == 1
    window.active_live_task = None
    window._is_live_active = False


def test_draw_roi_keeps_image_visible_and_clears_outline_after_selection(qtbot):
    """The outline is visible during dragging and disappears after selection."""
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window._update_display(
        np.full((216, 256), 100, dtype=np.uint16),
        {"roi": (0, 0, 2560, 2160), "camera_time_str": "12:00:00"},
    )
    image = window._image_artist
    before = np.asarray(window.canvas.buffer_rgba()).copy()

    window.btn_draw_roi.click()
    assert window._image_artist is image
    assert np.array_equal(np.asarray(window.canvas.buffer_rgba()), before)

    window._on_canvas_button_press(SimpleNamespace(inaxes=window.axis, xdata=800, ydata=800, button=1))
    window._on_canvas_motion(SimpleNamespace(xdata=1200, ydata=1300))
    assert window._roi_drag_patch is not None
    window._on_canvas_button_release(SimpleNamespace(xdata=1200, ydata=1300))
    assert not window.btn_draw_roi.isChecked()
    assert window._roi_drag_patch is None
    assert window._roi_patch is None
    assert window._image_artist is image
    assert window.spn_roi_x0.value() == 800
    assert window.spn_roi_x1.value() == 1200
    assert window.spn_roi_y0.value() == 800
    assert window.spn_roi_y1.value() == 1300


def test_repeated_roi_and_full_sensor_during_live_stays_open(qtbot, tmp_path):
    """ROI changes wait for live shutdown and repeated clicks never close Qt."""
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.show()
    window.camera = MockPcoCamera()
    window.camera.connect()
    window.camera.set_roi((800, 980, 1056, 1180))
    window.scan_manager = CameraScanManager(window.camera, tmp_path)
    window.spn_roi_x0.setValue(800)
    window.spn_roi_x1.setValue(1056)
    window.spn_roi_y0.setValue(980)
    window.spn_roi_y1.setValue(1180)

    window._start_live()
    qtbot.waitUntil(lambda: window._frame_count >= 2, timeout=4000)
    live_task = window.active_live_task
    for expected_view, change in [
        ((800, 980, 1056, 1180), window._apply_roi),
        ((0, 0, 2560, 2160), window._reset_full_sensor),
        ((800, 980, 1056, 1180), window._apply_roi),
        ((0, 0, 2560, 2160), window._reset_full_sensor),
    ]:
        change()
        assert not window._roi_change_pending
        assert window.active_live_task is live_task
        assert window.scan_manager.state == "LIVE"
        assert window.camera.get_roi() == (0, 0, 2560, 2160)
        x0, y0, x1, y1 = expected_view
        assert window.axis.get_xlim() == (x0, x1)
        assert window.axis.get_ylim() == (y1, y0)
        assert window._entered_roi() == (800, 980, 1056, 1180)
        assert window.isVisible()

    window._on_stop_clicked()
    qtbot.waitUntil(lambda: window.active_live_task is None, timeout=4000)
    window.close()


def test_running_button_is_status_only_and_stop_ends_live(qtbot, tmp_path):
    """RUNNING cannot stop the stream; STOP remains the explicit stop action."""
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.camera = MockPcoCamera()
    window.camera.connect()
    window.camera.set_roi((800, 980, 1056, 1180))
    window.scan_manager = CameraScanManager(window.camera, tmp_path)
    window._start_live()
    qtbot.waitUntil(lambda: window._frame_count >= 2, timeout=4000)
    live_task = window.active_live_task

    window.btn_go.click()
    assert window.btn_go.text() == "RUNNING"
    assert window._is_live_active
    assert window.active_live_task is live_task
    qtbot.waitUntil(lambda: window._frame_count >= 3, timeout=4000)

    window.btn_stop.click()
    qtbot.waitUntil(lambda: window.active_live_task is None, timeout=4000)
    assert not window._is_live_active
    assert window.scan_manager.state == "IDLE"
    assert window.btn_disconnect.isEnabled()
    window.close()


def test_disconnect_button_releases_camera_and_motor_and_go_reconnects(qtbot, monkeypatch, tmp_path):
    """Disconnect frees both instruments without closing the window; GO uses the lab serial."""
    from hhg_control.drivers import pco_edge

    class FakePhysicalCamera(MockPcoCamera):
        def __init__(self, *, serial):
            super().__init__()
            self.requested_serial = serial

    monkeypatch.setattr(pco_edge, "PcoEdgeCamera", FakePhysicalCamera)
    window = CameraMainWindow()
    qtbot.addWidget(window)
    window.txt_storage_dir.setText(str(tmp_path))
    assert not window.btn_disconnect.isEnabled()

    def go():
        window.btn_go.click()
        qtbot.waitUntil(lambda: window._is_live_active and window._frame_count >= 1 and window.motor is not None
                        and window.active_motor_task is None, timeout=8000)
        assert not window.btn_disconnect.isEnabled()  # STOP live view first
        window._on_disconnect_clicked()
        assert window.camera.is_connected and window.active_disconnect_task is None

    go()
    camera, motor = window.camera, window.motor
    assert isinstance(camera, FakePhysicalCamera) and camera.requested_serial == "61008541"
    assert "Connected to physical" in window.txt_activity_log.toPlainText()
    window.btn_stop.click()
    qtbot.waitUntil(lambda: window.active_live_task is None, timeout=4000)
    assert window.btn_disconnect.isEnabled()

    window.btn_disconnect.click()
    qtbot.waitUntil(lambda: window.active_disconnect_task is None and window.active_motor_task is None, timeout=4000)
    assert not camera.is_connected and not motor.is_connected
    assert window.motor is None and not window.camera.is_connected
    assert window._image_artist is None  # nothing on screen looks live
    assert not window.btn_disconnect.isEnabled() and window.btn_go.isEnabled()

    go()
    assert window.camera is not camera and window.camera.is_connected
    window.btn_stop.click()
    qtbot.waitUntil(lambda: window.active_live_task is None, timeout=4000)
    window.close()


def test_disconnect_while_the_motor_is_connecting_still_releases_it(qtbot, monkeypatch):
    """Disconnect must free COM21 even when the motor connection has not finished yet."""
    may_connect, connected = threading.Event(), []

    def slow_motor():
        assert may_connect.wait(5)
        connected.append(fake_scan_motor())
        return connected[-1]

    monkeypatch.setattr(camera_panel, "create_scan_motor", slow_motor)
    window = CameraMainWindow()
    qtbot.addWidget(window)
    camera = MockPcoCamera()
    camera.connect()
    try:
        window._on_camera_connected(camera, 0.0)
        window._refresh_disconnect_button()
        window.btn_disconnect.click()
        qtbot.waitUntil(lambda: not window.camera.is_connected and window.active_disconnect_task is None, timeout=4000)
        assert window.active_motor_task is not None
    finally:
        may_connect.set()
    qtbot.waitUntil(lambda: bool(connected) and window.active_motor_task is None, timeout=4000)
    assert window.motor is None and not connected[0].is_connected
    window.close()


def test_go_while_the_motor_is_being_released_connects_it_again(qtbot, monkeypatch):
    """GO right after Disconnect ends with camera and motor connected, whichever finishes first."""
    window = CameraMainWindow()
    qtbot.addWidget(window)
    first, second = MockPcoCamera(), MockPcoCamera()
    first.connect()
    second.connect()
    connect_window(qtbot, window, first)
    old_motor, may_release = window.motor, threading.Event()
    release = old_motor.disconnect

    def slow_release():
        assert may_release.wait(5)
        return release()

    monkeypatch.setattr(old_motor, "disconnect", slow_release)
    try:
        window._refresh_disconnect_button()
        window.btn_disconnect.click()
        qtbot.waitUntil(lambda: not window.camera.is_connected and window.active_disconnect_task is None, timeout=4000)
        window._on_camera_connected(second, 0.0)
        assert window.active_motor_task is not None  # the release is still running
    finally:
        may_release.set()
    qtbot.waitUntil(lambda: not old_motor.is_connected and window.active_motor_task is None, timeout=4000)
    assert window.motor is not None and window.motor is not old_motor and window.motor.is_connected
    window.close()


@pytest.mark.parametrize("value", [0, 65535, 1234])
def test_constant_display_limits_share_one_ordered_interval(qtbot, value):
    window = CameraMainWindow(); qtbot.addWidget(window)
    pixels = np.full((16,64), value, dtype=np.uint16); before = pixels.copy()
    try:
        window._update_display(pixels); window._on_clim_auto_clicked()
        expected = (window._clim_low, window._clim_high)
        assert 0 <= expected[0] < expected[1] <= 65535
        assert expected == (window.spn_clim_low.value(), window.spn_clim_high.value())
        assert expected == window._image_artist.get_clim()
        np.testing.assert_array_equal(pixels, before)
    finally: window.close()


def test_stop_invalidates_delayed_mode_resume(qtbot, monkeypatch):
    from hhg_control.drivers.base_camera import ReadoutMode
    window = CameraMainWindow(); qtbot.addWidget(window)
    camera = MockPcoCamera(); camera.connect(); window.camera = camera; window.scan_manager.camera = camera
    window._is_live_active = True
    callbacks, intentions = [], []
    monkeypatch.setattr(window, "_stop_live", lambda after_stop=None: callbacks.append(after_stop))
    monkeypatch.setattr(window, "_start_mode_change", lambda mode, resume_live: intentions.append(resume_live))
    try:
        window._on_readout_mode_changed(window.cmb_readout_mode.findData(ReadoutMode.GLOBAL_SHUTTER))
        window._on_stop_clicked()
        callbacks[0]()
        assert intentions == [False]
    finally:
        window._is_live_active = False; window._mode_change_pending = False; camera.close(); window.close()


def test_saved_step_is_not_reported_unfinished_after_stop(qtbot, tmp_path):
    from hhg_control.ui.camera.workers import ScanSequenceTask
    manager = SimpleNamespace(get_roi=lambda: (0,0,64,16))
    task = ScanSequenceTask(manager, "test", "delay", 0, 1, 2, 1)
    def scan(**kwargs):
        kwargs["on_step_start"](0,0)
        yield 0, 0, tmp_path / "saved.h5", np.zeros((16,64), dtype=np.uint16)
        task.request_abort()
    manager.execute_scan = scan
    aborted = []; task.scan_aborted.connect(lambda *args: aborted.append(args))
    task.run()
    assert aborted[0][0] == 1


def test_activity_log_is_bounded(qtbot):
    window = CameraMainWindow(); qtbot.addWidget(window)
    try:
        for index in range(2200): window._append_log(str(index))
        assert window.txt_activity_log.document().blockCount() <= 2000
        assert "2199" in window.txt_activity_log.toPlainText()
    finally: window.close()


@pytest.mark.parametrize('transition',['exposure_close','stop_measurement'])
def test_event_gated_live_handoff_releases_ownership(qtbot,tmp_path,monkeypatch,transition):
    import threading
    class TinyMock(MockPcoCamera): WIDTH,HEIGHT=64,32
    camera=TinyMock(); camera.connect()
    entered,release=threading.Event(),threading.Event()
    original=camera.acquire_live_frame
    def blocked(*args,**kwargs):
        entered.set(); assert release.wait(5)
        return original(*args,**kwargs)
    camera.acquire_live_frame=blocked
    window=CameraMainWindow();qtbot.addWidget(window)
    window.camera=camera;window.scan_manager=CameraScanManager(camera,tmp_path)
    window.txt_storage_dir.setText(str(tmp_path))
    window.spn_roi_x0.setValue(0);window.spn_roi_y0.setValue(0)
    window.spn_roi_x1.setValue(64);window.spn_roi_y1.setValue(32)
    window.spn_frames.setValue(2);window.spn_num_steps.setValue(1)
    warnings=[];monkeypatch.setattr(camera_panel.QMessageBox,'warning',lambda *args:warnings.append(args[-1]))
    try:
        window._start_live();qtbot.waitUntil(entered.is_set,timeout=3000)
        if transition=='exposure_close':
            window._on_exposure_changed(12)
            assert window._exposure_change_pending
            window.close();release.set()
            qtbot.waitUntil(lambda:window._close_disconnect_done,timeout=5000)
            assert not window._exposure_change_pending and not camera.is_connected
        else:
            window._on_stop_clicked();window._toggle_measurement_scan()
            assert window.active_scan_task is None and window.scan_manager.state=='LIVE'
            release.set()
            qtbot.waitUntil(lambda:window.active_live_task is None and window.active_scan_task is None and bool(list(tmp_path.rglob('*.h5'))),timeout=15000)
            assert not warnings and not window._is_live_active
    finally:
        release.set()
        if window.active_live_task is not None:
            window.active_live_task.stop(); qtbot.waitUntil(lambda:window.active_live_task is None,timeout=5000)
        if window.active_scan_task is not None:
            window.active_scan_task.request_abort();qtbot.waitUntil(lambda:window.active_scan_task is None,timeout=15000)
        window.close()
        qtbot.waitUntil(lambda:not camera.is_connected,timeout=5000)


def test_sampled_metrics_are_labeled_and_saturation_remains_exact(qtbot):
    window=CameraMainWindow();qtbot.addWidget(window)
    pixels=np.zeros((800,800),dtype=np.uint16);pixels[:,1::2]=1000;pixels[1,1]=65535
    try:
        window._update_display(pixels)
        text=window.lbl_intensity_metrics.text()
        assert 'Minimum (sampled)' in text and 'Mean (sampled)' in text
        assert '65,535' in text and 'SATURATION' in text
        assert pixels[1,1]==65535
    finally:window.close()


@pytest.mark.parametrize('changed',['unchanged','exposure','trigger','mode','roi','frames','grid','output'])
def test_paused_run_identity_tracks_acquisition_contract(qtbot,tmp_path,monkeypatch,changed):
    from hhg_control.drivers.base_camera import ReadoutMode
    class Signal:
        def connect(self,*args):pass
    class Task:
        def __init__(self,**kwargs):
            self.arguments=kwargs
            for name in ('step_started','step_completed','motor_step_recorded','motor_status','scan_finished','scan_aborted','error_occurred','finished'):
                setattr(self,name,Signal())
        def start(self):pass
    camera=MockPcoCamera();camera.connect();camera.set_roi((0,0,64,16))
    window=CameraMainWindow();qtbot.addWidget(window);window.camera=camera
    window.scan_manager=CameraScanManager(camera,tmp_path)
    window.txt_storage_dir.setText(str(tmp_path));window.spn_num_steps.setValue(3)
    for spin,value in ((window.spn_roi_x0,0),(window.spn_roi_y0,0),(window.spn_roi_x1,64),(window.spn_roi_y1,16)):
        spin.setValue(value)
    window._paused_step=1;window._paused_run_id='previous';window._run_fingerprint=window._measurement_fingerprint()
    if changed=='exposure':camera._exposure_time_s=.02
    if changed=='trigger':
        camera._trigger_mode=TriggerMode.EXTERNAL_EXPOSURE_START
        window.chk_external_trigger.blockSignals(True);window.chk_external_trigger.setChecked(True);window.chk_external_trigger.blockSignals(False)
    if changed=='mode':camera._readout_mode=ReadoutMode.GLOBAL_SHUTTER
    if changed=='roi':
        camera.set_roi((0,16,64,32));window.spn_roi_y0.setValue(16);window.spn_roi_y1.setValue(32)
    if changed=='frames':window.spn_frames.setValue(window.spn_frames.value()+1)
    if changed=='grid':window.spn_start_val.setValue(window.spn_start_val.value()+1)
    if changed=='output':window.txt_storage_dir.setText(str(tmp_path/'other'))
    monkeypatch.setattr(camera_panel,'ScanSequenceTask',Task)
    try:
        window._toggle_measurement_scan();args=window.active_scan_task.arguments
        assert args['start_step']==(1 if changed=='unchanged' else 0)
        assert (args['run_id']=='previous')==(changed=='unchanged')
        assert not window.txt_storage_dir.isEnabled()
    finally:
        window.active_scan_task=None;camera.close();window.close()



def test_cancelled_scan_cleanup_also_locks_unknown_camera_controls(qtbot):
    window=CameraMainWindow();qtbot.addWidget(window)
    window.camera.state_unknown=True
    try:
        window._on_scan_task_finished()
        assert window._hardware_state_unknown
        assert not window.btn_go.isEnabled() and not window.btn_take_measurement.isEnabled()
    finally:
        window._hardware_state_unknown=False;window.camera.state_unknown=False;window.close()


def test_first_shutter_frame_refreshes_metrics_without_changing_display_scale(qtbot):
    from hhg_control.drivers.base_camera import ReadoutMode
    window = CameraMainWindow()
    qtbot.addWidget(window)
    try:
        window._set_clim(100, 2000)
        window._frame_count = 2  # Previously metrics waited for frame five.
        window._on_mode_applied(ReadoutMode.GLOBAL_SHUTTER)
        pixels = np.zeros((16, 64), dtype=np.uint16)
        pixels[0, 0] = 65535
        window._update_display(pixels, {"roi": (0, 0, 64, 16)})
        assert "65,535" in window.lbl_intensity_metrics.text()
        assert "SATURATION" in window.lbl_intensity_metrics.text()
        assert window._image_artist.get_clim() == (100, 2000)
        assert pixels[0, 0] == 65535
        assert not window._mode_first_frame_pending
    finally:
        window.close()


def test_mode_applied_logs_hwio_status_output_changes_without_crashing(qtbot):
    """Lab 2026-12-08: this slot raised TypeError and PyQt closed the GUI.

    The changes list has the exact shape PcoEdgeCamera._verify_reboot_settings
    returns: an int "line" plus (before, after) pairs for each changed field.
    """
    from hhg_control.drivers.base_camera import ReadoutMode
    window = CameraMainWindow()
    qtbot.addWidget(window)
    try:
        window.camera.last_mode_switch_output_changes = [
            {"line": 3, "selected": (0, 1), "parameter": ([0, 0, 0, 0], [2, 0, 0, 0])},
            {"line": 4, "polarity": ("high level", "low level")},
        ]
        window._on_mode_applied(ReadoutMode.GLOBAL_SHUTTER)
        log = window.txt_activity_log.toPlainText()
        assert "configured to GLOBAL_SHUTTER" in log
        assert ("HWIO 3 status output uses the camera's GLOBAL_SHUTTER setting: "
                "selected 0 -> 1; parameter [0, 0, 0, 0] -> [2, 0, 0, 0].") in log
        assert "HWIO 4 status output uses the camera's GLOBAL_SHUTTER setting: polarity high level -> low level." in log
    finally:
        window.camera.last_mode_switch_output_changes = []
        window.close()


def test_round_trip_shutter_preserves_all_editable_gui_settings(qtbot, tmp_path):
    from PyQt6.QtWidgets import QAbstractSpinBox, QLineEdit
    from hhg_control.drivers.base_camera import ReadoutMode
    camera = MockPcoCamera()
    camera.connect()
    camera.set_roi((800, 800, 864, 816))
    camera.set_delay_time(2000e-9)
    camera.set_external_trigger_input_enabled(True)
    window = CameraMainWindow()
    qtbot.addWidget(window)
    connect_window(qtbot, window, camera)
    window.txt_storage_dir.setText(str(tmp_path))
    window.txt_file_header.setText("preserve_settings")
    window.txt_scan_param.setText("delay fs")
    window.spn_frames.setValue(23)
    window.spn_num_steps.setValue(4)
    window._set_clim(42, 4000)
    for spin, value in zip((window.spn_roi_x0, window.spn_roi_y0, window.spn_roi_x1, window.spn_roi_y1),
                            (800, 800, 864, 816)):
        spin.setValue(value)
    window._update_display(np.zeros((16, 64), dtype=np.uint16), {"roi": (800, 800, 864, 816)})
    window.axis.set_xlim(810, 850)
    window.axis.set_ylim(815, 805)
    qtbot.waitUntil(lambda: not window._configuration_busy(), timeout=5000)
    def snapshot():
        spins = [w for w in window.findChildren(QAbstractSpinBox)]
        edits = [w for w in window.findChildren(QLineEdit) if not isinstance(w.parentWidget(), QAbstractSpinBox)]
        return ([w.value() for w in spins], [w.text() for w in edits],
                window.chk_external_trigger.isChecked(),
                window.axis.get_xlim(), window.axis.get_ylim())
    original = snapshot()
    try:
        for mode in (ReadoutMode.GLOBAL_SHUTTER, ReadoutMode.ROLLING_SHUTTER):
            window.cmb_readout_mode.setCurrentIndex(window.cmb_readout_mode.findData(mode))
            qtbot.waitUntil(lambda: window.active_mode_task is None and window.active_preview_task is None,
                            timeout=10000)
            assert camera.get_readout_mode() == mode
            assert snapshot() == original
            assert camera.get_roi() == (800, 800, 864, 816)
            assert camera.get_delay_time() == 2000e-9
            assert camera.get_external_trigger_input_enabled()
    finally:
        window.close()
