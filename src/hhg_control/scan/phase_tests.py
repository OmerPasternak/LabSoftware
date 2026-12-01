"""TEMPORARY offline check for motor scans. Remove with the camera window's test dialog.

The offline check drives the real motor-scan sequencer with the simulated camera and the
simulated TC motor, injecting the faults the bench must survive. It writes
only small files inside the folder it is given and sends no hardware command.

Cases:
* normal: 3 steps; every file complete, verified, with per-step motor metadata.
* stop_and_resume: STOP during the second move, then Continue from that step;
  the latched motor STOP is acknowledged and the run completes in one run_id.
* lost_motor_reply: the motor stops answering during a move; the scan stops
  with a motor error, the earlier step file stays intact and nothing is
  recorded at the unconfirmed position.
* drift_flagged: the stage creeps during one recording; that step is flagged
  in its metadata, its frames are kept, and the scan continues.
* camera_fault: a recorder error mid-step; the scan stops, earlier files stay
  verified, the partial file is retained and the motor is left READY.

The bench test with the real instruments is the benchmark
(``hhg_control.scan.benchmark``), started from the same dialog.
"""

from __future__ import annotations

import json
import math
import traceback
from datetime import datetime
from pathlib import Path
from typing import Callable

from hhg_control.camera.drivers.mock_camera import MockPcoCamera
from hhg_control.camera.sequencer.scan_manager import CameraScanManager
from hhg_control.tc_motor.drivers.base import MotorError, MotorLimits
from hhg_control.tc_motor.drivers.mock import MockMotor
from hhg_control.tc_motor.sequencer import MotorSequencer

from .motor_scan import MotorScanError, MotorScanPlan, run_motor_camera_scan
from .scan_report import summarize_motor_scan

# Synthetic envelope mirroring the lab profile's numbers; never a physical profile.
SIMULATED_SCAN_MOTOR_LIMITS = MotorLimits(0.1, 40.0, 5.0, 20.0, 39.9)
PHASE1_CASES = ("normal", "stop_and_resume", "lost_motor_reply", "drift_flagged", "camera_fault")


class _PhaseCamera(MockPcoCamera):
    """Simulated camera with an optional recorder fault and an end-of-recording hook."""

    def __init__(self) -> None:
        super().__init__()
        self.recordings = 0
        self.fail_on_recording: int | None = None
        self.after_recording: Callable[[int], None] | None = None

    def iter_frames(self, num_frames, batch_size=4, stop_check=None):
        self.recordings += 1
        number = self.recordings
        for index, batch in enumerate(super().iter_frames(num_frames, batch_size, stop_check)):
            if self.fail_on_recording == number and index == 1:
                raise RuntimeError("Synthetic PCO FIFO overflow (Phase 1 fault injection).")
            yield batch
        if self.after_recording is not None:
            self.after_recording(number)


class _PhaseMotor(MockMotor):
    """Simulated motor that can stop answering during one chosen move."""

    def __init__(self) -> None:
        super().__init__(SIMULATED_SCAN_MOTOR_LIMITS, initial_position_mm=5.0)
        self.moves = 0
        self.lose_reply_on_move: int | None = None

    def move_to(self, target_mm: float) -> None:
        super().move_to(target_mm)
        self.moves += 1

    def get_status(self):
        status = super().get_status()
        if status.is_moving and self.lose_reply_on_move == self.moves:
            self.lose_reply_on_move = None
            raise MotorError("Synthetic lost reply during motion (Phase 1 fault injection).")
        return status

    def creep(self, distance_mm: float) -> None:
        """Shift the simulated readback, as a stage creeping while recording would."""
        with self._lock:
            self._position += distance_mm


def _setup(folder: Path):
    camera = _PhaseCamera()
    camera.connect()
    camera.set_exposure_time(0.001)
    camera.set_roi((1024, 1072, 1536, 1088))
    manager = CameraScanManager(camera, folder, writer_queue_byte_budget=64 * 2**20,
                                writer_memory_reserve_bytes=0)
    motor = _PhaseMotor()
    sequencer = MotorSequencer(motor, poll_interval_s=0.01)
    sequencer.connect()
    return camera, manager, motor, sequencer


def _run(manager, sequencer, plan, **kwargs):
    rows, error = [], None
    try:
        for row in run_motor_camera_scan(manager, sequencer, plan, experiment_name="Phase1",
                                         motor_source="simulated", **kwargs):
            rows.append(row)
    except BaseException as exc:  # Recorded as the case outcome.
        error = exc
    return rows, error


def _verified(manager) -> int:
    return int(manager.last_scan_pipeline.get("files_verified", 0))


