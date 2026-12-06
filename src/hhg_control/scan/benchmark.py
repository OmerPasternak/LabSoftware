"""Scan benchmark: overhead and achievable efficiency across scan settings.

Runs a short stop-and-go motor scan for every combination of trigger mode
(free-running / external trigger), exposure, frames per step and step size,
always from the same start position, and reports per combination:

* average FPS (all frames / wall time incl. moves, settling, arming, file turnover),
* recording FPS (frames / time between first and last frame of each step),
* efficiency = average / recording time share (the duty cycle),
* mean per-step overhead and its parts (move+confirm+settle, arm->first frame),
* stage drift during recording and serial re-asks.

Every step file is kept (raw-data policy): each run has its own subfolder in
the benchmark folder, next to ``benchmark_results.csv``/``.json``, which are
rewritten after every run so a stopped benchmark keeps its partial table.
Exposure and trigger mode are restored to their previous values afterwards.
Sequencer layer: no GUI imports.
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from hhg_control.camera.drivers.base_camera import TriggerMode

from .motor_scan import MotorScanError, MotorScanPlan, run_motor_camera_scan
from .scan_report import summarize_motor_scan

TRIGGER_LABELS = {TriggerMode.AUTO_SEQUENCE: "free", TriggerMode.EXTERNAL_EXPOSURE_START: "triggered"}
RESULT_COLUMNS = (
    "run", "trigger", "step_um", "exposure_ms", "frames_per_step", "steps", "status",
    "average_fps", "recording_fps", "efficiency_pct", "overhead_per_step_s",
    "move_confirm_settle_s", "arm_to_first_frame_s", "max_abs_drift_um", "steps_drift_flagged",
    "reply_recoveries", "wall_s",
)


@dataclass(frozen=True)
class BenchmarkConfig:
    """Benchmark matrix; positions in mm, exposures in s.

    Every run is ``steps_per_run`` setpoints from ``start_mm`` in steps of one
    of ``step_sizes_mm`` (0 = stationary: only overhead, no motion between steps).
    """

    start_mm: float
    step_sizes_mm: tuple[float, ...]
    exposures_s: tuple[float, ...]
    frames_per_step: tuple[int, ...]
    steps_per_run: int = 3
    trigger_modes: tuple[TriggerMode, ...] = (TriggerMode.AUTO_SEQUENCE, TriggerMode.EXTERNAL_EXPOSURE_START)
    approach_mm: float = 0.05
    drift_tolerance_mm: float = 0.002
    move_timeout_s: float = 30.0
    settle_s: Optional[float] = None  # None: the lab-wide MOTOR_SETTLE_S
    runs: list[dict[str, Any]] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not (self.step_sizes_mm and self.exposures_s and self.frames_per_step and self.trigger_modes):
            raise ValueError("Each benchmark list needs at least one value.")
        if self.steps_per_run < 2:
            raise ValueError("Steps per run must be at least 2.")
        if any(not math.isfinite(e) or e <= 0 for e in self.exposures_s):
            raise ValueError("Exposures must be positive.")
        if any(int(f) != f or f < 1 for f in self.frames_per_step):
            raise ValueError("Frames per step must be whole numbers >= 1.")
        if any(not math.isfinite(s) for s in self.step_sizes_mm):
            raise ValueError("Step sizes must be finite.")
        runs = []
        for mode in self.trigger_modes:
            for exposure in self.exposures_s:
                for frames in self.frames_per_step:
                    for step in self.step_sizes_mm:
                        label = TRIGGER_LABELS.get(mode, mode.value)
                        name = (f"run{len(runs) + 1:02d}_{label}_step{step * 1000:g}um_"
                                f"exp{exposure * 1000:g}ms_{int(frames)}f")
                        runs.append({"name": name, "trigger_mode": mode, "trigger": label, "step_mm": step,
                                     "exposure_s": exposure, "frames": int(frames)})
        object.__setattr__(self, "runs", runs)

    @property
    def total_steps(self) -> int:
        return len(self.runs) * self.steps_per_run

    @property
    def total_frames(self) -> int:
        return sum(run["frames"] for run in self.runs) * self.steps_per_run

    def plan(self, run: dict[str, Any]) -> MotorScanPlan:
        extra = {} if self.settle_s is None else {"settle_s": self.settle_s}
        return MotorScanPlan(start_mm=self.start_mm, step_mm=run["step_mm"], num_steps=self.steps_per_run,
                             frames_per_step=run["frames"], move_timeout_s=self.move_timeout_s,
                             drift_tolerance_mm=self.drift_tolerance_mm, approach_mm=self.approach_mm, **extra)

    def extent_mm(self) -> tuple[float, float]:
        """Lowest and highest position any run visits, including approach points."""
        points = []
        for run in self.runs:
            plan = self.plan(run)
            points += [plan.setpoint(0), plan.setpoint(plan.num_steps - 1)]
            approach = plan.approach_point(0)
            if approach is not None:
                points.append(approach)
        return min(points), max(points)


def _row(index: int, run: dict, exposure_s: float, steps: int, status: str, summary: dict) -> dict[str, Any]:
    def stat(key: str) -> float:
        value = summary.get(key, {})
        return value.get("mean", math.nan) if isinstance(value, dict) else math.nan

    duty = summary.get("duty_cycle", math.nan)
    drift = summary.get("max_abs_drift_mm", math.nan)
    return {
        "run": index + 1, "trigger": run["trigger"], "step_um": run["step_mm"] * 1000,
        "exposure_ms": exposure_s * 1000, "frames_per_step": run["frames"], "steps": steps,
        "status": status, "average_fps": summary.get("average_fps", math.nan),
        "recording_fps": summary.get("recording_fps", math.nan),
        "efficiency_pct": duty * 100 if isinstance(duty, float) and math.isfinite(duty) else math.nan,
        "overhead_per_step_s": stat("overhead_per_step_s"),
        "move_confirm_settle_s": stat("move_confirm_settle_s"),
        "arm_to_first_frame_s": stat("arm_to_first_frame_s"),
        "max_abs_drift_um": drift * 1000 if isinstance(drift, float) and math.isfinite(drift) else math.nan,
        "steps_drift_flagged": summary.get("steps_drift_flagged", 0),
        "reply_recoveries": summary.get("reply_recoveries_total", -1),
        "wall_s": summary.get("wall_s", math.nan),
    }


def _write_results(folder: Path, config: BenchmarkConfig, rows: list[dict], state: str) -> None:
    with (folder / "benchmark_results.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=RESULT_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    meta = {"state": state, "written": datetime.now().isoformat(timespec="seconds"),
            "start_mm": config.start_mm, "steps_per_run": config.steps_per_run,
            "settle_s": config.plan(config.runs[0]).settle_s, "approach_mm": config.approach_mm,
            "runs_planned": len(config.runs), "rows": rows}
    (folder / "benchmark_results.json").write_text(json.dumps(meta, indent=2, default=str), encoding="utf-8")


def run_benchmark(
    scan_manager,
    motor,
    config: BenchmarkConfig,
    folder: Path | str,
    *,
    abort_check: Optional[Callable[[], bool]] = None,
    on_step_start: Optional[Callable[[int, float], None]] = None,
    on_step_done: Optional[Callable[[int, float, Path, Any, dict], None]] = None,
    on_run_done: Optional[Callable[[int, dict], None]] = None,
    preview=None,
    motor_source: str = "unknown",
) -> dict[str, Any]:
    """Run every combination; return ``{"rows", "folder", "state"}``.

    ``on_step_start(global_step, setpoint_mm)`` and ``on_step_done(global_step,
    setpoint_mm, file, last_frame, motor_metadata)`` count steps across runs.
    A run that fails on the camera side (for example no trigger pulses in
    triggered mode) is recorded with its error and the next run starts; a
    motor fault, a camera in an unknown state, or STOP ends the benchmark.
    """
    abort = abort_check or (lambda: False)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    camera = scan_manager.camera
    original_dir = scan_manager.storage_dir
    original_exposure = camera.get_exposure_time()
    original_trigger = scan_manager.get_trigger_mode()
    rows: list[dict[str, Any]] = []
    state = "complete"
    try:
        for index, run in enumerate(config.runs):
            if abort():
                state = "stopped"
                break
            base_step = index * config.steps_per_run
            files: list[Path] = []
            status = "ok"
            exposure = run["exposure_s"]
            fatal: BaseException | None = None
            try:
                if scan_manager.get_trigger_mode() != run["trigger_mode"]:
                    scan_manager.set_trigger_mode(run["trigger_mode"])
                    if scan_manager.get_trigger_mode() != run["trigger_mode"]:
                        raise RuntimeError("Camera trigger mode readback differs from the request.")
                exposure = float(scan_manager.set_exposure_time(run["exposure_s"]))
                run_dir = folder / run["name"]
                run_dir.mkdir(exist_ok=True)
                scan_manager.set_storage_dir(run_dir)
                for step, value, path, frame, meta in run_motor_camera_scan(
                    scan_manager, motor, config.plan(run), experiment_name=run["name"],
                    run_id=run["name"], abort_check=abort, preview=preview, motor_source=motor_source,
                    on_step_start=(lambda s, v: on_step_start(base_step + s, v)) if on_step_start else None,
                ):
                    files.append(path)
                    if on_step_done is not None:
                        on_step_done(base_step + step, value, path, frame, meta)
                if abort():
                    status, state = "stopped", "stopped"
            except MotorScanError as exc:
                status, state, fatal = f"motor error: {exc}", "motor error", exc
            except Exception as exc:
                status = f"error: {type(exc).__name__}: {exc}"
                if not camera.is_connected or getattr(camera, "state_unknown", False):
                    state, fatal = "camera error", exc
            summary = summarize_motor_scan(files) if files else {}
            rows.append(_row(index, run, exposure, len(files), status, summary))
            _write_results(folder, config, rows, "running")
            if on_run_done is not None:
                on_run_done(index, rows[-1])
            if fatal is not None or state == "stopped":
                break
    finally:
        restore_errors = []
        try:
            if camera.is_connected and not getattr(camera, "state_unknown", False):
                scan_manager.set_exposure_time(original_exposure)
                if scan_manager.get_trigger_mode() != original_trigger:
                    scan_manager.set_trigger_mode(original_trigger)
        except Exception as exc:
            restore_errors.append(str(exc))
        scan_manager.set_storage_dir(original_dir)
        if rows:
            _write_results(folder, config, rows, state)
    result = {"rows": rows, "folder": str(folder), "state": state}
    if restore_errors:
        result["restore_error"] = restore_errors[0]
    return result


def best_row(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Highest-efficiency successful run (for the summary line), if any."""
    good = [r for r in rows if r["status"] == "ok" and math.isfinite(r["efficiency_pct"])]
    return max(good, key=lambda r: r["efficiency_pct"]) if good else None
