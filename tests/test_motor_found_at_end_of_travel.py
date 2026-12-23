"""The TC motor may be found at 0 or 40 mm; it connects there but is never sent there."""

import pytest

from tests.fakes.camera import MockPcoCamera
from tests.fakes.motor import SIMULATED_SCAN_MOTOR_LIMITS, MockMotor
from hhg_control.scan.motor_scan import MotorScanPlan, preflight_motor_scan
from hhg_control.tc_motor.sequencer import MotorSequencer


def _motor_at(position_mm):
    sequencer = MotorSequencer(
        MockMotor(SIMULATED_SCAN_MOTOR_LIMITS, initial_position_mm=position_mm,
                  encoder_increment_mm=3.53932e-05, hard_travel_mm=(0.0, 40.0)),
        poll_interval_s=0.01)
    sequencer.connect()
    return sequencer


@pytest.mark.parametrize("start", [0.0, 40.0])
def test_scan_preflight_accepts_the_start_but_not_a_setpoint_there(start):
    motor = _motor_at(start)
    preflight_motor_scan(motor, MotorScanPlan(20.0, 0.1, 3, 1))
    with pytest.raises(ValueError):
        preflight_motor_scan(motor, MotorScanPlan(start, 0.1, 1, 1, approach_mm=0))
    motor.disconnect()


@pytest.mark.parametrize("start, inward", [(0.0, 1.0), (40.0, 39.0)])
def test_camera_window_connects_at_an_end_and_moves_only_inward(qtbot, monkeypatch, start, inward):
    import hhg_control.gui.camera.camera_panel as camera_panel
    from tests.fakes.window import connect_window

    monkeypatch.setattr(camera_panel, "create_scan_motor", lambda: _motor_at(start))
    window = camera_panel.CameraMainWindow()
    qtbot.addWidget(window)
    camera = MockPcoCamera()
    camera.connect()
    connect_window(qtbot, window, camera)

    def move(**where):
        window._move_motor(**where)
        qtbot.waitUntil(lambda: window.active_motor_task is None, timeout=20000)
        return window.motor.snapshot().position_mm

    assert window.lbl_motor_status.text() == f"{start:.4f}"
    messages = []
    monkeypatch.setattr(camera_panel.QMessageBox, "warning", lambda *args: messages.append(args[-1]))
    assert move(target_mm=start) == start  # refused: nothing moves
    assert move(delta_mm=0.01 if start == 40.0 else -0.01) == start  # refused: past the end
    assert messages == ["Choose a value between 0 and 40"] * 2
    assert move(target_mm=inward) == pytest.approx(inward)
    window.close()
