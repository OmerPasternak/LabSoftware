"""TC motor for the camera window: connected together with the camera.

The motor always uses the reviewed lab profile from
``hhg_control.tc_motor.lab_settings`` (no profile choice in this window). Motor
I/O runs in ``MotorCallTask`` threads, never on the Qt event thread. During a benchmark
or long scan (Tests window) its worker is the only motor user; Take Measurement never moves the motor.
"""

from __future__ import annotations

from typing import Any, Callable

from PyQt6.QtCore import QThread, pyqtSignal

from hhg_control.tc_motor.lab_settings import LAB_MOTOR_AXIS, LAB_MOTOR_PORT, load_lab_profile

# Fixed benchmark/long-scan safety and approach settings; recorded in every step file.
MOTOR_APPROACH_MM = 0.05
MOTOR_DRIFT_TOLERANCE_MM = 0.002
MOTOR_MOVE_TIMEOUT_S = 30.0


def create_scan_motor():
    """Build and connect the lab motor's sequencer.

    SMC100 on COM21 over VISA with the lab safety profile; connecting only
    queries the controller (no homing, zeroing or motion).
    """
    from hhg_control.tc_motor.drivers.smc100 import SMC100Motor
    from hhg_control.tc_motor.sequencer import MotorSequencer

    sequencer = MotorSequencer(SMC100Motor(LAB_MOTOR_PORT, axis=LAB_MOTOR_AXIS,
                                           profile=load_lab_profile(), transport="visa"))
    sequencer.connect()
    if not sequencer.motion_enabled:
        try:
            status = sequencer.snapshot()
            detail = f"controller state {status.state_code}: {status.state}"
        except Exception as exc:
            detail = f"state unreadable ({exc})"
        sequencer.disconnect()
        raise RuntimeError(
            f"TC motor connected but motion stays locked ({detail}). It must be READY; if it "
            "shows NOT REFERENCED after a power cycle, home it in the TC motor window first."
        )
    return sequencer


class MotorCallTask(QThread):
    """Run one motor call off the GUI thread and report its result or error.

    With ``with_progress=True`` the call receives one argument, a thread-safe
    callback that forwards intermediate results (for example each
    ``MotorStatus`` during a move) to the GUI through ``progress``.
    """

    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str)
    progress = pyqtSignal(object)

    def __init__(self, call: Callable[..., Any], label: str, *, with_progress: bool = False) -> None:
        super().__init__()
        self.call, self.label, self.with_progress = call, label, with_progress

    def run(self) -> None:
        try:
            result = self.call(self.progress.emit) if self.with_progress else self.call()
            self.succeeded.emit(result)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")
