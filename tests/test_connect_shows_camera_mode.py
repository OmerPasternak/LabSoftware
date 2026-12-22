"""The camera window shows the real shutter mode, and connecting never fails because of it.

The camera keeps its shutter mode when the program closes, so the next session
may find it in either mode. No hardware: the PCO driver class and the motor are
replaced by fakes.
"""

import pytest
from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QMessageBox

from hhg_control.camera.drivers import pco_edge
from hhg_control.camera.drivers.base_camera import ReadoutMode
from hhg_control.camera.drivers.mock_camera import MockPcoCamera
from hhg_control.gui.camera.camera_panel import CameraMainWindow

ROLLING, GLOBAL = ReadoutMode.ROLLING_SHUTTER, ReadoutMode.GLOBAL_SHUTTER


@pytest.fixture
def lab(qtbot, monkeypatch, tmp_path):
    """A fake lab: one camera that keeps its mode between connections."""

    class LabCamera(MockPcoCamera):
        """Stands in for the pco.edge; the mode lives in the class, like in the real camera."""

        mode = ROLLING
        switches = []

        def __init__(self, *, serial=None):
            super().__init__()
            self._readout_mode = LabCamera.mode

        def set_readout_mode(self, mode):
            if mode != LabCamera.mode:
                LabCamera.switches.append(mode)
            super().set_readout_mode(mode)
            LabCamera.mode = mode

    monkeypatch.setattr(pco_edge, "PcoEdgeCamera", LabCamera)
    monkeypatch.setattr(CameraMainWindow, "_connect_motor", lambda self, source: None)
    messages = []
    for kind in ("information", "warning"):
        monkeypatch.setattr(QMessageBox, kind, lambda _parent, title, text, *a: messages.append((title, text)))

    class Lab:
        camera = LabCamera
        shown_messages = messages

        def open_window(self):
            settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
            window = CameraMainWindow(metadata_settings=settings)
            qtbot.addWidget(window, before_close_func=self.close)
            window.cmb_camera_source.setCurrentIndex(window.cmb_camera_source.findData("physical"))
            window.txt_storage_dir.setText(str(tmp_path / "scan"))
            for box, value in ((window.spn_roi_x0, 800), (window.spn_roi_x1, 1056),
                               (window.spn_roi_y0, 1052), (window.spn_roi_y1, 1108)):
                box.setValue(value)
            window.spn_frames.setValue(1)
            window.spn_num_steps.setValue(1)
            return window

        def connect(self, window):
            window._connect_camera()
            self.wait_connected(window)

        def wait_connected(self, window):
            qtbot.waitUntil(lambda: window.camera.is_connected and window.active_connect_task is None,
                            timeout=5000)

        def close(self, window):
            window.close()
            qtbot.waitUntil(lambda: not window.camera.is_connected and window.active_disconnect_task is None,
                            timeout=5000)

        def files(self):
            return list((tmp_path / "scan").rglob("*.h5"))

    return Lab()


def log_of(window):
    return window.txt_activity_log.toPlainText()


def test_first_start_says_the_mode_is_not_known_yet(lab):
    window = lab.open_window()
    assert window.cmb_readout_mode.currentIndex() == -1
    assert window.cmb_readout_mode.placeholderText() == "Read when connected"
    assert window.lbl_exposure.text() == "Exposure (ms, 0.5–2,000):"


@pytest.mark.parametrize("mode, maximum_ms", [(GLOBAL, 100.0), (ROLLING, 2000.0)])
def test_next_session_shows_the_mode_the_camera_was_left_in(lab, mode, maximum_ms):
    first = lab.open_window()
    first.cmb_readout_mode.setCurrentIndex(first.cmb_readout_mode.findData(mode))
    lab.connect(first)
    lab.close(first)
    assert lab.camera.mode is mode  # closing leaves the mode as it was set
    lab.camera.switches.clear()

    second = lab.open_window()
    assert second.cmb_readout_mode.currentData() == mode
    assert second.spn_exposure.maximum() == maximum_ms
    lab.connect(second)
    assert second.cmb_readout_mode.currentData() == mode
    assert lab.camera.switches == []  # shown, never re-applied: no reboot


def test_mode_changed_while_connected_is_remembered(lab, qtbot):
    first = lab.open_window()
    lab.connect(first)
    first.cmb_readout_mode.setCurrentIndex(first.cmb_readout_mode.findData(GLOBAL))
    qtbot.waitUntil(lambda: first.active_mode_task is None and lab.camera.mode is GLOBAL, timeout=5000)
    lab.close(first)
    assert lab.open_window().cmb_readout_mode.currentData() == GLOBAL


def test_another_program_changed_the_mode(lab):
    first = lab.open_window()
    lab.connect(first)
    lab.close(first)
    lab.camera.mode = GLOBAL  # e.g. LabVIEW or CamWare
    lab.camera.switches.clear()

    second = lab.open_window()
    assert second.cmb_readout_mode.currentData() == ROLLING
    lab.connect(second)
    assert second.cmb_readout_mode.currentData() == GLOBAL
    assert lab.camera.switches == []
    assert "The camera is in Global Shutter, not Rolling Shutter as shown before connecting" in log_of(second)


