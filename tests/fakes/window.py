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


def record_without_motor(window) -> None:
    """Make Take Measurement record with the camera alone; call it once the motor is connected.

    Connecting sets Start to the motor's position. At 0 the motor cannot go to Start, so
    the window asks, and ``tests/conftest.py`` answers "Record without moving".
    """
    window.spn_start_val.setValue(0.0)


def allow_motor_scan(monkeypatch, window, start_mm=5.0) -> list:
    """Give Take Measurement a Start inside the motor's range, so that it moves the motor.

    It must not ask then. Returns the list that collects any question (asked only
    when the motor cannot do the scan); each one is answered with Cancel.
    """
    questions = []

    def answer(_window, _title, message, *, can_stay=True):
        questions.append(message)
        return "cancel"

    monkeypatch.setattr(type(window), "_ask_motor_scan", answer)
    window.spn_start_val.setValue(start_mm)
    return questions
