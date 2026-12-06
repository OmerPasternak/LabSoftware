"""Camera-frame settle check: do the first frames after a move look different? Read-only.

The motor's own settle test can only see the actuator encoder. This check
uses the measurement itself: in every saved motor-scan step it compares the
mean signal of the frames in the first ``early_s`` of the recording with the
frames in the following ``compare_s``. If the stage (or a mirror mount
beyond the encoder) were still moving when recording started, early frames
would differ systematically, and more so after real moves than after
stationary steps (step size 0, which serve as the control).

Per step: relative difference d = (early - later) / later of the per-frame
mean ADU, and its noise-based z. Per group (moved / stationary): the mean d
over steps and its t-value. "Settling visible" requires the moved group to
differ from zero by more than 3 standard errors AND from the stationary group.

Sensitivity: a delay error only changes the signal where the signal depends
on delay, so run this on scans whose positions sit where the signal changes
with delay. It also reports the time from confirmed arrival to the first frame
(the camera arms after arrival, so frames earlier than that do not exist).
Only the needed frames are read (``early_s + compare_s`` per step), at most
``max_files`` steps; nothing is modified.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Callable, Iterable, Optional

import numpy as np

from hhg_control.safe_io import filesystem_path


def _step_files(paths: Iterable[Path | str]) -> list[Path]:
    files: list[Path] = []
    for path in map(Path, paths):
        if path.is_dir():
            files += sorted(path.rglob("*.h5"))
        elif path.suffix.lower() == ".h5":
            files.append(path)
    return files


def _frame_times(h5f, frames: int) -> tuple[np.ndarray, bool]:
    """Per-frame times in s and whether they are host perf_counter times (same clock as the motor)."""
    records = h5f["frame_metadata/json"][:frames]
    host, camera = [], []
    for raw in records:
        item = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
        host.append(item.get("host_frame_read_monotonic_ns"))
        camera.append(item.get("camera_timestamp"))
    if all(v is not None for v in host):
        return np.asarray(host, dtype=np.float64) / 1e9, True
    try:
        return np.asarray(camera, dtype=np.float64), False
    except (TypeError, ValueError):
        return np.full(frames, np.nan), False


def analyze_step(path: Path, early_s: float, compare_s: float) -> dict | None:
    """Early-versus-later comparison for one step file, or None if it has no motor metadata."""
    import h5py

    with h5py.File(filesystem_path(path), "r") as h5f:
        attrs = h5f.attrs
        if "timing_motor_ready_perf_ns" not in attrs or "images" not in h5f:
            return None
        frames = int(attrs.get("frames_written", h5f["images"].shape[0]))
        if frames < 4:
            return None
        times, host_clock = _frame_times(h5f, frames)
        if not np.all(np.isfinite(times)):
            return None
        relative = times - times[0]
        early = np.nonzero(relative < early_s)[0]
        later = np.nonzero((relative >= early_s) & (relative < early_s + compare_s))[0]
        if len(early) < 2 or len(later) < 2:
            return None
        stop = int(later[-1]) + 1
        means = np.asarray(h5f["images"][:stop], dtype=np.float64).mean(axis=(1, 2))
        plan = json.loads(attrs["motor_scan_plan_json"]) if "motor_scan_plan_json" in attrs else {}
        step_index = int(attrs.get("scan_step_index", -1))
        step_mm = float(plan.get("step_mm", math.nan))
        moved = step_index == int(plan.get("start_step", 0)) or (math.isfinite(step_mm) and step_mm != 0)
        ready_s = float(attrs["timing_motor_ready_perf_ns"]) / 1e9
    e, l = means[early], means[later]
    reference = float(np.mean(l)) or 1.0
    difference = (float(np.mean(e)) - float(np.mean(l))) / reference
    error = math.sqrt(float(np.var(e, ddof=1)) / len(e) + float(np.var(l, ddof=1)) / len(l)) / abs(reference)
    return {
        "file": path.name, "step_index": step_index, "moved": bool(moved), "step_mm": step_mm,
        "early_frames": int(len(e)), "later_frames": int(len(l)),
        "relative_difference": difference, "z": difference / error if error > 0 else math.nan,
        "arrival_to_first_frame_s": float(times[0] - ready_s) if host_clock else math.nan,
    }


def _group(rows: list[dict]) -> dict:
    values = np.asarray([r["relative_difference"] for r in rows], dtype=np.float64)
    if len(values) == 0:
        return {"steps": 0, "mean_relative_difference": math.nan, "standard_error": math.nan, "t": math.nan}
    mean = float(values.mean())
    se = float(values.std(ddof=1) / math.sqrt(len(values))) if len(values) > 1 else math.nan
    return {"steps": int(len(values)), "mean_relative_difference": mean, "standard_error": se,
            "t": mean / se if se and math.isfinite(se) and se > 0 else math.nan}


def camera_settle_check(
    paths: Iterable[Path | str],
    *,
    early_s: float = 0.1,
    compare_s: float = 0.4,
    max_files: int = 60,
    progress: Optional[Callable[[str], None]] = None,
) -> dict:
    """Run the check over step files (folders are searched); see the module docstring."""
    files = _step_files(paths)
    rows, skipped = [], 0
    for path in files[:max_files]:
        try:
            row = analyze_step(path, early_s, compare_s)
        except (OSError, KeyError, ValueError):
            row = None
        if row is None:
            skipped += 1
            continue
        rows.append(row)
        if progress is not None:
            progress(f"Settle check: {len(rows)} steps read ({path.name})")
    moved = _group([r for r in rows if r["moved"]])
    still = _group([r for r in rows if not r["moved"]])
    arrival = [r["arrival_to_first_frame_s"] for r in rows if math.isfinite(r["arrival_to_first_frame_s"])]
    visible = (moved["steps"] >= 3 and math.isfinite(moved["t"]) and abs(moved["t"]) > 3
               and (still["steps"] < 3 or abs(moved["mean_relative_difference"] - still["mean_relative_difference"])
                    > 3 * math.hypot(moved["standard_error"] or 0, still["standard_error"] or 0)))
    return {
        "steps_analyzed": len(rows), "files_found": len(files), "files_skipped": skipped,
        "files_not_read_over_limit": max(0, len(files) - max_files),
        "early_s": early_s, "compare_s": compare_s,
        "moved": moved, "stationary": still,
        "median_arrival_to_first_frame_s": float(np.median(arrival)) if arrival else math.nan,
        "settling_visible": bool(visible), "rows": rows,
    }


def format_settle_check(result: dict) -> str:
    """Short verdict for the dialog and log."""
    if not result["steps_analyzed"]:
        return ("Settle check: no motor-scan steps with frame timing were found in that folder "
                f"({result['files_found']} files looked at).")
    m, s = result["moved"], result["stationary"]

    def pct(value):
        return f"{value * 100:+.2f}%" if math.isfinite(value) else "n/a"

    arrival = result["median_arrival_to_first_frame_s"]
    verdict = ("SETTLING VISIBLE: early frames differ after moves; consider a settle time"
               if result["settling_visible"] else
               "No settling effect visible: the first frames match the later ones")
    lines = [f"{verdict}.",
             f"  After moves ({m['steps']} steps): early vs later {pct(m['mean_relative_difference'])}"
             + (f" (t = {m['t']:.1f})" if math.isfinite(m["t"]) else ""),
             f"  Stationary control ({s['steps']} steps): {pct(s['mean_relative_difference'])}"
             + (f" (t = {s['t']:.1f})" if math.isfinite(s["t"]) else "")]
    if math.isfinite(arrival):
        lines.append(f"  First frame arrives {arrival:.3f} s after confirmed arrival (median).")
    return "\n".join(lines)
