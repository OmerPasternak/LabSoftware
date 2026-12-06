"""Read-only timing and stage-stability summary of saved motor-scan step files.

Reads only HDF5 root attributes and the first/last frame-metadata entries; the
image data are never opened. Works on files from any run that carries the
``motor_*`` step attributes written by ``hhg_control.scan.motor_scan``.

Definitions (all from the PC's ``perf_counter`` clock):

* ``move_confirm_settle_s``: move start -> arrival confirmed and settled.
* ``arm_to_first_frame_s``: settled -> first frame returned by the SDK
  (file setup, FIFO start and the wait for the first trigger).
* ``recording_s``: first -> last frame returned (host read times; frame
  timestamps when those are absent, as for the simulated camera).
* ``step_wall_s``: move start -> recording stopped and position read back.
* ``average_fps``: all frames / (first move start -> last recording stopped).
  File closing and integrity checks overlap the next move, so they only count
  where they delay it.
* ``duty_cycle``: summed recording time / that same wall time.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from hhg_control.safe_io import filesystem_path

_NAN = float("nan")


def _attr(attrs, key: str, default: Any = _NAN) -> Any:
    value = attrs.get(key, default)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, np.generic):
        return value.item()
    return value


def _frame_record(h5f, index: int) -> dict:
    try:
        dataset = h5f["frame_metadata/json"]
        if dataset.shape[0] == 0:
            return {}
        raw = dataset[index]
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        return json.loads(text)
    except (KeyError, ValueError, TypeError, IndexError):
        return {}


def _number(record: dict, key: str) -> float:
    try:
        value = record.get(key)
        return float(value) if value is not None else _NAN
    except (TypeError, ValueError):
        return _NAN


def _seconds(later: float, earlier: float) -> float:
    return (later - earlier) / 1e9 if math.isfinite(later) and math.isfinite(earlier) else _NAN


def read_step(path: Path | str) -> dict[str, Any]:
    """Return one step file's motor metadata and timing as plain Python values."""
    import h5py

    path = Path(path)
    with h5py.File(filesystem_path(path), "r") as h5f:
        a = h5f.attrs
        frames = int(_attr(a, "frames_written", 0))
        first = _frame_record(h5f, 0) if frames else {}
        last = _frame_record(h5f, frames - 1) if frames else {}
        first_ns = _number(first, "host_frame_read_monotonic_ns")
        last_ns = _number(last, "host_frame_read_monotonic_ns")
        recording_s = _seconds(last_ns, first_ns)
        if not math.isfinite(recording_s):
            # No host read times (e.g. the simulated camera): use the frames'
            # own timestamps in s. They are another clock, so arm time stays n/a.
            recording_s = _number(last, "camera_timestamp") - _number(first, "camera_timestamp")
        move_ns = float(_attr(a, "timing_motor_move_started_perf_ns"))
        ready_ns = float(_attr(a, "timing_motor_ready_perf_ns"))
        done_ns = float(_attr(a, "timing_acquisition_finished_perf_ns"))
        return {
            "file": path.name,
            "step_index": int(_attr(a, "scan_step_index", -1)),
            "complete": bool(_attr(a, "complete", False)),
            "frames": frames,
            "setpoint_mm": float(_attr(a, "motor_setpoint_mm")),
            "position_before_mm": float(_attr(a, "motor_position_before_acquisition_mm")),
            "position_after_mm": float(_attr(a, "motor_position_after_acquisition_mm")),
            "drift_mm": float(_attr(a, "motor_drift_during_acquisition_mm")),
            "drift_exceeded": bool(_attr(a, "motor_drift_exceeded", True)),
            "reply_recoveries": int(_attr(a, "motor_reply_recoveries_during_step", -1)),
            "post_check_error": str(_attr(a, "motor_post_check_error", "")),
            "move_confirm_settle_s": _seconds(ready_ns, move_ns),
            "arm_to_first_frame_s": _seconds(first_ns, ready_ns),
            "recording_s": recording_s,
            "acquisition_window_s": _seconds(done_ns, ready_ns),
            "step_wall_s": _seconds(done_ns, move_ns),
            "_move_ns": move_ns,
            "_done_ns": done_ns,
        }


