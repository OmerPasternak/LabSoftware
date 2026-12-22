"""Continue after STOP or an error in TC motor scans, and the shutter-mode lock.

Simulated camera and simulated motor only. Covers:
- a STOP between steps resumes at the first step that is not saved yet (a
  saved step is never offered again);
- an error mid-scan offers "Continue from Step N" for the interrupted step,
  but not after a file verification failure or before any step began;
- the shutter-mode selector stays enabled but refuses changes while a
  measurement is running or paused.
"""

import json
import types

import h5py
import pytest

pytest.importorskip("pytestqt")

from hhg_control.camera.drivers.base_camera import ReadoutMode
from tests.fakes.camera import MockPcoCamera
from tests.fakes.window import connect_window
from hhg_control.camera.payload import combine_errors
from hhg_control.camera.sequencer.capture_pipeline import ClosedFilePipeline, FileVerificationError
from hhg_control.camera.sequencer.scan_manager import CameraScanManager
from hhg_control.gui.camera.camera_panel import CameraMainWindow
from hhg_control.gui.camera.workers import ScanSequenceTask
import hhg_control.gui.camera.camera_panel as camera_panel
from hhg_control.scan.motor_scan import MotorScanPlan
from tests.fakes.motor import SIMULATED_SCAN_MOTOR_LIMITS
from hhg_control.tc_motor.drivers.base import MotorError
from tests.fakes.motor import MockMotor
from hhg_control.tc_motor.sequencer import MotorSequencer


def _task(tmp_path, num_steps=4, frames=4, clock=None):
    camera = MockPcoCamera()
    camera.connect()
    camera.set_exposure_time(0.001)
    camera.set_roi((1024, 1072, 1536, 1088))
    manager = CameraScanManager(camera, tmp_path, writer_queue_byte_budget=64 * 2**20,
                                writer_memory_reserve_bytes=0)
    mock_options = {} if clock is None else {"clock": clock}
    motor = MotorSequencer(MockMotor(SIMULATED_SCAN_MOTOR_LIMITS, initial_position_mm=5.0, **mock_options),
                           poll_interval_s=0.01)
    motor.connect()
    plan = MotorScanPlan(5.0, 0.01, num_steps, frames, settle_s=0.0, approach_mm=0.02)
    task = ScanSequenceTask(manager, "Resume", "TC", 5.0, 0.01, num_steps, frames,
                            motor=motor, motor_plan=plan, motor_source="simulated")
    events = {"completed": [], "aborted": [], "finished": [], "errors": []}
    task.step_completed.connect(lambda step, *rest: events["completed"].append(step))
    task.scan_aborted.connect(lambda step, *rest: events["aborted"].append(step))
    task.scan_finished.connect(lambda total: events["finished"].append(total))
    task.error_occurred.connect(lambda message: events["errors"].append(message))
    return task, motor, events


def _fail_move_to(motor, target_mm):
    """Make the simulated motor raise a serial-style fault for one target."""
    original = motor.driver.move_to

    def move_to(target):
        if abs(target - target_mm) < 1e-9:
            raise MotorError("simulated serial fault")
        return original(target)

    motor.driver.move_to = move_to
    return original


def test_stop_between_motor_steps_resumes_at_first_unsaved_step(qapp, tmp_path):
    task, _, events = _task(tmp_path)

    def stop_after_second_step(step, *rest):
        if step == 1:
            task.request_abort()  # STOP after Step 2 was saved, before Step 3 moves

    task.step_completed.connect(stop_after_second_step)
    task.run()
    assert events["completed"] == [0, 1]
    assert events["aborted"] == [2]  # GUI offers "Continue from Step 3", never Step 2 again
    assert len(list(tmp_path.glob("*.h5"))) == 2


def test_stop_after_the_last_motor_step_reports_finished(qapp, tmp_path):
    task, _, events = _task(tmp_path, num_steps=2)
    task.step_completed.connect(lambda step, *rest: step == 1 and task.request_abort())
    task.run()
    assert events["completed"] == [0, 1]
    assert events["aborted"] == [] and events["finished"] == [2]


