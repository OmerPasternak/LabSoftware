"""The camera records at the exposure (ms) the box shows, however it was typed. Fake camera only.

Regression: typing an exposure in live view and then clicking STOP left the new
value in the box, the old one in the camera, and the window locked.
"""

import threading

import h5py
import pytest
from PyQt6.QtCore import QLocale, QPoint, Qt
from PyQt6.QtTest import QTest

from hhg_control.camera.drivers.base_camera import ReadoutMode, TriggerMode
from hhg_control.gui.camera import camera_panel
from hhg_control.gui.camera.camera_panel import CameraMainWindow
from hhg_control.safe_io import filesystem_path
from tests.fakes.camera import MockPcoCamera
from tests.fakes.window import connect_window, record_without_motor


class SmallCamera(MockPcoCamera):
    WIDTH, HEIGHT = 64, 32


@pytest.fixture
def lab(qtbot, tmp_path, monkeypatch):
    """A connected window at 10 ms, set up for one step of two images without the motor."""
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: None)
    window, camera = CameraMainWindow(), SmallCamera()
    qtbot.addWidget(window)
    window.show()
    camera.connect()
    connect_window(qtbot, window, camera)
    window.txt_storage_dir.setText(str(tmp_path))
    for box, value in ((window.spn_roi_x0, 0), (window.spn_roi_y0, 0), (window.spn_roi_x1, 64),
                       (window.spn_roi_y1, 32), (window.spn_frames, 2), (window.spn_num_steps, 1)):
        box.setValue(value)
    record_without_motor(window)
    assert window.spn_exposure.value() == 10.0 and camera.get_requested_exposure_time() == 0.01
    return window, camera  # tests/conftest.py closes the window


def type_exposure(window, text, *, enter=False):
    """Type into the exposure box like an operator; without ``enter`` the text is not committed yet."""
    editor = window.spn_exposure.lineEdit()
    QTest.mouseClick(editor, Qt.MouseButton.LeftButton)
    window.spn_exposure.setFocus()
    editor.selectAll()
    QTest.keyClicks(editor, text)
    if enter:
        QTest.keyClick(editor, Qt.Key.Key_Return)


def stop_live(qtbot, window):
    window._on_stop_clicked()
    qtbot.waitUntil(lambda: window.active_live_task is None, timeout=5000)


def start_live(qtbot, window):
    window._start_live()
    qtbot.waitUntil(lambda: window._frame_count > 0, timeout=5000)


def recorded_exposure_ms(qtbot, window, tmp_path):
    """Wait until the measurement is finished; exposure asked for in its one file, in ms."""
    qtbot.waitUntil(lambda: bool(list(tmp_path.rglob("*.h5"))) and window.active_scan_task is None, timeout=15000)
    (path,) = tmp_path.rglob("*.h5")
    with h5py.File(filesystem_path(path)) as saved:
        return saved.attrs["exposure_time_requested_s"] * 1000


@pytest.mark.parametrize("enter", [False, True])
def test_exposure_typed_in_live_view_survives_stop(qtbot, tmp_path, lab, enter):
    """Type 1, click STOP, click Take Measurement: the file is recorded at 1 ms."""
    window, camera = lab
    start_live(qtbot, window)
    type_exposure(window, "1", enter=enter)
    if not enter:
        window.spn_exposure.interpretText()  # clicking STOP takes the focus, which commits the text
    assert window._exposure_change_pending
    QTest.mouseClick(window.btn_stop, Qt.MouseButton.LeftButton)

    qtbot.waitUntil(lambda: camera.get_requested_exposure_time() == 0.001 and not window._configuration_busy(),
                    timeout=5000)
    qtbot.waitUntil(lambda: not window._command_input_locked and not window._stop_disconnect_pending, timeout=5000)
    assert window.spn_exposure.value() == 1.0
    assert window.active_live_task is None and not window._is_live_active  # STOP still ends the live view
    assert window.lbl_system_status.text() == "Status: Live Paused"

    QTest.mouseClick(window.btn_take_measurement, Qt.MouseButton.LeftButton)
    assert recorded_exposure_ms(qtbot, window, tmp_path) == pytest.approx(1.0)


