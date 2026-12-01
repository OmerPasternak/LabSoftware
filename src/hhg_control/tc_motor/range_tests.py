"""Supervised TC motor tests: large steps, slow free run, fine-scan timing and an experiment-like run.

Requested ranges are clipped to the reviewed profile envelope (never widened).
Every target, including the approach from and return to the starting position,
is validated against the reviewed limits and per-move maximum before the first
move. Moves longer than ``max_move_mm`` are split into hops of at most that size.
"""

from contextlib import nullcontext
from math import ceil, floor
from statistics import median
import time

from .drivers.base import MotorSafetyError

LARGE_STEPS = "large_steps"
FREE_RUN = "free_run"
FINE_SCAN = "fine_scan_timing"
EXPERIMENT = "experiment_run"
RANGE_TESTS = frozenset({LARGE_STEPS, FREE_RUN, FINE_SCAN, EXPERIMENT})

LARGE_RANGE_MM = (15.0, 35.0)
LARGE_STEP_MM = 0.5
FREE_RANGE_MM = (10.0, 40.0)
# The free run temporarily lowers the controller's working velocity (VA) to
# this value and restores the original afterwards (SMC100Motor.temporary_velocity).
FREE_RUN_SPEED_MM_S = 5.0
FINE_RANGE_MM = (24.6, 25.2)
FINE_STEP_MM = 0.001
# About 30 min: 301 points x 4 sweeps x ~1.4 s per point (move, arrival check, 0.1 s dwell).
EXPERIMENT_DEFAULTS = {"start_mm": 24.6, "end_mm": 25.2, "step_mm": 0.002, "dwell_s": 0.1, "sweeps": 4}


def _hops(start: float, end: float, max_hop: float) -> list[float]:
    """Intermediate targets from start (excluded) to end, each hop <= max_hop."""
    distance = end - start
    if abs(distance) < 1e-12:
        return []
    count = max(1, ceil(abs(distance) / max_hop - 1e-9))
    return [round(start + distance * i / count, 9) for i in range(1, count + 1)]


def _grid(low: float, high: float, step: float) -> list[float]:
    """Points low, low+step, ... not beyond high (rounded to 1 nm)."""
    count = floor((high - low) / step + 1e-9)
    return [round(low + i * step, 9) for i in range(count + 1)]


def _clip(seq, requested: tuple[float, float], margin: float) -> tuple[float, float]:
    """Clip to the reviewed limits, kept inside them by the encoder rounding margin (to 1 µm)."""
    limits = seq.limits
    low = max(requested[0], ceil((limits.min_position_mm + margin) * 1000 - 1e-6) / 1000)
    high = min(requested[1], floor((limits.max_position_mm - margin) * 1000 + 1e-6) / 1000)
    return low, high


def experiment_options(options: dict | None) -> dict:
    """Validate experiment-like run options: start/end/step in mm, dwell in s, sweep count."""
    merged = {**EXPERIMENT_DEFAULTS, **(options or {})}
    start, end, step = (float(merged[key]) for key in ("start_mm", "end_mm", "step_mm"))
    dwell, sweeps = float(merged["dwell_s"]), merged["sweeps"]
    if not (start < end and 0 < step <= end - start):
        raise MotorSafetyError("Experiment run needs start < end and 0 < step <= range.")
    if not 0 <= dwell <= 60 or isinstance(sweeps, bool) or not isinstance(sweeps, int) or not 1 <= sweeps <= 100:
        raise MotorSafetyError("Experiment run needs a 0–60 s dwell and 1–100 sweeps.")
    if (end - start) / step > 5000:
        raise MotorSafetyError("Experiment run is limited to 5000 points per sweep.")
    return {"start_mm": start, "end_mm": end, "step_mm": step, "dwell_s": dwell, "sweeps": sweeps}


