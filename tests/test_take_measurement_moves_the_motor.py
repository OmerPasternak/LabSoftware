"""Take Measurement moves the TC motor to every step without asking.

It never silently records without moving: that needs an answer when the motor
cannot do the scan.
"""

import json

import h5py
import pytest

pytest.importorskip("pytestqt")

import hhg_control.gui.camera.camera_panel as camera_panel
from hhg_control.camera.drivers import pco_edge
from hhg_control.gui.camera.camera_panel import CameraMainWindow
from hhg_control.tc_motor.lab_settings import MOTOR_SETTLE_S
from tests.fakes.camera import MockPcoCamera
from tests.fakes.window import allow_motor_scan, connect_window

REAL_QUESTION = CameraMainWindow._ask_motor_scan  # conftest answers it for camera-only tests


def _set_scan(window, tmp_path, *, start=5.0, step=0.5, steps=3):
    window.txt_storage_dir.setText(str(tmp_path))
    for box, value in ((window.spn_roi_x0, 800), (window.spn_roi_x1, 1056),
                       (window.spn_roi_y0, 1052), (window.spn_roi_y1, 1108)):
        box.setValue(value)
    window.spn_frames.setValue(2)
    window.spn_num_steps.setValue(steps)
    window.spn_start_val.setValue(start)
    window.spn_step_size.setValue(step)


@pytest.fixture
def window(qtbot, tmp_path):
    camera = MockPcoCamera()
    camera.connect()
    camera.set_exposure_time(0.001)
    camera.set_roi((800, 1052, 1056, 1108))
    window = CameraMainWindow()
    qtbot.addWidget(window)
    connect_window(qtbot, window, camera)
    _set_scan(window, tmp_path)
    return window


@pytest.fixture
def moves(window):
    """Every target sent to the fake motor."""
    sent, original = [], window.motor.driver.move_to
    window.motor.driver.move_to = lambda target: (sent.append(target), original(target))[1]
    return sent


@pytest.fixture
def warnings(monkeypatch):
    shown = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: shown.append(args[2]))
    return shown


def _finish(qtbot, window):
    qtbot.waitUntil(lambda: window.active_scan_task is None and window.active_motor_task is None
                    and window.lbl_scan_progress.text().startswith("Scan Progress: Completed"), timeout=30000)


def test_every_step_is_recorded_where_the_motor_really_is(qtbot, window, moves, monkeypatch, tmp_path):
    questions = allow_motor_scan(monkeypatch, window)
    shown, show = [], window._show_motor_status
    monkeypatch.setattr(window, "_show_motor_status",
                        lambda status=None, note="": (show(status, note), shown.append(window.lbl_motor_status.text())))
    assert not hasattr(window, "cmb_scan_axis")  # no choice to get wrong
    window.btn_take_measurement.click()
    _finish(qtbot, window)
    assert moves == [4.95, 5.0, 5.5, 6.0]  # approach, then every step
    files = sorted(tmp_path.rglob("*.h5"))
    assert len(files) == 3
    for path, expected in zip(files, (5.0, 5.5, 6.0)):
        with h5py.File(path, "r") as h5f:
            assert h5f.attrs["scan_parameter_name"] == "TC motor position (mm)"
            assert h5f.attrs["scan_parameter_value"] == pytest.approx(expected)
            assert h5f.attrs["motor_setpoint_mm"] == pytest.approx(expected)
            assert h5f.attrs["motor_position_before_acquisition_mm"] == pytest.approx(expected, abs=1e-3)
            assert h5f.attrs["motor_position_after_acquisition_mm"] == pytest.approx(expected, abs=1e-3)
            assert h5f.attrs["motor_source"] == "physical"
            assert h5f.attrs["motor_settle_s"] == MOTOR_SETTLE_S  # one lab-wide value
    assert questions == []
    log = window.txt_activity_log.toPlainText()
    assert "moves the TC motor from 5.0000 mm to 5.0000 mm" in log
    assert [log.count(f"[MOTOR] Step {n}: ") for n in (1, 2, 3)] == [1, 1, 1]  # both readbacks and drift, per step
    assert window.lbl_motor_status.text() == "6.0000"
    assert len({text for text in shown if 5.5 < float(text) < 6.0}) > 2, shown  # live between two steps