def test_text_typed_without_enter_is_used_for_the_measurement(qtbot, tmp_path, lab):
    """The button's shortcut or a queued start does not take the focus, so the text is still uncommitted."""
    window, _camera = lab
    type_exposure(window, "1")
    window._toggle_measurement_scan()
    assert recorded_exposure_ms(qtbot, window, tmp_path) == pytest.approx(1.0)


@pytest.mark.parametrize("live", [False, True], ids=["idle", "live"])
def test_one_click_on_take_measurement_is_enough_after_typing(qtbot, tmp_path, lab, live):
    """Leaving the box commits the text and locks the input; the click must still count."""
    window, camera = lab
    if live:
        start_live(qtbot, window)
    type_exposure(window, "1")
    assert window.spn_exposure.value() == 10.0  # not committed yet
    QTest.mouseClick(window.btn_take_measurement, Qt.MouseButton.LeftButton)
    assert recorded_exposure_ms(qtbot, window, tmp_path) == pytest.approx(1.0)
    assert camera.get_requested_exposure_time() == 0.001
    if live:
        qtbot.waitUntil(lambda: window._is_live_active and window.active_live_task is not None, timeout=5000)
        stop_live(qtbot, window)


def test_dragging_off_the_button_takes_the_click_back(qtbot, tmp_path, lab):
    """The measurement moves the motor, so an aborted click must not start it, now or later."""
    window, camera = lab
    type_exposure(window, "1")
    button = window.btn_take_measurement
    QTest.mousePress(button, Qt.MouseButton.LeftButton)
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=QPoint(-20, -20))
    assert not window._measure_after_exposure and not window._exposure_change_pending
    QTest.keyClick(window.spn_exposure, Qt.Key.Key_Return)  # the text is still there and still counts
    qtbot.waitUntil(lambda: camera.get_requested_exposure_time() == 0.001 and not window._configuration_busy(),
                    timeout=5000)
    qtbot.wait(300)
    assert window.active_scan_task is None and not list(tmp_path.rglob("*.h5*"))


def test_a_click_while_the_exposure_is_changing_is_still_ignored(qtbot, tmp_path, lab):
    """The camera is busy and the motor would move: only a click on a free camera starts a measurement."""
    window, camera = lab
    start_live(qtbot, window)
    type_exposure(window, "1", enter=True)
    assert window._exposure_change_pending
    QTest.mouseClick(window.btn_take_measurement, Qt.MouseButton.LeftButton)
    window.btn_take_measurement.click()  # by code, past the input lock
    assert not window._measure_after_exposure
    qtbot.waitUntil(lambda: camera.get_requested_exposure_time() == 0.001 and window._is_live_active
                    and not window._configuration_busy(), timeout=5000)
    qtbot.wait(300)
    assert window.active_scan_task is None and not list(tmp_path.rglob("*.h5*"))
    stop_live(qtbot, window)


def test_the_same_button_still_stops_a_running_measurement(qtbot, tmp_path, lab):
    window, _camera = lab
    window.spn_frames.setValue(2000)  # 20 s at 10 ms: only STOP can end it in time
    QTest.mouseClick(window.btn_take_measurement, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: bool(list(tmp_path.rglob("*.h5.partial"))), timeout=5000)
    assert window.btn_take_measurement.text() == "Stop Measurement"
    QTest.mouseClick(window.btn_take_measurement, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.active_scan_task is None, timeout=5000)
    assert "[SCAN STOPPED]" in window.txt_activity_log.toPlainText()
    assert window.btn_take_measurement.text() == "Continue from Step 1"
    assert not list(tmp_path.rglob("*.h5"))


def test_stop_after_that_click_cancels_the_measurement_but_not_the_exposure(qtbot, tmp_path, lab):
    window, camera = lab
    start_live(qtbot, window)
    type_exposure(window, "1")
    QTest.mouseClick(window.btn_take_measurement, Qt.MouseButton.LeftButton)
    assert window._measure_after_exposure and window._exposure_change_pending
    QTest.mouseClick(window.btn_stop, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: camera.get_requested_exposure_time() == 0.001 and not window._configuration_busy(),
                    timeout=5000)
    qtbot.wait(300)
    assert window.active_scan_task is None and not list(tmp_path.rglob("*.h5*"))