def _plan(seq, kind: str, anchor: float, cycles: int, margin: float,
          options: dict | None = None) -> tuple[list[dict], dict]:
    """Return the ordered phases and a description of what was requested and used."""
    limits = seq.limits
    max_hop = limits.max_move_mm - 2 * margin - 1e-9
    if max_hop <= 0:
        raise MotorSafetyError("The reviewed max_move_mm is too small for any move.")
    if kind == EXPERIMENT:
        opts = experiment_options(options)
        low, high, step = opts["start_mm"], opts["end_mm"], opts["step_mm"]
        if low - margin < limits.min_position_mm or high + margin > limits.max_position_mm:
            raise MotorSafetyError(f"The experiment range {low:g}–{high:g} mm is outside the reviewed limits.")
        tolerance = min(seq.position_tolerance_mm, step / 4)
        if margin >= tolerance:
            raise MotorSafetyError("The encoder increment is too large for this step size.")
        points = _grid(low, high, step)
        scan_phases = []
        for sweep in range(opts["sweeps"]):
            if sweep:
                scan_phases.append({"name": f"return to start {sweep}", "timed": False,
                                    "targets_mm": _hops(points[-1], points[0], max_hop)})
            scan_phases.append({"name": f"sweep {sweep + 1}", "targets_mm": points[1:], "timed": True,
                                "tolerance_mm": tolerance, "extra_settle_s": opts["dwell_s"]})
        start, finish = points[0], points[-1]
        described = {**opts, "points_per_sweep": len(points), "used_range_mm": [low, points[-1]]}
    elif kind == FINE_SCAN:
        low, high = FINE_RANGE_MM
        if low - margin < limits.min_position_mm or high + margin > limits.max_position_mm:
            raise MotorSafetyError(f"The fine scan range {low}–{high} mm is outside the reviewed limits.")
        points = _grid(low, high, FINE_STEP_MM)
        scan_phases = [{"name": "fine scan", "targets_mm": points[1:], "timed": True,
                        "tolerance_mm": min(seq.position_tolerance_mm, FINE_STEP_MM / 4)}]
        start, finish = points[0], points[-1]
        described = {"requested_range_mm": list(FINE_RANGE_MM), "used_range_mm": [low, high],
                     "step_mm": FINE_STEP_MM, "steps": len(points) - 1}
    else:
        requested = LARGE_RANGE_MM if kind == LARGE_STEPS else FREE_RANGE_MM
        low, high = _clip(seq, requested, margin)
        if high - low < LARGE_STEP_MM:
            raise MotorSafetyError(f"The reviewed limits leave less than one step inside "
                                   f"{requested[0]:g}–{requested[1]:g} mm.")
        described = {"requested_range_mm": list(requested), "used_range_mm": [low, high],
                     "clipped_to_reviewed_limits": [low, high] != list(requested)}
        if kind == LARGE_STEPS:
            if LARGE_STEP_MM > max_hop:
                raise MotorSafetyError(f"{LARGE_STEP_MM:g} mm steps need max_move_mm slightly above "
                                       f"{LARGE_STEP_MM:g} mm in the reviewed profile (encoder rounding).")
            points = _grid(low, high, LARGE_STEP_MM)
            scan_phases = [
                {"name": "steps up", "targets_mm": points[1:], "timed": True},
                {"name": "steps down", "targets_mm": points[-2::-1], "timed": True},
            ]
            start, finish = points[0], points[0]
            described.update(step_mm=LARGE_STEP_MM, steps=2 * (len(points) - 1))
        else:
            scan_phases = []
            position = low
            for cycle in range(cycles):
                for name, end in (("leg up", high), ("leg down", low)):
                    hops = _hops(position, end, max_hop)
                    distance = abs(end - position)
                    scan_phases.append({"name": f"{name} {cycle + 1}", "targets_mm": hops, "timed": True,
                                        "leg": True, "distance_mm": distance,
                                        "min_timeout_s": distance / len(hops) / FREE_RUN_SPEED_MM_S * 1.5 + 10})
                    position = end
            start, finish = low, low
            hop_count = len(scan_phases[0]["targets_mm"])
            described.update(round_trips=cycles, hops_per_leg=hop_count, speed_mm_s=FREE_RUN_SPEED_MM_S,
                             note=("Each leg is one continuous move." if hop_count == 1 else
                                   f"Each leg is split into {hop_count} hops because max_move_mm is "
                                   f"{limits.max_move_mm:g} mm; raise it in the profile for one continuous move."))
    phases = [{"name": "approach start", "targets_mm": _hops(anchor, start, max_hop), "timed": False},
              *scan_phases,
              {"name": "return to starting position", "targets_mm": _hops(finish, anchor, max_hop), "timed": False}]
    previous = anchor
    for phase in phases:
        for target in phase["targets_mm"]:
            for bound in (target - margin, target + margin):
                limits.validate_move(previous, bound)
            previous = target
    return [phase for phase in phases if phase["targets_mm"]], described


def _run_phases(seq, phases, timeout_s, settle_s, cancel, blocks, progress, on_position, checkpoint,
                check_cancel) -> None:
    """Run each phase through the sequencer, recording per-step timing and arrival error."""
    original_tolerance = seq.position_tolerance_mm
    try:
        for phase in phases:
            check_cancel(cancel)
            progress(f"Motor test: {phase['name']} ({len(phase['targets_mm'])} moves).")
            block = {"name": phase["name"], "targets_mm": phase["targets_mm"], "steps": []}
            blocks.append(block)
            seq.position_tolerance_mm = phase.get("tolerance_mm", original_tolerance)
            started = previous = time.monotonic()

            def record(status, block=block):
                nonlocal previous
                now = time.monotonic()
                block["steps"].append({"target_mm": block["targets_mm"][len(block["steps"])],
                                       "position_mm": status.position_mm,
                                       "seconds_since_previous_step": now - previous})
                previous = now
                on_position(status)

            seq.scan(phase["targets_mm"], record, timeout_s=max(timeout_s, phase.get("min_timeout_s", 0)),
                     settle_s=settle_s + phase.get("extra_settle_s", 0.0), cancel_event=cancel)
            block["duration_s"] = time.monotonic() - started
            if phase.get("leg"):
                block["distance_mm"] = phase["distance_mm"]
                block["average_speed_mm_s"] = (phase["distance_mm"] / block["duration_s"]
                                               if block["duration_s"] > 0 else None)
            if phase["timed"]:
                durations = [row["seconds_since_previous_step"] for row in block["steps"]]
                block["step_time_s"] = {"mean": sum(durations) / len(durations), "median": median(durations),
                                        "min": min(durations), "max": max(durations)}
                block["worst_arrival_error_mm"] = max(abs(row["position_mm"] - row["target_mm"])
                                                      for row in block["steps"])
            checkpoint()
    finally:
        seq.position_tolerance_mm = original_tolerance