def test_stop_while_the_stage_moves_stops_it_before_the_next_step_is_recorded(qapp, tmp_path):
    """STOP during a move stops the stage at once; the unfinished step is offered again.

    The simulated stage runs on a test clock. Once the move to Step 3 (5.02 mm)
    has been sent, the clock is frozen, so the stage is provably still moving
    when STOP arrives: only the STOP command can end that move.
    """
    now, frozen = [0.0], []

    def clock():
        if not frozen:
            now[0] += 0.005  # every reading advances the simulated time by 5 ms
        return now[0]

    task, motor, events = _task(tmp_path, clock=clock)
    driver = motor.driver
    original_move, original_stop = driver.move_to, driver.stop
    stops = []

    def move_to(target):
        result = original_move(target)
        if abs(target - 5.02) < 1e-9:
            frozen.append(True)        # mid-move from now on
            assert driver.is_moving()
            task.request_abort()       # the user presses STOP during the move
        return result

    def stop():
        stops.append(driver.get_position())
        return original_stop()

    driver.move_to, driver.stop = move_to, stop
    task.run()
    assert events["completed"] == [0, 1]
    assert events["aborted"] == [2]          # GUI offers "Continue from Step 3"
    assert events["errors"] == []            # a STOP, not a fault
    assert stops, "STOP during the move did not reach the stage"
    assert not driver.is_moving()
    assert driver.get_position() == pytest.approx(5.01)  # stopped before the new target
    assert len(list(tmp_path.glob("*.h5"))) == 2         # nothing recorded for Step 3


def test_motor_error_mid_scan_offers_the_interrupted_step(qapp, tmp_path):
    task, motor, events = _task(tmp_path)
    _fail_move_to(motor, 5.02)  # the move to Step 3 fails
    task.run()
    assert events["completed"] == [0, 1]
    assert events["errors"] and "simulated serial fault" in events["errors"][0]
    assert task.resume_step_after_error == 2


def test_resume_step_is_withheld_when_continuing_would_be_unsafe(qapp, tmp_path):
    task, _, _ = _task(tmp_path)
    assert task._resume_step_for(RuntimeError("preflight refused")) is None  # no step began
    task.step_attempted, task._next_step = True, 2
    assert task._resume_step_for(RuntimeError("frame timeout")) == 2
    try:
        try:
            raise FileVerificationError("pixel mismatch in step 1")
        except FileVerificationError as inner:
            raise RuntimeError("scan cleanup") from inner
    except RuntimeError as outer:
        assert task._resume_step_for(outer) is None  # an earlier file is FAILED
    combined = combine_errors(RuntimeError("frame timeout"), FileVerificationError("worker exited"),
                              "verifying the already-closed step files failed")
    assert task._resume_step_for(combined) is None  # storage failure in the cleanup half
    task._next_step = task.num_steps
    assert task._resume_step_for(RuntimeError("late storage error")) is None  # all saved


@pytest.mark.parametrize("status, expected", [("VERIFIED", 2), ("UNVERIFIED", None),
                                              ("FAILED", None), ("PENDING", None), (None, None)])
def test_continue_needs_every_saved_step_file_verified(qapp, tmp_path, status, expected):
    task, _, _ = _task(tmp_path)
    task.step_attempted, task._next_step = True, 2
    saved = [tmp_path / "Resume_step0.h5", tmp_path / "Resume_step1.h5"]
    for path in saved:
        path.write_bytes(b"")
    (saved[0].with_suffix(".verification.json")).write_text(json.dumps({"status": "VERIFIED"}))
    if status is not None:  # None: the second file has no sidecar at all
        (saved[1].with_suffix(".verification.json")).write_text(json.dumps({"status": status}))
    task._saved_files = saved
    assert task._resume_step_for(RuntimeError("frame timeout")) == expected


def test_a_camera_error_waits_for_earlier_step_files_to_verify(tmp_path, monkeypatch):
    """A non-storage error finishes the closed files' checks before teardown."""
    drained = []
    original = ClosedFilePipeline.finish_after_error

    def spy(self):
        drained.append(len(self.pending))
        return original(self)

    monkeypatch.setattr(ClosedFilePipeline, "finish_after_error", spy)
    camera = MockPcoCamera()
    camera.connect()
    camera.set_exposure_time(0.001)
    camera.set_roi((1024, 1072, 1536, 1088))
    manager = CameraScanManager(camera, tmp_path, writer_queue_byte_budget=64 * 2**20,
                                writer_memory_reserve_bytes=0)

    def fail_at_third_step(step, value):
        if step == 2:
            raise RuntimeError("simulated camera fault")

    with pytest.raises(RuntimeError, match="simulated camera fault"):
        for _ in manager.execute_scan(experiment_name="Drain", param_name="P", start_value=0.0,
                                      step_size=1.0, num_steps=4, num_frames=4,
                                      on_step_start=fail_at_third_step):
            pass
    assert len(drained) == 1
    reports = sorted(tmp_path.rglob("*.verification.json"))
    assert len(reports) == 2
    assert [json.loads(r.read_text())["status"] for r in reports] == ["VERIFIED", "VERIFIED"]


def _connected_window(qtbot, tmp_path):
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


def _wait_scan_idle(qtbot, window):
    qtbot.waitUntil(lambda: window.active_scan_task is None, timeout=30000)


