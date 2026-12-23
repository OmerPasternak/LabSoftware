"""Scan benchmark: overhead and achievable efficiency across scan settings.

Runs a short stop-and-go motor scan for every combination of trigger mode
(free-running / external trigger), exposure, frames per step and step size,
always from the same start position, and reports per combination:

* average (effective) FPS: all frames / wall time incl. moves, settling, arming, file turnover,
* recording FPS (frames / time between first and last frame of each step),
* efficiency = recording time share of the wall time (the duty cycle),
* per-step overhead and its parts (motor dispatch, travel, READY confirmation,
  settle, camera setup, ``record()``, first frame, stop, readback, file close),
  as mean / median / p95 / max per run, plus a per-step table,
* data rate, reader queue peak, HDF5 write rate, stage drift and serial re-asks.

The long-scan preset (``long_scan_config``) is one run of 40 steps x 5000
frames, free-running, at the current exposure and ROI.

Every step file is kept (raw-data policy): each run has its own subfolder in
the benchmark folder. The report is **one JSON file** next to them
(``benchmark_report.json``, or ``long_scan_report.json`` for the preset),
rewritten after every run so a stopped benchmark keeps its partial tables. It
holds ``settings``, ``runs`` (one row per combination), ``run_timing_stats``
and ``steps`` (one row per step). Non-finite numbers are written as ``null``.
MATLAB: ``r = jsondecode(fileread(f))`` gives struct arrays ``r.runs`` and
``r.steps``. Timing values are diagnostics only; nothing new is written to the
HDF5 step files.

Exposure and trigger mode are restored to their previous values afterwards.
Sequencer layer: no GUI imports.
"""

from __future__ import annotations

import json
import math
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np

from hhg_control.camera.drivers.base_camera import TriggerMode
from hhg_control.tc_motor.reporting import save_setup_report

from .motor_scan import MotorScanError, MotorScanPlan, run_motor_camera_scan, step_timing
from .scan_report import summarize_motor_scan

TRIGGER_LABELS = {TriggerMode.AUTO_SEQUENCE: "free", TriggerMode.EXTERNAL_EXPOSURE_START: "triggered"}
RESULT_COLUMNS = (
    "run", "trigger", "step_um", "exposure_ms", "frames_per_step", "steps", "status",
    "average_fps", "recording_fps", "efficiency_pct", "overhead_per_step_s",
    "move_confirm_settle_s", "arm_to_first_frame_s", "max_abs_drift_um", "steps_drift_flagged",
    "reply_recoveries", "reply_recovery_s", "wall_s", "roi", "frame_bytes", "data_rate_MBps",
    "total_GB", "reader_queue_peak_pct", "hdf5_write_MBps", "durable_fps",
)
# Per-step values summarised per run (mean, median, p95, max); s unless the name says otherwise.
STAT_KEYS = (
    "step_total_s", "overhead_s", "move_confirm_settle_s", "motor_dispatch_s", "motor_travel_s",
    "motor_confirm_s", "motor_settle_s", "motor_status_polls", "motor_reply_recovery_s",
    "camera_setup_s", "hdf5_open_and_setup_s", "writer_reader_start_s", "record_call_s",
    "record_arm_s", "record_old_recorder_s", "record_create_s", "record_init_s", "record_start_s",
    "record_other_sdk_s", "record_unlogged_s",
    "first_frame_wait_s", "ready_to_first_frame_s", "recording_s", "stop_recording_s", "post_readback_s",
    "close_and_handoff_s", "gap_to_next_step_s", "reader_queue_peak_pct", "hdf5_write_MBps", "sync_s",
)
READER_BATCH_FRAMES = 4  # BufferedCamera batch size used by CameraScanManager.execute_scan
LONG_SCAN_STEPS = 40
LONG_SCAN_FRAMES = 5000
LONG_SCAN_DISK_FACTOR = 1.2
# Mean per-step overhead of the 2026-12-08 benchmark; used only for the duration estimate.
ESTIMATE_OVERHEAD_PER_STEP_S = 1.2
_NAN = float("nan")