def test_long_exposure_with_camera_left_in_global_connects_and_is_lowered(lab):
    lab.camera.mode = GLOBAL
    window = lab.open_window()
    window.spn_exposure.setValue(500.0)
    lab.connect(window)
    assert window.camera.get_exposure_time() == 0.1
    assert window.spn_exposure.value() == 100.0
    assert "Exposure was lowered from 500 ms to 100 ms, the longest Global Shutter allows." in log_of(window)
    assert not lab.shown_messages


def test_long_exposure_in_rolling_is_applied_unchanged(lab):
    window = lab.open_window()
    window.spn_exposure.setValue(500.0)
    lab.connect(window)
    assert window.camera.get_exposure_time() == 0.5
    assert window.spn_exposure.value() == 500.0
    assert "lowered" not in log_of(window)


def test_choosing_global_before_connecting_lowers_the_exposure_box(lab):
    window = lab.open_window()
    window.spn_exposure.setValue(500.0)
    window.cmb_readout_mode.setCurrentIndex(window.cmb_readout_mode.findData(GLOBAL))
    assert window.spn_exposure.value() == 100.0
    assert window.lbl_exposure.text() == "Exposure (ms, 0.5–100):"
    window.cmb_readout_mode.setCurrentIndex(window.cmb_readout_mode.findData(ROLLING))
    assert window.spn_exposure.maximum() == 2000.0


def test_picking_the_mode_already_shown_is_applied(lab):
    first = lab.open_window()
    lab.connect(first)
    lab.close(first)
    lab.camera.mode = GLOBAL
    second = lab.open_window()
    assert second.cmb_readout_mode.currentData() == ROLLING
    second.cmb_readout_mode.activated.emit(second.cmb_readout_mode.currentIndex())  # user picks it again
    second.spn_exposure.setValue(500.0)
    lab.connect(second)
    assert lab.camera.mode is ROLLING
    assert second.camera.get_exposure_time() == 0.5


@pytest.mark.parametrize("left_in, exposure_ms", [(GLOBAL, 1.0), (GLOBAL, 500.0)])
def test_one_click_measurement_waits_when_the_camera_differs(lab, qtbot, left_in, exposure_ms):
    """A measurement never starts with a mode or exposure the window was not showing."""
    first = lab.open_window()
    lab.connect(first)
    lab.close(first)
    lab.camera.mode = left_in
    window = lab.open_window()
    window.spn_exposure.setValue(exposure_ms)

    window._toggle_measurement_scan()
    lab.wait_connected(window)
    qtbot.wait(50)
    assert window.active_scan_task is None and not lab.files()
    assert [title for title, _ in lab.shown_messages] == ["Recording Not Started"]

    window._toggle_measurement_scan()  # the operator has now seen the settings
    qtbot.waitUntil(lambda: window.active_scan_task is None and len(lab.files()) == 1, timeout=10000)


def test_one_click_delay_characterization_waits_too(lab):
    """It records frames straight after connecting, so it needs the same check."""
    lab.camera.mode = GLOBAL
    window = lab.open_window()
    window.delay_diagnostic.start()
    lab.wait_connected(window)
    assert not window.delay_diagnostic.active
    assert [title for title, _ in lab.shown_messages] == ["Recording Not Started"]


def test_camera_left_in_global_reset_is_shown_and_is_no_surprise_next_time(lab):
    """The window cannot select Global Reset, but it must show and remember it."""
    lab.camera.mode = ReadoutMode.GLOBAL_RESET
    first = lab.open_window()
    lab.connect(first)
    lab.close(first)
    second = lab.open_window()
    assert second.cmb_readout_mode.placeholderText() == "Global Reset (current)"
    lab.connect(second)
    assert "The camera is in" not in log_of(second)
    assert lab.camera.switches == []


def test_closing_during_a_one_click_connect_shows_no_message(lab, qtbot):
    lab.camera.mode = GLOBAL
    window = lab.open_window()
    window._toggle_measurement_scan()
    window.close()
    qtbot.waitUntil(lambda: window._close_disconnect_done, timeout=5000)
    assert not lab.shown_messages and not lab.files()


def test_corrupt_remembered_mode_is_ignored(lab, tmp_path):
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    settings.setValue("camera/last_readout_mode", "nonsense")
    settings.sync()
    assert lab.open_window().cmb_readout_mode.placeholderText() == "Read when connected"


def test_one_click_measurement_starts_when_the_window_was_right(lab, qtbot):
    first = lab.open_window()
    first.cmb_readout_mode.setCurrentIndex(first.cmb_readout_mode.findData(GLOBAL))
    lab.connect(first)
    lab.close(first)
    window = lab.open_window()
    window.spn_exposure.setValue(1.0)
    window._toggle_measurement_scan()
    qtbot.waitUntil(lambda: window.active_scan_task is None and len(lab.files()) == 1, timeout=10000)
    assert not lab.shown_messages


def test_one_click_measurement_starts_in_an_explicitly_chosen_mode(lab, qtbot):
    lab.camera.mode = GLOBAL
    window = lab.open_window()
    window.cmb_readout_mode.setCurrentIndex(window.cmb_readout_mode.findData(ROLLING))
    window.spn_exposure.setValue(150.0)
    window._toggle_measurement_scan()
    qtbot.waitUntil(lambda: window.active_scan_task is None and len(lab.files()) == 1, timeout=10000)
    assert lab.camera.mode is ROLLING and window.camera.get_exposure_time() == 0.15
    assert not lab.shown_messages
