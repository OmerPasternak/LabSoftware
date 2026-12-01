"""Find the ideal scan settle time: the shortest hold after arrival that, on
average, leaves no position error that matters for the measurement.

Sequencer layer (no GUI). For each step size the stage repeatedly moves away
from the start position and back (both directions). After every move the
sequencer's normal arrival confirmation runs (two agreeing READY readbacks),
exactly as in a scan; from that moment the position is read as fast as the
controller answers for ``window_s`` seconds.

For each move the rest position is the median of the last quarter of the
window, and the error at time t is the readback minus that rest position.
For a candidate settle time s the average error is the mean |error| over the
readings between s and the start of that last quarter (the rest-position
readings are excluded so they cannot bias it toward zero), averaged over all
moves. The recommendation is the smallest s, in 10 ms steps, whose average
error is within ``tolerance_mm``. The stricter per-move value (time after
which no single reading exceeds the tolerance) is reported alongside it.

Creep slower than the window looks like a constant offset here; it is
reported as "offset from target", and drift during real recordings is
recorded per step in every scan file (before/after readbacks).

Default tolerance 0.1 µm: the LTA-HS's minimum incremental motion; position
errors below it cannot be corrected by the stage anyway. Units: mm and s.
Settle time counts from confirmed arrival, as ``MOTOR_SETTLE_S`` does for every move.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from hhg_control.tc_motor.drivers.base import MotorSafetyError

GRID_S = 0.01


class _AbortFlag:
    def __init__(self, check: Callable[[], bool]) -> None:
        self._check = check

    def is_set(self) -> bool:
        return bool(self._check())


@dataclass(frozen=True)
class SettleTestConfig:
    """Moves of every size in ``step_sizes_mm`` from ``start_mm`` and back, ``repeats`` times."""

    start_mm: float
    step_sizes_mm: tuple[float, ...] = (0.001, 0.01, 0.1)
    repeats: int = 5
    window_s: float = 2.0
    tolerance_mm: float = 0.0001
    move_timeout_s: float = 30.0
    min_sample_interval_s: float = 0.0

    def __post_init__(self) -> None:
        if not self.step_sizes_mm or any(not math.isfinite(s) or s <= 0 for s in self.step_sizes_mm):
            raise ValueError("Step sizes must be positive.")
        if self.repeats < 1:
            raise ValueError("Repeats must be at least 1.")
        if not self.window_s > 0 or not self.tolerance_mm > 0:
            raise ValueError("Window and tolerance must be positive.")

    @property
    def moves(self) -> int:
        return 2 * self.repeats * len(self.step_sizes_mm)

    def extent_mm(self) -> tuple[float, float]:
        return self.start_mm, self.start_mm + max(self.step_sizes_mm)


def _analyze_move(times: np.ndarray, positions: np.ndarray, window_s: float, tolerance_mm: float) -> dict:
    tail_start = 0.75 * window_s
    tail = positions[times >= tail_start]
    rest = float(np.median(tail if tail.size else positions[-1:]))
    error = positions - rest
    beyond = np.nonzero(np.abs(error) > tolerance_mm)[0]
    if beyond.size == 0:
        strict = 0.0
    elif beyond[-1] + 1 < len(times):
        strict = float(times[beyond[-1] + 1])
    else:
        strict = math.inf  # still outside the tolerance at the end of the window
    return {"rest_mm": rest, "times_s": times, "abs_error_mm": np.abs(error), "strict_settle_s": strict,
            "max_abs_error_mm": float(np.max(np.abs(error))) if error.size else math.nan}


def _average_error_curve(moves: list[dict], window_s: float) -> tuple[np.ndarray, np.ndarray]:
    """Mean |error| over [s, tail start), averaged over moves, for s on a 10 ms grid."""
    grid = np.arange(0.0, 0.75 * window_s, GRID_S)
    curve = np.full(grid.shape, np.nan)
    for i, s in enumerate(grid):
        per_move = []
        for move in moves:
            mask = (move["times_s"] >= s) & (move["times_s"] < 0.75 * window_s)
            if mask.any():
                per_move.append(float(np.mean(move["abs_error_mm"][mask])))
        if per_move:
            curve[i] = float(np.mean(per_move))
    return grid, curve


def measure_settle_time(
    motor,
    config: SettleTestConfig,
    *,
    abort_check: Optional[Callable[[], bool]] = None,
    progress: Optional[Callable[[str], None]] = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Run the moves and return the recommendation and per-step-size statistics.

    ``motor`` is a connected, motion-enabled ``MotorSequencer``. The whole
    range (start to start + largest step) is validated before any motion.
    Raises ``MotionAborted``/``MotorError`` on STOP or a fault.
    """
    abort = abort_check or (lambda: False)
    if not motor.is_connected or not motor.motion_enabled or motor.limits is None:
        raise MotorSafetyError("Connect the TC motor with the lab profile first.")
    if motor.stop_requested:
        motor.acknowledge_stop()
    low, high = config.extent_mm()
    motor.driver.validate_position(low)
    motor.driver.validate_position(high)
    if max(config.step_sizes_mm) > motor.limits.max_move_mm:
        raise MotorSafetyError("A test step exceeds the per-move limit.")
    cancel = _AbortFlag(abort)
    # Start from the start position, approached like every later return move.
    motor.move_to(config.start_mm, timeout_s=config.move_timeout_s, settle_s=0.0, cancel_event=cancel)
    analyzed: list[dict] = []
    per_size: dict[float, list[dict]] = {}
    done = 0
    for step in config.step_sizes_mm:
        for _ in range(config.repeats):
            for target, direction in ((config.start_mm + step, "out"), (config.start_mm, "back")):
                target = round(target, 6)
                motor.move_to(target, timeout_s=config.move_timeout_s, settle_s=0.0, cancel_event=cancel)
                t0 = clock()
                times, positions = [], []
                while True:
                    if abort():
                        raise_aborted()  # the stage is standing still here; nothing to stop
                    now = clock() - t0
                    if now > config.window_s:
                        break
                    status = motor.snapshot()
                    if status.position_mm is None:
                        raise MotorSafetyError("Position readback unavailable.")
                    times.append(clock() - t0)
                    positions.append(float(status.position_mm))
                    if config.min_sample_interval_s:
                        time.sleep(config.min_sample_interval_s)
                move = _analyze_move(np.asarray(times), np.asarray(positions), config.window_s, config.tolerance_mm)
                move.update({"step_mm": step, "direction": direction, "target_mm": target,
                             "offset_from_target_mm": move["rest_mm"] - target, "samples": len(times)})
                analyzed.append(move)
                per_size.setdefault(step, []).append(move)
                done += 1
                if progress is not None:
                    progress(f"Settle test: move {done}/{config.moves} ({step * 1000:g} µm {direction}), "
                             f"settled after {move['strict_settle_s']:.3f} s")
    grid, curve = _average_error_curve(analyzed, config.window_s)
    within = np.nonzero(curve <= config.tolerance_mm)[0]
    recommended = float(round(grid[within[0]], 2)) if within.size else None

    def stats(moves: list[dict]) -> dict:
        strict = [m["strict_settle_s"] for m in moves]
        finite = [s for s in strict if math.isfinite(s)]
        sub_grid, sub_curve = _average_error_curve(moves, config.window_s)
        sub_within = np.nonzero(sub_curve <= config.tolerance_mm)[0]
        return {
            "moves": len(moves),
            "average_criterion_settle_s": float(round(sub_grid[sub_within[0]], 2)) if sub_within.size else None,
            "strict_settle_mean_s": float(np.mean(finite)) if finite else None,
            "strict_settle_p95_s": float(np.percentile(finite, 95)) if finite else None,
            "not_settled_in_window": len(strict) - len(finite),
            "max_abs_error_mm": float(max(m["max_abs_error_mm"] for m in moves)),
            "mean_abs_offset_from_target_mm": float(np.mean([abs(m["offset_from_target_mm"]) for m in moves])),
            "mean_samples_per_move": float(np.mean([m["samples"] for m in moves])),
        }

    return {
        "recommended_settle_s": recommended,
        "config": asdict(config),
        "per_step_size": {f"{step * 1000:g} um": stats(moves) for step, moves in per_size.items()},
        "average_error_curve": {"settle_s": grid.round(3).tolist(),
                                "mean_abs_error_mm": [None if math.isnan(v) else v for v in curve.tolist()]},
        "all_moves": stats(analyzed),
    }