def _case(name: str, folder: Path) -> str:
    camera, manager, motor, sequencer = _setup(folder)
    plan = MotorScanPlan(start_mm=5.0, step_mm=0.01, num_steps=3, frames_per_step=8,
                         settle_s=0.0, move_timeout_s=10.0, approach_mm=0.02)
    try:
        if name == "normal":
            rows, error = _run(manager, sequencer, plan)
            assert error is None, f"unexpected error: {error}"
            summary = summarize_motor_scan(row[2] for row in rows)
            assert summary["steps"] == 3 and summary["all_complete"], summary
            assert _verified(manager) == 3, manager.last_scan_pipeline
            for row in summary["rows"]:
                assert abs(row["position_before_mm"] - row["setpoint_mm"]) <= sequencer.position_tolerance_mm
                assert row["drift_mm"] == 0 and not row["drift_exceeded"], row
                assert math.isfinite(row["move_confirm_settle_s"]), row
            return f"3 files verified; {summary['frames']} frames; setpoints confirmed."
        if name == "stop_and_resume":
            stop = {"now": False}

            def stop_on_second(step, _value):
                if step == 1:
                    stop["now"] = True

            rows, error = _run(manager, sequencer, plan, run_id="phase1", abort_check=lambda: stop["now"],
                               on_step_start=stop_on_second)
            assert error is None and len(rows) == 1, (error, rows)
            assert sequencer.stop_requested, "STOP should stay latched after an aborted move"
            more, error = _run(manager, sequencer, plan, run_id="phase1", start_step=1)
            assert error is None and [row[0] for row in more] == [1, 2], (error, more)
            assert not sequencer.stop_requested
            summary = summarize_motor_scan(row[2] for row in rows + more)
            assert summary["steps"] == 3 and summary["all_complete"], summary
            return "Stopped in the second move, continued from step 2; 3 complete files in one run."
        if name == "lost_motor_reply":
            motor.lose_reply_on_move = 3  # approach, step 1, then the move to step 2
            rows, error = _run(manager, sequencer, plan)
            assert isinstance(error, MotorScanError), f"expected a motor error, got {error!r}"
            assert [row[0] for row in rows] == [0], rows
            assert _verified(manager) == 1, manager.last_scan_pipeline
            assert len(list(folder.glob("*.h5"))) == 1 and not list(folder.glob("*.partial"))
            return "Motor error stopped the scan; step 1 verified; nothing recorded at step 2."
        if name == "drift_flagged":
            camera.after_recording = lambda number: motor.creep(0.005) if number == 2 else None
            rows, error = _run(manager, sequencer, plan)
            assert error is None, f"unexpected error: {error}"
            flagged = [row[4]["motor_drift_exceeded"] for row in rows]
            assert flagged == [False, True, False], flagged
            summary = summarize_motor_scan(row[2] for row in rows)
            assert summary["all_complete"] and summary["steps_drift_flagged"] == 1, summary
            return "Drift during step 2 flagged (5 µm); its frames kept; scan completed."
        if name == "camera_fault":
            camera.fail_on_recording = 2
            rows, error = _run(manager, sequencer, plan)
            assert isinstance(error, RuntimeError) and "FIFO" in str(error), repr(error)
            assert [row[0] for row in rows] == [0], rows
            assert len(list(folder.glob("*.h5.partial"))) == 1, list(folder.iterdir())
            status = sequencer.snapshot()
            assert status.is_ready and not status.is_moving, status
            return "Recorder fault stopped the scan; partial file kept; motor READY."
        raise ValueError(f"Unknown Phase 1 case {name!r}.")
    finally:
        sequencer.disconnect()
        camera.close()


def run_phase1(base_dir: Path | str, cases=PHASE1_CASES,
               progress: Callable[[str], None] | None = None) -> dict:
    """Run the offline cases in a new folder under ``base_dir``; return and save a report."""
    folder = Path(base_dir) / f"scan_phase1_{datetime.now().strftime('%Y%m%dT%H%M%S')}"
    folder.mkdir(parents=True, exist_ok=False)
    results = []
    for name in cases:
        if progress is not None:
            progress(f"Phase 1: {name} ...")
        case_dir = folder / name
        case_dir.mkdir()
        try:
            detail = _case(name, case_dir)
            results.append({"case": name, "passed": True, "detail": detail})
        except BaseException as exc:
            results.append({"case": name, "passed": False, "detail": f"{type(exc).__name__}: {exc}",
                            "traceback": traceback.format_exc()})
        if progress is not None:
            progress(f"Phase 1: {name} -> {'PASS' if results[-1]['passed'] else 'FAIL'}")
    report = {"phase": 1, "mode": "MOCK_ONLY", "folder": str(folder),
              "passed": all(r["passed"] for r in results), "cases": results}
    (folder / "scan_phase1_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report