def _stats(values: list[float]) -> dict[str, float]:
    finite = [v for v in values if math.isfinite(v)]
    if not finite:
        return {"mean": _NAN, "max": _NAN}
    return {"mean": float(np.mean(finite)), "max": float(np.max(finite))}


def summarize_motor_scan(paths: Iterable[Path | str]) -> dict[str, Any]:
    """Summarize step files (any order); see the module docstring for definitions."""
    rows = sorted((read_step(p) for p in paths), key=lambda row: row["step_index"])
    if not rows:
        return {"steps": 0, "rows": []}
    frames = sum(row["frames"] for row in rows)
    wall = _seconds(rows[-1]["_done_ns"], rows[0]["_move_ns"])
    recording = [row["recording_s"] for row in rows]
    recording_total = sum(v for v in recording if math.isfinite(v))
    overhead = [row["step_wall_s"] - row["recording_s"] for row in rows]
    drifts = [abs(row["drift_mm"]) for row in rows]
    recoveries = [row["reply_recoveries"] for row in rows if row["reply_recoveries"] >= 0]
    for row in rows:
        row.pop("_move_ns")
        row.pop("_done_ns")
    finite_drifts = [d for d in drifts if math.isfinite(d)]
    return {
        "steps": len(rows),
        "frames": frames,
        "all_complete": all(row["complete"] for row in rows),
        "wall_s": wall,
        "average_fps": frames / wall if math.isfinite(wall) and wall > 0 else _NAN,
        "recording_fps": (frames / recording_total) if recording_total > 0 else _NAN,
        "duty_cycle": (recording_total / wall) if math.isfinite(wall) and wall > 0 and recording_total else _NAN,
        "move_confirm_settle_s": _stats([row["move_confirm_settle_s"] for row in rows]),
        "arm_to_first_frame_s": _stats([row["arm_to_first_frame_s"] for row in rows]),
        "overhead_per_step_s": _stats(overhead),
        "max_abs_drift_mm": max(finite_drifts) if finite_drifts else _NAN,
        "steps_drift_flagged": sum(row["drift_exceeded"] for row in rows),
        "reply_recoveries_total": sum(recoveries) if recoveries else -1,
        "rows": rows,
    }


def format_summary(summary: dict[str, Any]) -> str:
    """Human-readable lines for the GUI log and the test dialog."""
    if not summary.get("steps"):
        return "No motor-scan step files to summarize."

    def num(value: float, fmt: str) -> str:
        return format(value, fmt) if isinstance(value, (int, float)) and math.isfinite(value) else "n/a"

    lines = [
        f"Steps: {summary['steps']} | frames: {summary['frames']} | all complete: {summary['all_complete']}",
        f"Average FPS: {num(summary['average_fps'], '.1f')} | recording FPS: {num(summary['recording_fps'], '.1f')}"
        f" | duty cycle: {num(summary['duty_cycle'] * 100 if math.isfinite(summary['duty_cycle']) else _NAN, '.0f')}%",
        f"Per step (mean / max): move+confirm+settle {num(summary['move_confirm_settle_s']['mean'], '.3f')} / "
        f"{num(summary['move_confirm_settle_s']['max'], '.3f')} s, arm->first frame "
        f"{num(summary['arm_to_first_frame_s']['mean'], '.3f')} / {num(summary['arm_to_first_frame_s']['max'], '.3f')} s, "
        f"total overhead {num(summary['overhead_per_step_s']['mean'], '.3f')} / "
        f"{num(summary['overhead_per_step_s']['max'], '.3f')} s",
        f"Max |drift| during recording: {num(summary['max_abs_drift_mm'] * 1000 if math.isfinite(summary['max_abs_drift_mm']) else _NAN, '.2f')} µm"
        f" | steps flagged: {summary['steps_drift_flagged']}"
        f" | serial re-asks: {summary['reply_recoveries_total'] if summary['reply_recoveries_total'] >= 0 else 'n/a'}",
    ]
    return "\n".join(lines)