def test_text_typed_in_live_view_is_used_and_live_view_resumes(qtbot, tmp_path, lab):
    window, camera = lab
    start_live(qtbot, window)
    type_exposure(window, "1")
    window._toggle_measurement_scan()
    assert recorded_exposure_ms(qtbot, window, tmp_path) == pytest.approx(1.0)
    qtbot.waitUntil(lambda: window._is_live_active and window.active_live_task is not None, timeout=5000)
    assert camera.get_requested_exposure_time() == 0.001
    stop_live(qtbot, window)


def test_measurement_applies_the_box_when_the_camera_has_another_exposure(qtbot, tmp_path, lab):
    """Whatever left the camera at another exposure, the box decides."""
    window, camera = lab
    camera.set_exposure_time(0.005)
    window._toggle_measurement_scan()
    assert recorded_exposure_ms(qtbot, window, tmp_path) == pytest.approx(10.0)
    assert window.spn_exposure.value() == 10.0
    assert window._run_fingerprint == window._measurement_fingerprint()  # a stopped run could continue


def test_no_measurement_when_the_camera_refuses_the_exposure(qtbot, tmp_path, lab, monkeypatch):
    window, camera = lab

    def refuse(_exposure_s):
        raise RuntimeError("refused")

    with monkeypatch.context() as patch:
        patch.setattr(camera, "set_exposure_time", refuse)
        type_exposure(window, "1")
        window._toggle_measurement_scan()
        qtbot.waitUntil(lambda: "[EXPOSURE ERROR]" in window.txt_activity_log.toPlainText()
                        and window.active_exposure_task is None, timeout=5000)
    assert window.active_scan_task is None and not list(tmp_path.rglob("*.h5"))
    assert window.spn_exposure.value() == 10.0  # the camera's own again


def test_exposure_typed_during_a_preview_image_is_applied_afterwards(qtbot, lab, monkeypatch):
    """A single preview image follows every shutter change; the box used to jump back silently."""
    window, camera = lab
    entered, release = threading.Event(), threading.Event()
    acquire = camera.acquire_frames

    def slow(num_frames):
        entered.set()
        assert release.wait(5)
        return acquire(num_frames)

    monkeypatch.setattr(camera, "acquire_frames", slow)
    try:
        window._capture_single_preview()
        qtbot.waitUntil(entered.is_set, timeout=5000)
        type_exposure(window, "1", enter=True)
        assert window.spn_exposure.value() == 1.0
        assert camera.get_requested_exposure_time() == 0.01  # not while the camera is read
    finally:
        release.set()
    qtbot.waitUntil(lambda: camera.get_requested_exposure_time() == 0.001 and not window._configuration_busy(),
                    timeout=5000)
    assert window.spn_exposure.value() == 1.0


def test_stop_sends_no_exposure_to_a_camera_in_an_unknown_state(qtbot, lab, monkeypatch):
    """If the live view cannot be stopped, STOP disconnects and the typed exposure is not sent."""
    window, camera = lab
    start_live(qtbot, window)
    sent, stop_live, stop_clicked = [], camera.stop_live, threading.Event()
    set_exposure = camera.set_exposure_time

    def fail_once():
        monkeypatch.setattr(camera, "stop_live", stop_live)
        assert stop_clicked.wait(5)  # the exposure is still waiting when STOP is clicked
        raise RuntimeError("unknown camera status")

    def record(exposure_s):
        sent.append(exposure_s)
        set_exposure(exposure_s)

    monkeypatch.setattr(camera, "stop_live", fail_once)
    monkeypatch.setattr(camera, "set_exposure_time", record)
    type_exposure(window, "1", enter=True)
    assert window._exposure_change_pending
    QTest.mouseClick(window.btn_stop, Qt.MouseButton.LeftButton)
    stop_clicked.set()
    qtbot.waitUntil(lambda: not camera.is_connected and window.active_disconnect_task is None, timeout=5000)
    assert 0.001 not in sent
    assert window.spn_exposure.value() == 1.0  # used by the next GO
    assert not window._command_input_locked and not window._configuration_busy()  # GO works again


