"""Connect the camera window to the fakes, as GO connects it to the real instruments."""

from hhg_control.tc_motor.sequencer import MotorSequencer

from .motor import SIMULATED_SCAN_MOTOR_LIMITS, MockMotor


def fake_scan_motor() -> MotorSequencer:
    """Return a connected sequencer around the fake TC motor, at 5 mm.

    ``tests/conftest.py`` puts it in place of the window's ``create_scan_motor``,
    which would open COM21.
    """
    sequencer = MotorSequencer(MockMotor(SIMULATED_SCAN_MOTOR_LIMITS, initial_position_mm=5.0))
    sequencer.connect()
    return sequencer


def connect_window(qtbot, window, camera) -> None:
    """Hand a connected fake camera to the window and wait until the fake motor is connected too."""
    window._on_camera_connected(camera, 0.0)
    qtbot.waitUntil(lambda: window.motor is not None and window.active_motor_task is None, timeout=5000)