@pytest.fixture
def ask(monkeypatch):
    """Use the real question; press the button named by ``ask.press`` when it appears."""
    from PyQt6.QtWidgets import QMessageBox

    monkeypatch.setattr(CameraMainWindow, "_ask_motor_scan", REAL_QUESTION)

    class Ask:
        press, texts, buttons, default = "Cancel", [], [], []

    Ask.texts, Ask.buttons, Ask.default = [], [], []

    def execute(box):
        Ask.texts.append(box.text())
        Ask.buttons.append([button.text().replace("&", "") for button in box.buttons()])
        Ask.default.append(box.defaultButton().text().replace("&", ""))
        [button] = [b for b in box.buttons() if b.text().replace("&", "") == Ask.press]
        button.click()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", execute)
    return Ask


@pytest.mark.parametrize("start, first_moves", [(12.0, [11.95, 12.0, 12.5, 13.0]), (1.0, [0.95, 1.0, 1.5, 2.0])])
def test_starting_elsewhere_moves_there_and_records_without_asking(qtbot, window, moves, ask, tmp_path,
                                                                   start, first_moves):
    """The motor stands at 5 mm: one click goes to Start, on either side, and records."""
    window.spn_start_val.setValue(start)
    window.spn_step_size.setValue(0.5)
    window.btn_take_measurement.click()
    _finish(qtbot, window)
    assert ask.texts == [] and moves == first_moves
    files = sorted(tmp_path.rglob("*.h5"))
    assert len(files) == 3
    with h5py.File(files[0], "r") as h5f:
        assert h5f.attrs["motor_position_before_acquisition_mm"] == pytest.approx(start, abs=1e-3)
    assert f"moves the TC motor from 5.0000 mm to {start:.4f} mm" in window.txt_activity_log.toPlainText()


@pytest.mark.parametrize("start", [5.0, 9.0])  # where the motor stands, and elsewhere
def test_one_step_records_once_at_start(qtbot, window, moves, ask, tmp_path, start):
    """The way to record at a single position; it is approached like every scan start."""
    window.spn_num_steps.setValue(1)
    window.spn_start_val.setValue(start)
    window.btn_take_measurement.click()
    _finish(qtbot, window)
    assert ask.texts == [] and moves == [round(start - 0.05, 4), start]
    [path] = tmp_path.rglob("*.h5")
    with h5py.File(path, "r") as h5f:
        assert h5f.attrs["motor_position_before_acquisition_mm"] == pytest.approx(start, abs=1e-3)


def test_stop_works_on_the_way_to_a_far_start(qtbot, window, moves, ask, tmp_path):
    """Nobody confirmed the motion, so STOP must end it before Start is reached."""
    window.spn_start_val.setValue(35.0)
    window.spn_step_size.setValue(0.5)
    window.btn_take_measurement.click()
    qtbot.waitUntil(lambda: bool(moves), timeout=10000)
    window._on_stop_clicked()
    qtbot.waitUntil(lambda: window.active_scan_task is None and window.active_motor_task is None, timeout=30000)
    assert moves == [34.95] and not list(tmp_path.rglob("*.h5"))
    status = window.motor.snapshot()
    assert not status.is_moving and status.position_mm < 34.95