@dataclass(frozen=True)
class BenchmarkConfig:
    """Benchmark matrix; positions in mm, exposures in s.

    Every run is ``steps_per_run`` setpoints from ``start_mm`` in steps of one
    of ``step_sizes_mm`` (0 = stationary: only overhead, no motion between steps).
    ``preset`` names the report file (``<preset>_report.json``).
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
    preset: str = "benchmark"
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
        if self.preset not in ("benchmark", "long_scan"):
            raise ValueError("Unknown benchmark preset.")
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

    @property
    def report_name(self) -> str:
        return f"{self.preset}_report.json"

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


def long_scan_config(start_mm: float, step_mm: float, exposure_s: float, **kwargs) -> BenchmarkConfig:
    """The "Long scan" preset: 40 steps x 5000 frames, free-running, one step size and exposure.

    Positions in mm, exposure in s (normally the camera's current exposure).
    ``kwargs`` pass approach, drift tolerance, timeout and settle unchanged.
    The setpoints still go through the usual preflight and lab limits.
    """
    return BenchmarkConfig(start_mm=start_mm, step_sizes_mm=(step_mm,), exposures_s=(exposure_s,),
                           frames_per_step=(LONG_SCAN_FRAMES,), steps_per_run=LONG_SCAN_STEPS,
                           trigger_modes=(TriggerMode.AUTO_SEQUENCE,), preset="long_scan", **kwargs)


def estimate_benchmark(config: BenchmarkConfig, roi: tuple[int, int, int, int],
                       recording_fps: float | None = None,
                       overhead_per_step_s: float = ESTIMATE_OVERHEAD_PER_STEP_S) -> dict[str, Any]:
    """Frames, bytes and expected duration of a benchmark at ``roi`` (x0, y0, x1, y1).

    Without a measured ``recording_fps`` the frame time is taken as the
    exposure, so the duration is a lower bound (``duration_is_lower_bound``).
    """
    frame_bytes = (roi[2] - roi[0]) * (roi[3] - roi[1]) * 2
    total_bytes = frame_bytes * config.total_frames
    recording_s = 0.0
    for run in config.runs:
        fps = recording_fps if recording_fps and recording_fps > 0 else 1.0 / run["exposure_s"]
        recording_s += run["frames"] * config.steps_per_run / fps
    return {"total_frames": config.total_frames, "frame_bytes": frame_bytes, "total_bytes": total_bytes,
            "total_GB": total_bytes / 1e9, "steps": config.total_steps,
            "duration_s": recording_s + config.total_steps * overhead_per_step_s,
            "duration_is_lower_bound": not (recording_fps and recording_fps > 0)}


def free_space_check(folder: Path | str, need_bytes: int, factor: float = LONG_SCAN_DISK_FACTOR) -> tuple[bool, int]:
    """Return ``(ok, free_bytes)``: ok when free space >= ``factor`` x ``need_bytes``."""
    free = shutil.disk_usage(folder).free
    return free >= factor * need_bytes, free


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _stats(values: list[float]) -> dict[str, Any]:
    """Mean, median, 95th percentile and max of the finite values (None if none)."""
    finite = [float(v) for v in values if _finite(v)]
    if not finite:
        return {"n": 0, "mean": None, "median": None, "p95": None, "max": None}
    return {"n": len(finite), "mean": float(np.mean(finite)), "median": float(np.median(finite)),
            "p95": float(np.percentile(finite, 95)), "max": float(np.max(finite))}


def _json_ready(value: Any) -> Any:
    """Plain JSON for MATLAB jsondecode: NaN/inf -> null, numpy scalars -> numbers."""
    if isinstance(value, dict):
        return {str(k): _json_ready(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _sync_seconds(path: Path) -> float:
    """fsync time of a closed step file from its verification sidecar, NaN if unknown."""
    try:
        report = json.loads(path.with_suffix(".verification.json").read_text(encoding="utf-8"))
        return float(report.get("sync_s", _NAN))
    except (OSError, ValueError, TypeError):
        return _NAN


def _step_rows(index: int, run: dict, files: list[Path], summary: dict, timings: dict[int, dict],
               frame_bytes: int) -> list[dict[str, Any]]:
    """One row per recorded step: saved-file timing merged with the in-memory breakdown."""
    by_name = {path.name: path for path in files}
    rows = []
    for saved in summary.get("rows", []):
        step = saved["step_index"]
        # Same fields in every row (MATLAB struct array), NaN where not measured.
        timing = {**step_timing({}, {}, {}, {}), **timings.get(step, {})}
        recording = saved.get("recording_s", _NAN)
        write_s = timing.get("hdf5_batch_write_s", _NAN)
        frames = saved.get("frames", 0)
        capacity = timing.get("reader_capacity_bytes", -1)
        batch_bytes = min(run["frames"], READER_BATCH_FRAMES) * frame_bytes
        peak = timing.get("reader_peak_pending_batches", -1)
        rows.append({
            "run": index + 1, "step": step + 1, "setpoint_mm": saved.get("setpoint_mm", _NAN),
            "frames": frames, "complete": saved.get("complete", False),
            **{k: v for k, v in timing.items() if k not in ("move_started_ns", "handed_to_storage_ns")},
            "recording_s": recording,
            "stop_recording_s": timing.get("first_frame_to_stopped_s", _NAN) - recording,
            "overhead_s": timing.get("step_total_s", _NAN) - recording,
            "gap_to_next_step_s": _NAN,
            "reader_queue_peak_pct": (100.0 * peak * batch_bytes / capacity
                                      if peak >= 0 and capacity > 0 else _NAN),
            "hdf5_write_MBps": (frames * frame_bytes / 1e6 / write_s
                                if _finite(write_s) and write_s > 0 else _NAN),
            "sync_s": _sync_seconds(by_name[saved["file"]]) if saved["file"] in by_name else _NAN,
            "drift_um": saved.get("drift_mm", _NAN) * 1000,
            "drift_exceeded": saved.get("drift_exceeded", True),
            "_move_started_ns": timing.get("move_started_ns", -1),
            "_handed_ns": timing.get("handed_to_storage_ns", -1),
        })
    for row, following in zip(rows, rows[1:]):
        if row["_handed_ns"] > 0 and following["_move_started_ns"] > 0:
            row["gap_to_next_step_s"] = (following["_move_started_ns"] - row["_handed_ns"]) / 1e9
    for row in rows:
        row.pop("_move_started_ns")
        row.pop("_handed_ns")
    return rows


def _row(index: int, run: dict, exposure_s: float, steps: int, status: str, summary: dict,
         step_rows: list[dict], roi, frame_bytes: int, pipeline: dict) -> dict[str, Any]:
    def stat(key: str) -> float:
        value = summary.get(key, {})
        return value.get("mean", _NAN) if isinstance(value, dict) else _NAN

    def column(key: str) -> list[float]:
        return [row.get(key, _NAN) for row in step_rows]

    duty = summary.get("duty_cycle", _NAN)
    drift = summary.get("max_abs_drift_mm", _NAN)
    recording_fps = summary.get("recording_fps", _NAN)
    frames = summary.get("frames", 0)
    recovery_s = [v for v in column("motor_reply_recovery_s") if _finite(v)]
    peaks = [v for v in column("reader_queue_peak_pct") if _finite(v)]
    write_s = sum(v for v in column("hdf5_batch_write_s") if _finite(v))
    return {
        "run": index + 1, "trigger": run["trigger"], "step_um": run["step_mm"] * 1000,
        "exposure_ms": exposure_s * 1000, "frames_per_step": run["frames"], "steps": steps,
        "status": status, "average_fps": summary.get("average_fps", _NAN),
        "recording_fps": recording_fps,
        "efficiency_pct": duty * 100 if _finite(duty) else _NAN,
        "overhead_per_step_s": stat("overhead_per_step_s"),
        "move_confirm_settle_s": stat("move_confirm_settle_s"),
        "arm_to_first_frame_s": stat("arm_to_first_frame_s"),
        "max_abs_drift_um": drift * 1000 if _finite(drift) else _NAN,
        "steps_drift_flagged": summary.get("steps_drift_flagged", 0),
        "reply_recoveries": summary.get("reply_recoveries_total", -1),
        "reply_recovery_s": sum(recovery_s) if recovery_s else _NAN,
        "wall_s": summary.get("wall_s", _NAN),
        "roi": list(roi) if roi is not None else [],
        "frame_bytes": frame_bytes,
        "data_rate_MBps": recording_fps * frame_bytes / 1e6 if _finite(recording_fps) else _NAN,
        "total_GB": frames * frame_bytes / 1e9,
        "reader_queue_peak_pct": max(peaks) if peaks else _NAN,
        "hdf5_write_MBps": frames * frame_bytes / 1e6 / write_s if write_s > 0 else _NAN,
        "durable_fps": pipeline.get("durable_fps", _NAN),
    }


def _write_report(folder: Path, config: BenchmarkConfig, state: str, settings: dict, rows: list[dict],
                  stats: list[dict], steps: list[dict]) -> Path:
    report = {
        "state": state, "written": datetime.now().isoformat(timespec="seconds"), "preset": config.preset,
        "settings": settings, "runs": rows, "run_timing_stats": stats, "steps": steps,
        "definitions": {
            "average_fps": "effective fps: all frames / wall time from first move start to last recording stop",
            "efficiency_pct": "summed recording time / that wall time",
            "overhead_s": "step_total_s - recording_s (step_total: move start -> file handed to storage checks)",
            "motor_travel_s": "PA sent -> first not-moving status reading",
            "motor_confirm_s": "first not-moving reading -> two agreeing READY readings",
            "camera_setup_s": "motor settled -> record() called (hdf5_open_and_setup_s + writer_reader_start_s)",
            "record_arm_s": "inside record(): PCO arm_camera (camera checks and loads its settings)",
            "record_old_recorder_s": "inside record(): stop + delete of the previous step's recorder",
            "record_create_s": "inside record(): create this step's recorder",
            "record_init_s": "inside record(): allocate its FIFO buffers (record_fifo_bytes)",
            "record_start_s": "inside record(): start recording (frames can exist only after this)",
            "record_other_sdk_s": "inside record(): every other timed SDK call (see record_sdk_calls)",
            "record_unlogged_s": "record_call_s minus all timed SDK calls (Python inside pco)",
            "first_frame_wait_s": "record() returned -> first frame read by the host",
            "stop_recording_s": "last frame -> recording stopped (from the frames' host read times)",
            "reader_queue_peak_pct": "peak RAM reader queue fill, % of its byte budget",
            "hdf5_write_MBps": "image bytes / time spent in HDF5 batch writes (to the OS cache)",
            "sync_s": "fsync of the closed file by the storage worker",
            "units": "s, mm, um, ms, MB = 1e6 bytes, GB = 1e9 bytes; null = not measured",
        },
    }
    path = folder / config.report_name
    save_setup_report(_json_ready(report), path)
    return path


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
    on_motor_status: Optional[Callable[[Any], None]] = None,
) -> dict[str, Any]:
    """Run every combination; return ``{"rows", "steps", "folder", "report", "state"}``.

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
    settings = {
        "start_mm": config.start_mm, "steps_per_run": config.steps_per_run,
        "settle_s": config.plan(config.runs[0]).settle_s, "approach_mm": config.approach_mm,
        "drift_tolerance_mm": config.drift_tolerance_mm, "move_timeout_s": config.move_timeout_s,
        "motor_poll_interval_s": getattr(motor, "poll_interval_s", _NAN),
        "motor_source": motor_source, "runs_planned": len(config.runs),
        "total_frames_planned": config.total_frames,
        "started": datetime.now().isoformat(timespec="seconds"),
    }
    rows: list[dict[str, Any]] = []
    stats: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    report_path = folder / config.report_name
    state = "complete"
    try:
        for index, run in enumerate(config.runs):
            if abort():
                state = "stopped"
                break
            base_step = index * config.steps_per_run
            files: list[Path] = []
            timings: dict[int, dict] = {}
            status = "ok"
            exposure = run["exposure_s"]
            roi = None
            frame_bytes = 0
            fatal: BaseException | None = None
            try:
                if scan_manager.get_trigger_mode() != run["trigger_mode"]:
                    scan_manager.set_trigger_mode(run["trigger_mode"])
                    if scan_manager.get_trigger_mode() != run["trigger_mode"]:
                        raise RuntimeError("Camera trigger mode readback differs from the request.")
                exposure = float(scan_manager.set_exposure_time(run["exposure_s"]))
                roi = tuple(int(v) for v in scan_manager.get_roi())
                frame_bytes = (roi[2] - roi[0]) * (roi[3] - roi[1]) * 2
                run_dir = folder / run["name"]
                run_dir.mkdir(exist_ok=True)
                scan_manager.set_storage_dir(run_dir)
                for step, value, path, frame, meta in run_motor_camera_scan(
                    scan_manager, motor, config.plan(run), experiment_name=run["name"],
                    run_id=run["name"], abort_check=abort, preview=preview, motor_source=motor_source,
                    on_motor_status=on_motor_status,
                    on_step_start=(lambda s, v: on_step_start(base_step + s, v)) if on_step_start else None,
                ):
                    files.append(path)
                    timings[step] = dict(meta.get("step_timing", {}))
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
            run_steps = _step_rows(index, run, files, summary, timings, frame_bytes)
            pipeline = dict(getattr(scan_manager, "last_scan_pipeline", {}) or {})
            rows.append(_row(index, run, exposure, len(files), status, summary, run_steps, roi, frame_bytes,
                             pipeline))
            stats.append({"run": index + 1, **{key: _stats([r.get(key, _NAN) for r in run_steps])
                                               for key in STAT_KEYS}})
            steps.extend(run_steps)
            report_path = _write_report(folder, config, "running", settings, rows, stats, steps)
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
            report_path = _write_report(folder, config, state, settings, rows, stats, steps)
    result = {"rows": rows, "steps": steps, "stats": stats, "folder": str(folder), "report": str(report_path),
              "state": state, "preset": config.preset}
    if restore_errors:
        result["restore_error"] = restore_errors[0]
    return result


def best_row(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Highest-efficiency successful run (for the summary line), if any."""
    good = [r for r in rows if r["status"] == "ok" and _finite(r["efficiency_pct"])]
    return max(good, key=lambda r: r["efficiency_pct"]) if good else None


def format_long_scan(result: dict[str, Any]) -> str:
    """Short text for the dialog: effective fps, efficiency and the main overhead parts."""
    if not result.get("rows"):
        return f"Long scan {result.get('state')}: no steps recorded."
    row, stat = result["rows"][0], result["stats"][0]

    def num(value, fmt: str) -> str:
        return format(value, fmt) if _finite(value) else "n/a"

    def med(key: str) -> str:
        return num(stat[key]["median"], ".3f")

    return (f"Long scan {result.get('state')}: {row['steps']} steps, effective {num(row['average_fps'], '.1f')} fps, "
            f"recording {num(row['recording_fps'], '.1f')} fps, efficiency {num(row['efficiency_pct'], '.0f')}%, "
            f"{num(row['total_GB'], '.1f')} GB.\nMedian per step (s): overhead {med('overhead_s')}, "
            f"travel {med('motor_travel_s')}, confirm {med('motor_confirm_s')}, settle {med('motor_settle_s')}, "
            f"camera setup {med('camera_setup_s')}, record() {med('record_call_s')} "
            f"(arm {med('record_arm_s')}, old recorder {med('record_old_recorder_s')}, "
            f"FIFO alloc {med('record_init_s')}, start {med('record_start_s')}), "
            f"first frame {med('first_frame_wait_s')}, close {med('close_and_handoff_s')}. "
            f"Reply recoveries: {row['reply_recoveries']}.")