def raise_aborted() -> None:
    from hhg_control.tc_motor.sequencer import MotionAborted

    raise MotionAborted("Settle test stopped.")


def save_settle_report(result: dict, folder: Path | str) -> Path:
    """Write the result as JSON in ``folder`` (created if needed) and return its path."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"settle_test_{datetime.now().strftime('%Y%m%dT%H%M%S')}.json"
    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return path


def format_settle_result(result: dict) -> str:
    """Short human-readable result for the dialog and log."""
    recommended = result.get("recommended_settle_s")
    tol_um = result["config"]["tolerance_mm"] * 1000
    head = (f"Recommended settle time: {recommended:.2f} s (average error within {tol_um:g} µm)"
            if recommended is not None else
            f"Not settled to {tol_um:g} µm within the window; use a longer window or a larger tolerance.")
    lines = [head]
    for label, row in result["per_step_size"].items():
        strict = row["strict_settle_mean_s"]
        p95 = row["strict_settle_p95_s"]
        avg = row["average_criterion_settle_s"]
        lines.append(
            f"  {label}: average-criterion {('%.2f s' % avg) if avg is not None else 'n/a'}, "
            f"strict mean {('%.3f s' % strict) if strict is not None else 'n/a'}, "
            f"p95 {('%.3f s' % p95) if p95 is not None else 'n/a'}, "
            f"max error {row['max_abs_error_mm'] * 1000:.2f} µm, "
            f"offset from target {row['mean_abs_offset_from_target_mm'] * 1000:.2f} µm"
        )
    lines.append("To use it everywhere, set MOTOR_SETTLE_S in hhg_control/tc_motor/lab_settings.py.")
    return "\n".join(lines)