def test_record_without_moving_is_one_continuous_labelled_recording(qtbot, window, moves, ask, tmp_path):
    """The original 'Label only' measurement, with any label and the motor connected."""
    ask.press = "Record without moving"
    window.txt_scan_param.setText("Gas pressure")
    window.spn_start_val.setValue(-3.0)  # a label may be anything; the motor cannot go there, so it asks
    window._toggle_measurement_scan()
    _finish(qtbot, window)
    files = sorted(tmp_path.rglob("*.h5"))
    assert len(ask.texts) == 1 and moves == [] and len(files) == 3
    assert window.scan_manager.last_scan_pipeline["continuous_recording"]
    with h5py.File(files[0], "r") as h5f:
        assert h5f.attrs["scan_parameter_name"] == "Gas pressure" and h5f.attrs["scan_parameter_value"] == -3.0
        assert not [key for key in h5f.attrs if key.startswith("motor_")]
    assert "labels only" in window.txt_activity_log.toPlainText()


def test_recording_without_moving_applies_to_that_measurement_only(qtbot, window, moves, ask):
    """The answer may not turn a later scan into labels."""
    ask.press = "Record without moving"
    window.spn_start_val.setValue(-3.0)
    window._toggle_measurement_scan()
    _finish(qtbot, window)
    assert moves == [] and len(ask.texts) == 1
    window.spn_start_val.setValue(5.0)
    window.spn_step_size.setValue(0.5)
    window.lbl_scan_progress.setText("")  # _finish waits for the next "Completed"
    window._toggle_measurement_scan()
    _finish(qtbot, window)
    assert moves == [4.95, 5.0, 5.5, 6.0] and len(ask.texts) == 1


def test_take_measurement_during_live_view_moves_the_motor(qtbot, window, moves, ask):
    window._start_live()
    qtbot.waitUntil(lambda: window._frame_count > 0, timeout=5000)
    window.btn_take_measurement.click()
    _finish(qtbot, window)
    assert moves == [4.95, 5.0, 5.5, 6.0] and ask.texts == []


def test_position_keeps_updating_while_recording_without_moving(qtbot, window, tmp_path):
    window.spn_exposure.setValue(20)
    qtbot.waitUntil(lambda: window.camera.get_exposure_time() == 0.02 and window.active_exposure_task is None,
                    timeout=5000)
    window.spn_frames.setValue(100)
    window.spn_num_steps.setValue(2)  # about 4 s of recording
    window.spn_start_val.setValue(-3.0)  # asked, and answered with "Record without moving" (conftest)
    window._toggle_measurement_scan()
    qtbot.waitUntil(lambda: getattr(window.active_scan_task, "step_attempted", False), timeout=15000)
    window.motor.driver._position = 5.0321  # moved by hand
    qtbot.waitUntil(lambda: window.lbl_motor_status.text() == "5.0321", timeout=5000)
    assert window._scan_running()  # updated during the measurement, not by the read after it
    _finish(qtbot, window)


@pytest.mark.parametrize("start, step", [(0.0, 0.5), (39.0, 0.5), (-1.0, 0.5), (45.0, -0.5), (1.0, -0.5)])
def test_scan_touching_an_end_is_refused_with_the_message(window, moves, ask, tmp_path, start, step):
    window.spn_start_val.setValue(start)
    window.spn_step_size.setValue(step)
    window._toggle_measurement_scan()
    assert window.active_scan_task is None and moves == [] and not list(tmp_path.iterdir())
    assert len(ask.texts) == 1 and ask.texts[0].startswith("Choose a value between 0 and 40")
    assert sorted(ask.buttons[0]) == ["Cancel", "Record without moving"] and ask.default == ["Cancel"]
    assert "nothing moved" in window.txt_activity_log.toPlainText()


def test_start_too_close_for_the_approach_is_explained(window, moves, ask):
    window.spn_start_val.setValue(0.03)
    window._toggle_measurement_scan()
    assert window.active_scan_task is None and moves == []
    assert "to -0.0200 mm" in ask.texts[0] and "a little further" in ask.texts[0]


def _motor_in_json(tmp_path):
    """The motor entry of the measurement's three .verification.json files: only the first has one."""
    files = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(tmp_path.rglob("*.verification.json"))]
    assert len(files) == 3 and all(item["status"] == "VERIFIED" for item in files)
    assert ["parameters" in item for item in files] == [True, False, False]
    return files[0]["parameters"]["motor"]