def run_range_test(seq, kind, cycles, timeout_s, settle_s, cancel, report, progress, on_position, checkpoint,
                   check_cancel, options: dict | None = None) -> None:
    """Validate the whole plan, then run each phase with per-step timing in the report."""
    info = seq.driver.info
    if info is None or not info.units_verified or not seq.motion_enabled or seq.limits is None:
        raise MotorSafetyError("Connect with a reviewed motion profile before running a physical test.")
    check_cancel(cancel)
    initial = seq.snapshot()
    anchor = initial.position_mm
    if anchor is None or not initial.is_ready or initial.is_moving or initial.error_code:
        raise MotorSafetyError("The motor must be at a verified READY position before testing.")
    increment = seq.inspection_settings.get("SU", 0.0)
    if not info.simulation and increment <= 0:
        raise MotorSafetyError("A verified encoder increment is required for test motion.")
    phases, described = _plan(seq, kind, anchor, cycles, increment / 2, options)
    report["anchor_mm"] = anchor
    report["plan"] = described
    report["reviewed_limits"] = {"min_position_mm": seq.limits.min_position_mm,
                                 "max_position_mm": seq.limits.max_position_mm,
                                 "max_move_mm": seq.limits.max_move_mm}
    blocks = report["phases"] = []
    if described.get("clipped_to_reviewed_limits"):
        low, high = described["used_range_mm"]
        req_low, req_high = described["requested_range_mm"]
        progress(f"Motor test: requested {req_low:g}–{req_high:g} mm; using {low:.3f}–{high:.3f} mm "
                 "(reviewed profile limits).")
    if kind == FREE_RUN:
        slow = getattr(seq.driver, "temporary_velocity", None)
        if slow is None:
            raise MotorSafetyError("This driver cannot lower its velocity; the free run needs a slower speed.")
        speed = slow(FREE_RUN_SPEED_MM_S)
    else:
        speed = nullcontext()
    with speed as original_speed:
        if kind == FREE_RUN:
            report["velocity"] = {"free_run_mm_s": FREE_RUN_SPEED_MM_S, "controller_va_before_mm_s": original_speed}
            progress(f"Motor test: free-run velocity {FREE_RUN_SPEED_MM_S:g} mm/s "
                     f"(controller VA {original_speed:g} mm/s is restored afterwards).")
        _run_phases(seq, phases, timeout_s, settle_s, cancel, blocks, progress, on_position, checkpoint,
                    check_cancel)
    if kind == FREE_RUN:
        report["velocity"]["restored_mm_s"] = original_speed
        checkpoint()
    timed = [block for block in blocks if block.get("step_time_s")]
    summary = report["summary"] = {
        "timed_moves": sum(len(block["steps"]) for block in timed),
        "timed_duration_s": sum(block["duration_s"] for block in timed),
        "worst_arrival_error_mm": max(block["worst_arrival_error_mm"] for block in timed),
    }
    if kind == FINE_SCAN:
        block = timed[0]
        summary["fine_scan"] = {
            "range_mm": described["used_range_mm"], "step_mm": FINE_STEP_MM, "steps": len(block["steps"]),
            "total_duration_s": block["duration_s"], "total_duration_min": block["duration_s"] / 60,
            "step_time_s": block["step_time_s"],
        }
        progress(f"Fine scan timing: {len(block['steps'])} steps took {block['duration_s'] / 60:.1f} min "
                 f"(median {block['step_time_s']['median']:.2f} s per step).")
    elif kind == EXPERIMENT:
        per_point = [row["seconds_since_previous_step"] for block in timed for row in block["steps"]]
        summary["experiment"] = {
            "sweeps": len(timed), "points_per_sweep": described["points_per_sweep"],
            "sweep_duration_s": [block["duration_s"] for block in timed],
            "time_per_point_s": {"mean": sum(per_point) / len(per_point), "median": median(per_point),
                                 "max": max(per_point)},
            "dwell_s": described["dwell_s"],
        }
        progress(f"Experiment run: {len(timed)} sweeps of {described['points_per_sweep']} points, "
                 f"median {median(per_point):.2f} s per point (incl. {described['dwell_s']:g} s dwell); "
                 f"worst arrival error {summary['worst_arrival_error_mm'] * 1000:.2f} µm.")
    elif kind == FREE_RUN:
        progress("Free run: legs took " + ", ".join(f"{block['duration_s']:.1f} s" for block in timed)
                 + f" at {FREE_RUN_SPEED_MM_S:g} mm/s; velocity restored.")
    else:
        progress(f"Large steps: {summary['timed_moves']} moves in {summary['timed_duration_s'] / 60:.1f} min; "
                 f"worst arrival error {summary['worst_arrival_error_mm'] * 1000:.2f} µm.")