@pytest.mark.parametrize("setting", ["shutter", "trigger"])
def test_stop_canceling_a_shutter_or_trigger_change_shows_the_camera_and_unlocks(qtbot, lab, setting):
    """STOP cancels these two before they start; the window must show that and keep working."""
    window, camera = lab
    start_live(qtbot, window)
    before = camera.get_readout_mode()
    other = next(mode for mode in (ReadoutMode.GLOBAL_SHUTTER, ReadoutMode.ROLLING_SHUTTER) if mode != before)
    if setting == "shutter":
        window.cmb_readout_mode.setCurrentIndex(window.cmb_readout_mode.findData(other))
    else:
        window.chk_external_trigger.setChecked(True)
    assert window._command_input_locked
    QTest.mouseClick(window.btn_stop, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.active_live_task is None and not window._stop_disconnect_pending, timeout=5000)
    assert camera.get_readout_mode() == before and camera.get_trigger_mode() == TriggerMode.AUTO_SEQUENCE
    assert window.cmb_readout_mode.currentData() in (before, None)
    assert not window.chk_external_trigger.isChecked()
    assert not window._command_input_locked and window.btn_go.isEnabled()


def test_paused_measurement_never_continues_at_another_exposure(qtbot, lab):
    """Steps of one measurement share one exposure: a different one in the box starts a new run."""
    window, _camera = lab
    window.spn_num_steps.setValue(3)
    window._paused_step, window._paused_run_id = 1, "previous"
    window._run_fingerprint = window._measurement_fingerprint()
    window.spn_exposure.blockSignals(True)  # as if the camera had missed the change
    window.spn_exposure.setValue(1.0)
    window.spn_exposure.blockSignals(False)
    window._toggle_measurement_scan()
    assert window._current_run_id != "previous"
    assert window.active_scan_task.start_step == 0 and window.active_scan_task.exposure_s == 0.001
    qtbot.waitUntil(lambda: window.active_scan_task is None, timeout=15000)


@pytest.mark.parametrize("pc_format", ["en_US", "de_DE", "he_IL"])
@pytest.mark.parametrize("typed, shown_ms", [("1", 1.0), ("1.0", 1.0), ("1,0", 1.0), ("1,00", 1.0), ("0,5", 0.5),
                                             ("1.25", 1.25), ("10", 10.0), ("20", 20.0)])
def test_typed_number_is_the_exposure_in_every_number_format(qtbot, pc_format, typed, shown_ms):
    """Qt read "1,0" as 10 ms where the comma separates thousands."""
    before = QLocale()
    QLocale.setDefault(QLocale(pc_format))
    try:
        window = CameraMainWindow()
        qtbot.addWidget(window)
        window.show()
        type_exposure(window, typed, enter=True)
        assert window.spn_exposure.value() == shown_ms
        assert window.spn_exposure.text() == f"{shown_ms:.2f}"
    finally:
        QLocale.setDefault(before)


@pytest.mark.parametrize("click", [QTest.mouseClick, QTest.mouseDClick])
@pytest.mark.parametrize("where", ["left", "right"])
def test_clicking_into_the_box_selects_the_number_so_typing_replaces_it(qtbot, lab, click, where):
    """A 1 typed in front of 10.00 made 110, above the limit, and was dropped: the box stayed at 10.

    A double click on the decimals replaced only them: 10.10.
    """
    window, camera = lab
    editor = window.spn_exposure.lineEdit()
    window.spn_frames.setFocus()
    spot = editor.rect().center()
    spot.setX(3 if where == "left" else editor.width() - 3)
    click(editor, Qt.MouseButton.LeftButton, pos=spot)
    qtbot.waitUntil(lambda: editor.selectedText() == "10.00", timeout=2000)
    QTest.keyClicks(editor, "1")
    QTest.keyClick(editor, Qt.Key.Key_Return)
    assert window.spn_exposure.value() == 1.0
    qtbot.waitUntil(lambda: camera.get_requested_exposure_time() == 0.001, timeout=5000)