def test_json_says_where_the_motor_was_moved_to(qtbot, window, moves, ask, tmp_path):
    window.spn_start_val.setValue(12.0)
    window.spn_step_size.setValue(0.5)
    window.btn_take_measurement.click()
    _finish(qtbot, window)
    motor = _motor_in_json(tmp_path)
    assert motor["moved_by_program"] and motor["target_mm"] == 12.0
    assert motor["position_mm"] == pytest.approx(12.0, abs=1e-3)
    assert motor["position_after_recording_mm"] == pytest.approx(12.0, abs=1e-3)


def test_json_says_where_the_motor_stood_without_asking_it_again(qtbot, window, moves, ask, tmp_path, monkeypatch):
    """The position on the screen is used: reading it once more would delay the recording."""
    window.motor.driver._position = 5.0321  # moved by hand
    qtbot.waitUntil(lambda: window.lbl_motor_status.text() == "5.0321", timeout=5000)
    window._motor_poll_timer.stop()  # only the regular refresh may ask; from here on nobody does
    qtbot.waitUntil(lambda: window._motor_poll_task is None, timeout=5000)
    events, original = [], window.motor.snapshot
    monkeypatch.setattr(window.motor, "snapshot", lambda: (events.append("motor asked"), original())[1])
    ask.press = "Record without moving"
    window.spn_start_val.setValue(-3.0)
    window._toggle_measurement_scan()
    window.active_scan_task.scan_finished.connect(lambda *_: events.append("recorded"))
    _finish(qtbot, window)
    assert events == ["recorded", "motor asked"]  # only afterwards, to refresh the shown position
    motor = _motor_in_json(tmp_path)
    assert moves == [] and motor["moved_by_program"] is False
    assert motor["position_mm"] == pytest.approx(5.0321) and motor["read_utc"].startswith("20")


@pytest.mark.parametrize("why", ["failed", "old", "busy"])
def test_a_position_that_is_not_current_is_not_given_as_one(qtbot, window, why):
    window._motor_poll_timer.stop()
    qtbot.waitUntil(lambda: window._motor_poll_task is None, timeout=5000)
    assert window._standing_motor()["position_mm"] == pytest.approx(5.0)
    if why == "failed":
        window._motor_poll_failed = True
    elif why == "old":
        window._motor_position_read_at -= camera_panel.MOTOR_POSITION_STALE_S + 1
    else:
        window.active_motor_task = object()
    try:
        found = window._standing_motor()
    finally:
        window.active_motor_task = None
    assert found["position_mm"] is None and "last known position 5.0" in found["note"]


def _disconnect_motor(qtbot, window):
    window._disconnect_motor()
    qtbot.waitUntil(lambda: window.motor is None and window.active_motor_task is None, timeout=5000)


@pytest.mark.parametrize("press", ["Cancel", "Record without moving"])
def test_without_a_motor_it_asks_and_never_pretends(qtbot, window, ask, tmp_path, press):
    _disconnect_motor(qtbot, window)
    ask.press = press
    window._toggle_measurement_scan()
    assert "will NOT move" in ask.texts[0]
    assert sorted(ask.buttons[0]) == ["Cancel", "Record without moving"] and ask.default == ["Cancel"]
    if press == "Cancel":
        assert window.active_scan_task is None and not list(tmp_path.rglob("*.h5"))
        return
    _finish(qtbot, window)
    assert len(list(tmp_path.rglob("*.h5"))) == 3
    assert _motor_in_json(tmp_path) == {"position_mm": None, "moved_by_program": False,
                                        "note": "TC motor not connected"}