def test_scan_error_offers_continue_and_finishes_in_the_same_folder(qtbot, tmp_path, monkeypatch):
    window = _connected_window(qtbot, tmp_path)
    warnings = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    window.cmb_scan_axis.setCurrentIndex(window.cmb_scan_axis.findData("tc_motor"))
    window.txt_file_header.setText("Resume after error")
    window.spn_frames.setValue(2)
    window.spn_num_steps.setValue(3)
    window.spn_start_val.setValue(5.0)
    window.spn_step_size.setValue(0.01)
    monkeypatch.setattr(camera_panel.QMessageBox, "question",
                        lambda *args, **kwargs: camera_panel.QMessageBox.StandardButton.Yes)
    original = _fail_move_to(window.motor, 5.02)

    window._toggle_measurement_scan()
    _wait_scan_idle(qtbot, window)
    assert warnings and "Continue from Step 3" in warnings[-1]
    assert window._paused_step == 2
    assert window.btn_take_measurement.text() == "Continue from Step 3"
    assert not window.btn_cut_measurement.isHidden()  # the test window itself is never shown
    folder = tmp_path / "Resume_after_error"
    assert len(list(folder.glob("*.h5"))) == 2

    window.motor.driver.move_to = original  # the cause is fixed
    qtbot.waitUntil(lambda: window.active_motor_task is None)
    window._toggle_measurement_scan()
    _wait_scan_idle(qtbot, window)
    assert window._paused_step is None
    files = sorted(folder.glob("*.h5"))
    steps = []
    for path in files:
        with h5py.File(path, "r") as h5f:
            assert h5f.attrs["complete"]
            steps.append(int(h5f.attrs["step_index"]))
    assert sorted(steps) == [0, 1, 2]  # every step exactly once, one folder, one run


def test_connect_logs_the_pinned_camera_settings(qtbot, tmp_path):
    window = _connected_window(qtbot, tmp_path)
    log = window.txt_activity_log.toPlainText()
    assert "Timestamp binary (row 0, columns 0-13" in log
    assert "noise filter off" in log and "pixel rate" in log


def test_scan_ending_exactly_at_the_motor_limit_is_refused_before_any_folder(qtbot, tmp_path, monkeypatch):
    window = _connected_window(qtbot, tmp_path)
    window.motor.driver._encoder_increment_mm = 3.53932e-05  # the lab stage's encoder count
    warnings = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    window.cmb_scan_axis.setCurrentIndex(window.cmb_scan_axis.findData("tc_motor"))
    window.txt_file_header.setText("Endpoint")
    window.spn_frames.setValue(2)
    window.spn_num_steps.setValue(3)
    window.spn_start_val.setValue(39.98)
    window.spn_step_size.setValue(0.01)  # last setpoint exactly 40.0 mm, the limit
    window._toggle_measurement_scan()
    assert window.active_scan_task is None
    assert warnings and "40" in warnings[-1]
    assert not (tmp_path / "Endpoint").exists()  # refused before the folder is made


def test_shutter_mode_change_is_refused_while_a_measurement_is_paused(qtbot, tmp_path, monkeypatch):
    window = _connected_window(qtbot, tmp_path)
    warnings = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    before = window.camera._readout_mode
    other = window.cmb_readout_mode.findData(
        ReadoutMode.GLOBAL_SHUTTER if before != ReadoutMode.GLOBAL_SHUTTER else ReadoutMode.ROLLING_SHUTTER)
    window._paused_step = 1  # as after 'Stop Measurement' mid-scan
    assert window.cmb_readout_mode.isEnabled()  # never greyed out
    window.cmb_readout_mode.setCurrentIndex(other)
    assert warnings and "paused at Step 2" in warnings[-1]
    assert window.cmb_readout_mode.currentData() == before  # snapped back
    assert window.active_mode_task is None and window.camera._readout_mode == before
    window._paused_step = None


def test_shutter_mode_change_is_refused_while_a_scan_runs(qtbot, tmp_path, monkeypatch):
    window = _connected_window(qtbot, tmp_path)
    warnings = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    before = window.camera._readout_mode
    other = window.cmb_readout_mode.findData(
        ReadoutMode.GLOBAL_SHUTTER if before != ReadoutMode.GLOBAL_SHUTTER else ReadoutMode.ROLLING_SHUTTER)
    window.active_scan_task = types.SimpleNamespace(isRunning=lambda: True)
    try:
        window.cmb_readout_mode.setCurrentIndex(other)
        assert warnings and "while a measurement or test is running" in warnings[-1]
        assert window.cmb_readout_mode.currentData() == before
        assert window.active_mode_task is None and window.camera._readout_mode == before
    finally:
        window.active_scan_task = None