def test_one_click_measurement_waits_for_the_motor_to_connect(qtbot, monkeypatch, tmp_path):
    """The camera connects first; the measurement must not start before the motor is ready."""
    monkeypatch.setattr(pco_edge, "PcoEdgeCamera", lambda *, serial=None: MockPcoCamera())
    window = CameraMainWindow()
    qtbot.addWidget(window)
    _set_scan(window, tmp_path)
    window.spn_exposure.setValue(1.0)
    window._known_readout_mode = camera_panel.ReadoutMode.ROLLING_SHUTTER
    questions = allow_motor_scan(monkeypatch, window)
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: pytest.fail(args[2]))
    window._toggle_measurement_scan()
    _finish(qtbot, window)
    assert "Waiting for the TC motor" in window.txt_activity_log.toPlainText()
    assert questions == [] and len(list(tmp_path.rglob("*.h5"))) == 3
    assert window.motor.driver.get_position() == pytest.approx(6.0)


def test_waiting_measurement_is_not_lost_while_a_camera_setting_is_applied(qtbot, window, moves, monkeypatch):
    allow_motor_scan(monkeypatch, window)
    busy = [True]
    real = window._configuration_busy
    monkeypatch.setattr(window, "_configuration_busy", lambda: busy[0] or real())
    window._measure_when_motor_ready = True
    window._read_motor_position()
    qtbot.waitUntil(lambda: window.active_motor_task is None, timeout=5000)
    qtbot.wait(300)
    assert window.active_scan_task is None and moves == []
    busy[0] = False
    _finish(qtbot, window)
    assert moves[-1] == 6.0


def test_waiting_measurement_never_starts_behind_an_open_question(qtbot, window, moves, monkeypatch):
    questions = allow_motor_scan(monkeypatch, window)
    open_box = [object()]
    monkeypatch.setattr(camera_panel.QApplication, "activeModalWidget", lambda: open_box[0])
    window._measure_when_motor_ready = True
    window._start_waiting_measurement()
    qtbot.wait(300)
    assert questions == [] and window.active_scan_task is None and moves == []
    open_box[0] = None
    _finish(qtbot, window)
    assert questions == [] and moves == [4.95, 5.0, 5.5, 6.0]


def test_a_new_click_replaces_the_waiting_measurement(qtbot, window, ask):
    window._measure_when_motor_ready = True
    window.spn_start_val.setValue(0.0)  # the motor cannot go there: asked, and answered with Cancel
    window._toggle_measurement_scan()
    window._read_motor_position()
    qtbot.waitUntil(lambda: window.active_motor_task is None, timeout=5000)
    qtbot.wait(200)
    assert len(ask.texts) == 1 and window.active_scan_task is None


def test_stop_cancels_a_measurement_waiting_for_the_motor(qtbot, window, moves):
    window._measure_when_motor_ready = True
    window._on_stop_clicked()
    window._read_motor_position()
    qtbot.waitUntil(lambda: window.active_motor_task is None, timeout=5000)
    qtbot.wait(100)
    assert window.active_scan_task is None and moves == []


def test_continue_never_mixes_real_positions_with_labels(qtbot, window, moves, ask, tmp_path):
    window._toggle_measurement_scan()
    window.active_scan_task.step_completed.connect(
        lambda step, *_: step == 0 and window.active_scan_task.request_abort())
    qtbot.waitUntil(lambda: window.active_scan_task is None and window.active_motor_task is None, timeout=30000)
    stopped_at = window._paused_step
    assert stopped_at in (1, 2) and window.txt_scan_param.isReadOnly()  # editing it would drop the pause
    window._toggle_measurement_scan()
    _finish(qtbot, window)
    assert ask.texts == [] and moves[-1] == 6.0  # Continue does not ask either
    names = set()
    for path in tmp_path.rglob("*.h5"):
        with h5py.File(path, "r") as h5f:
            names.add(h5f.attrs["scan_parameter_name"])
            assert "motor_setpoint_mm" in h5f.attrs
    assert names == {"TC motor position (mm)"} and len(list(tmp_path.rglob("*.h5"))) == 3
    assert "TC motor position: 6.0000" in window.lbl_scan_progress.text()
    assert not window.txt_scan_param.isReadOnly() and window.txt_scan_param.text() == "Delay Stage (mm)"


def test_a_double_click_on_cut_cannot_start_the_motor(qtbot, window):
    """Cut disappears when pressed; a second click there must not hit Take Measurement, which moves at once."""
    cut, take = window.btn_cut_measurement, window.btn_take_measurement
    window._paused_step = 1  # as after 'Stop Measurement' mid-scan
    cut.setVisible(True)
    window.show()
    qtbot.waitUntil(lambda: window.childAt(cut.mapTo(window, cut.rect().center())) is cut, timeout=5000)
    corners = [cut.mapTo(window, point) for point in (cut.rect().topLeft(), cut.rect().center(),
                                                     cut.rect().bottomRight())]
    cut.click()
    qtbot.wait(100)  # the row is laid out again
    assert cut.isHidden() and window.childAt(take.mapTo(window, take.rect().center())) is take
    assert [window.childAt(point) is take for point in corners] == [False] * 3


@pytest.mark.parametrize("moved", [False, True])
def test_continue_with_changed_settings_keeps_the_motor_choice(qtbot, window, moves, ask, moved):
    """Changed settings make Continue a new run from step 1; it must not start or stop moving the motor."""
    ask.press = "Record without moving"
    motor = window.motor
    window.spn_exposure.setValue(20)
    qtbot.waitUntil(lambda: window.camera.get_exposure_time() == 0.02 and window.active_exposure_task is None,
                    timeout=5000)
    window.spn_frames.setValue(20)  # long enough to stop it on the way
    if not moved:
        window.motor = None  # not connected: asked, and recorded without moving
    window._toggle_measurement_scan()
    qtbot.waitUntil(lambda: getattr(window.active_scan_task, "step_attempted", False), timeout=15000)
    window._on_stop_clicked()
    qtbot.waitUntil(lambda: window.active_scan_task is None and window.active_motor_task is None, timeout=30000)
    assert window.btn_take_measurement.text().startswith("Continue")
    assert len(ask.texts) == (0 if moved else 1)
    window.motor = motor  # connected again, so nothing but the earlier answer keeps it still
    moves.clear()
    window.spn_frames.setValue(2)
    assert window._paused_step is not None  # the button still says Continue
    window.btn_take_measurement.click()
    _finish(qtbot, window)
    assert "Acquisition settings or destination changed" in window.txt_activity_log.toPlainText()
    assert len(ask.texts) == (0 if moved else 1) and moves == ([4.95, 5.0, 5.5, 6.0] if moved else [])


def test_waiting_measurement_is_dropped_when_another_recording_runs(qtbot, window, moves):
    """The motor must not start moving when e.g. an ROI speed test ends, long after the click."""
    window._measure_when_motor_ready = True
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(window, "_scan_running", lambda: True)
        window._start_waiting_measurement()
    assert "was dropped" in window.txt_activity_log.toPlainText()
    window._read_motor_position()
    qtbot.waitUntil(lambda: window.active_motor_task is None, timeout=5000)
    qtbot.wait(200)
    assert window.active_scan_task is None and moves == []


def test_continue_moves_the_motor_and_refuses_without_it(qtbot, window, moves, warnings, monkeypatch, tmp_path):
    allow_motor_scan(monkeypatch, window)
    window._toggle_measurement_scan()
    window.active_scan_task.step_completed.connect(
        lambda step, *_: step == 0 and window.active_scan_task.request_abort())
    qtbot.waitUntil(lambda: window.active_scan_task is None and window.active_motor_task is None, timeout=30000)
    stopped_at = window._paused_step
    assert stopped_at in (1, 2)
    motor, window.motor = window.motor, None
    window._toggle_measurement_scan()
    assert window.active_scan_task is None and "not ready" in warnings[-1]
    assert window._paused_step == stopped_at  # still there to continue
    window.motor = motor
    window._toggle_measurement_scan()
    _finish(qtbot, window)
    assert moves[-1] == 6.0 and len(list(tmp_path.rglob("*.h5"))) == 3
