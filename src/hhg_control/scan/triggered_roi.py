"""Triggered ROI saving test (plan B1 + B2): tallest ROI that saves every laser pulse.

For each ROI height, in ascending order, with the camera in
``TriggerMode.EXTERNAL_EXPOSURE_START`` and the motor unused:

1. Set a vertically centred ROI (current X range, as ``centred_roi``) and the
   trigger mode, and verify both by readback.
2. Probe the trigger with one live-view frame and a short timeout. The probe
   frame is a preview frame (like live view): it is not part of any recording
   and is not saved. No pulse -> stop with ``NO_TRIGGER_MESSAGE``.
3. Record ``repeats`` files of ``frames_per_height`` frames through the real
   scan save path (``CameraScanManager.execute_scan``: same writer, HDF5
   schema, source-pixel manifest, fsync and pixel verification as a scan).
   Every pixel is saved untouched; every file is kept.
4. Measure per file: captured fps and missed pulses from the in-image BCD
   timestamps (decoded from a copy read back from the saved file; missed =
   sum(round(dt * rate) - 1)), with a host-clock count fallback; FIFO
   overflow; writer queue peak (% of the byte budget); write MB/s; fsync time;
   pixel-verification result.

Pass rules (every repeat of a height): 0 missed pulses (or, in "every 2nd
pulse" mode, every interval exactly 2 pulse periods) counted from the camera's
own timestamps (a host-clock estimate is reported but never passes), no FIFO overflow, pixel
verification passed, queue peak <= 50 % of the byte budget, and the latest
disk-test sustained speed >= 1.5 x the height's data rate. The sweep stops at
the first failing height. The tallest passing height then gets a soak: one
continuous recording writing at least 2 x installed RAM (split into files).

The ROI, trigger mode and storage folder are restored on every exit (success,
STOP, error, no trigger). A latched camera fault (``state_unknown``) ends the
test; the camera is not reconnected automatically. One JSON report
(``triggered_roi_report.json``) is written in the dated test folder next to
the HDF5 files. Sequencer layer: no GUI imports. Units: Hz, s, rows, pixels,
bytes; MB = 10^6 bytes.
"""

from __future__ import annotations

import json
import math
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np

from hhg_control.camera.drivers.base_camera import TriggerMode
from hhg_control.camera.drivers.pco_timestamp import TIMESTAMP_PIXELS, decode_bcd_timestamp
from hhg_control.camera.sequencer.scan_manager import new_measurement_folder
from hhg_control.safe_io import filesystem_path

from .disk_speed import REQUIRED_MARGIN, installed_physical_memory_bytes
from .report_json import write_report
from .roi_speed import DATASHEET_ROWS_PER_S, TRIGGER_MARGIN, centred_roi

TRIGGER = TriggerMode.EXTERNAL_EXPOSURE_START
PROBE_TIMEOUT_S = 1.0
QUEUE_PEAK_LIMIT_PCT = 50.0
FREE_SPACE_RESERVE_BYTES = 2 * 2**30
FILE_OVERHEAD_S = 3.0  # estimate per file: arming, closing, file turnover
HEIGHT_OVERHEAD_S = 5.0  # estimate per height: probe, storage-worker start-up
BATCH_FRAMES = 4  # execute_scan's batch size
REPORT_NAME = "triggered_roi_report.json"
MB = 1e6
NO_TRIGGER_MESSAGE = "No trigger detected: is the laser trigger on?"
LOCKOUT_ADVICE = ("The camera latched an unknown state (lockout). The test stopped and did not reconnect. "
                  "Press STOP, then GO to reconnect the camera; if that fails, power-cycle the camera and "
                  "press GO again. Check the report and the .partial files before testing again.")


class TriggeredRoiRefused(ValueError):
    """The test cannot start; no camera setting was changed and nothing was written."""


def predicted_rows(rate_hz: float, divider: int = 1, margin: float = TRIGGER_MARGIN) -> int:
    """Tallest ROI the datasheet row rate predicts for one frame per ``divider`` pulses."""
    return int(DATASHEET_ROWS_PER_S * divider / (rate_hz * (1 + margin)))


def default_heights(rate_hz: float) -> list[int]:
    """Heights bracketing the prediction: about 56 rows at 1 kHz, 112 at 500 Hz."""
    centre = predicted_rows(rate_hz)
    centre -= centre % 4
    scale = max(1, round(1000.0 / rate_hz))
    return sorted({centre + offset * scale for offset in (-16, -8, -4, 0, 4, 8) if centre + offset * scale >= 16})


@dataclass(frozen=True)
class TriggeredRoiConfig:
    """Test settings. Heights in rows (run ascending), rate in Hz, ``x_range`` (x0, x1) in pixels.

    ``soak_target_bytes`` None means 2 x installed RAM.
    """

    heights: tuple[int, ...]
    x_range: tuple[int, int]
    pulse_rate_hz: float = 1000.0
    frames_per_height: int = 5000
    repeats: int = 2
    every_second_pulse: bool = False
    include_soak: bool = True
    soak_target_bytes: Optional[int] = None
    probe_timeout_s: float = PROBE_TIMEOUT_S

    def __post_init__(self) -> None:
        if not self.heights or any(int(h) != h or h < 1 for h in self.heights):
            raise ValueError("Enter at least one ROI height, in whole rows >= 1.")
        if not (math.isfinite(self.pulse_rate_hz) and 0 < self.pulse_rate_hz <= 1000):
            raise ValueError("The pulse rate must be between 0 and 1000 Hz.")
        if self.frames_per_height < 10 or self.repeats < 1:
            raise ValueError("Use at least 10 frames per height and 1 repeat.")
        if len(self.x_range) != 2 or self.x_range[1] - self.x_range[0] < TIMESTAMP_PIXELS:
            raise ValueError("The X range must be at least 14 pixels wide (timestamp pixels).")
        if self.soak_target_bytes is not None and self.soak_target_bytes < 1:
            raise ValueError("The soak size must be positive.")
        if self.probe_timeout_s <= 0:
            raise ValueError("The trigger probe timeout must be positive.")
        object.__setattr__(self, "heights", tuple(sorted({int(h) for h in self.heights})))

    @property
    def divider(self) -> int:
        """Pulses per expected frame: 1, or 2 in 'every 2nd pulse' mode."""
        return 2 if self.every_second_pulse else 1

    @property
    def expected_fps(self) -> float:
        return self.pulse_rate_hz / self.divider


# ---- timestamps and pulse counting -------------------------------------------------
def count_missed_pulses(times_us, rate_hz: float, divider: int = 1) -> dict:
    """Count pulses between consecutive frames from camera times in microseconds.

    Each interval spans k = round(dt * rate) pulse periods; missed pulses =
    sum(k - 1). ``irregular_intervals`` counts intervals other than ``divider``
    periods (the pass rule); ``nonpositive_intervals`` counts k < 1 (clock or
    order problems).
    """
    times = np.asarray(times_us, dtype=np.int64)
    if times.size < 2:
        return {"intervals": 0, "missed_pulses": 0, "irregular_intervals": 0,
                "nonpositive_intervals": 0, "max_interval_periods": 0}
    periods = np.rint(np.diff(times) * 1e-6 * rate_hz).astype(np.int64)
    positive = periods[periods >= 1]
    return {"intervals": int(periods.size), "missed_pulses": int(np.sum(positive - 1)),
            "irregular_intervals": int(np.sum(periods != divider)),
            "nonpositive_intervals": int(np.sum(periods < 1)),
            "max_interval_periods": int(periods.max())}


def _host_times_s(h5, frames: int) -> np.ndarray | None:
    """Host receipt times (s) from the per-frame JSON, or None if missing."""
    records = h5["frame_metadata/json"]
    times = []
    for start in range(0, frames, 4096):
        for record in records[start:min(frames, start + 4096)]:
            item = json.loads(record)
            if item.get("host_frame_read_monotonic_ns") is not None:
                times.append(float(item["host_frame_read_monotonic_ns"]) * 1e-9)
            elif isinstance(item.get("timestamp"), (int, float)):
                times.append(float(item["timestamp"]))
            else:
                return None
    return np.asarray(times)


def analyze_file(path: Path | str, rate_hz: float, divider: int = 1, *, previous_us: int | None = None) -> dict:
    """Frame timing of one saved file: fps and missed pulses; reads a copy, changes nothing.

    Reads row 0, pixels 0-13 of every frame from the saved HDF5 file in blocks
    and decodes the BCD timestamps. They are used only if every frame decodes,
    counters are consecutive and times increase; otherwise the host receipt
    clock gives a count-based estimate (``timestamp_method``
    "host_clock_count": missed = round(duration * rate) - (frames - 1)).
    ``previous_us``: last camera time of the preceding file of the same
    continuous recording, so the boundary interval is counted too.
    """
    import h5py

    with h5py.File(filesystem_path(Path(path)), "r") as h5:
        images = h5["images"]
        frames = min(int(images.shape[0]), int(h5.attrs.get("frames_written", images.shape[0])))
        result: dict[str, Any] = {"frames": frames, "timestamp_method": "none", "duration_s": float("nan"),
                                  "captured_fps": float("nan"), "missed_pulses": None, "irregular_intervals": None,
                                  "nonpositive_intervals": None, "max_interval_periods": None,
                                  "counter_gaps": None, "first_time_us": None, "last_time_us": None}
        if frames < 2:
            return result
        decoded: list[tuple[int, int]] | None = []
        if images.shape[2] >= TIMESTAMP_PIXELS:
            for start in range(0, frames, 1024):
                block = np.array(images[start:min(frames, start + 1024), 0, :TIMESTAMP_PIXELS])
                for row in block:
                    value = decode_bcd_timestamp(row)
                    if value is None:
                        decoded = None
                        break
                    decoded.append(value)
                if decoded is None:
                    break
        else:
            decoded = None
        if decoded:
            counters = np.array([c for c, _ in decoded], dtype=np.int64)
            times = np.array([t for _, t in decoded], dtype=np.int64)
            counter_steps = np.diff(counters) % 10**8
            if np.all(np.diff(times) > 0) and np.mean(counter_steps == 1) >= 0.99:
                if previous_us is not None:
                    times = np.concatenate(([previous_us], times))
                counted = count_missed_pulses(times, rate_hz, divider)
                duration = (times[-1] - times[0]) * 1e-6
                result.update(counted, timestamp_method="camera_bcd", duration_s=duration,
                              captured_fps=(len(times) - 1) / duration if duration > 0 else float("nan"),
                              counter_gaps=int(np.sum(counter_steps != 1)),
                              first_time_us=int(times[0] if previous_us is None else times[1]),
                              last_time_us=int(times[-1]))
                return result
        host = _host_times_s(h5, frames)
    if host is None or host.size < 2:
        return result
    duration = float(host[-1] - host[0])
    periods = round(duration * rate_hz)
    result.update(timestamp_method="host_clock_count", duration_s=duration,
                  captured_fps=(frames - 1) / duration if duration > 0 else float("nan"),
                  missed_pulses=max(0, periods - (frames - 1)),
                  irregular_intervals=abs(periods - (frames - 1) * divider), nonpositive_intervals=0,
                  max_interval_periods=None, counter_gaps=None)
    return result


# ---- planning -------------------------------------------------------------------
def preflight(scan_manager, config: TriggeredRoiConfig, root: Path | str) -> dict:
    """Check the run can start and estimate it; raise TriggeredRoiRefused otherwise.

    Reads camera settings only (no command). Refuses an exposure that does not
    fit the pulse period with the 3 % margin, a camera in an unknown state, or
    too little free disk space for every planned file (sweep plus soak) with
    10 % and 2 GiB to spare. Returns the planned ROIs, bytes and duration.
    """
    camera = scan_manager.camera
    if not camera.is_connected:
        raise TriggeredRoiRefused("The camera is not connected. Press GO first.")
    if getattr(camera, "state_unknown", False):
        raise TriggeredRoiRefused("The camera is in an unknown state. Reconnect it (STOP, then GO) first.")
    exposure = float(camera.get_exposure_time())
    period = config.divider / config.pulse_rate_hz
    if exposure * (1 + TRIGGER_MARGIN) > period:
        raise TriggeredRoiRefused(
            f"Exposure {exposure * 1e3:.3f} ms does not fit the {period * 1e3:.3f} ms pulse period with the "
            f"{TRIGGER_MARGIN:.0%} margin (at most {period / (1 + TRIGGER_MARGIN) * 1e3:.3f} ms). "
            "Shorten the exposure in the main window first.")
    sensor_height = int(camera.get_sensor_info().get("height", 2160))
    base = (int(config.x_range[0]), 0, int(config.x_range[1]), sensor_height)
    rois = []
    for rows in config.heights:
        roi = centred_roi(camera, base, rows)
        if roi not in rois:
            rois.append(roi)
    rois.sort(key=lambda r: r[3] - r[1])
    width = base[2] - base[0]
    sweep_bytes = sum((r[3] - r[1]) * width * 2 for r in rois) * config.frames_per_height * config.repeats
    sweep_s = (len(rois) * (HEIGHT_OVERHEAD_S + config.repeats * FILE_OVERHEAD_S)
               + len(rois) * config.repeats * config.frames_per_height / config.expected_fps)
    soak_target = soak_bytes = 0
    soak_s = 0.0
    if config.include_soak:
        soak_target = int(config.soak_target_bytes or 2 * installed_physical_memory_bytes())
        likely = [r for r in rois if r[3] - r[1] <= predicted_rows(config.pulse_rate_hz, config.divider)]
        reference = (likely or rois[:1])[-1]
        plan = soak_plan(soak_target, reference[3] - reference[1], width, config.frames_per_height)
        soak_bytes = plan["bytes"]
        soak_s = HEIGHT_OVERHEAD_S + plan["frames"] / config.expected_fps + plan["files"] * 0.5
    total = sweep_bytes + soak_bytes
    folder = Path(root)
    probe = folder if filesystem_path(folder).exists() else next(
        (p for p in folder.parents if filesystem_path(p).exists()), folder)
    free = shutil.disk_usage(filesystem_path(probe)).free
    needed = int(total * 1.1) + FREE_SPACE_RESERVE_BYTES
    if needed > free:
        raise TriggeredRoiRefused(
            f"The run needs about {needed / 2**30:.1f} GiB (sweep {sweep_bytes / 2**30:.1f} GiB"
            + (f" + soak {soak_bytes / 2**30:.1f} GiB" if soak_bytes else "")
            + f", 10 % and 2 GiB spare); only {free / 2**30:.1f} GiB is free. "
            "Free space, use fewer frames or repeats, or untick the soak.")
    return {"rois": rois, "width": width, "exposure_s": exposure, "sweep_bytes": sweep_bytes,
            "soak_target_bytes": soak_target, "soak_bytes_estimate": soak_bytes, "total_bytes": total,
            "needed_bytes": needed, "free_bytes": free, "sweep_s": sweep_s, "soak_s": soak_s,
            "total_s": sweep_s + soak_s}


def soak_plan(target_bytes: int, rows: int, width: int, frames_per_file: int) -> dict:
    """Whole files of ``frames_per_file`` frames writing at least ``target_bytes`` at this ROI."""
    frame_bytes = rows * width * 2
    frames = math.ceil(target_bytes / frame_bytes)
    files = max(1, math.ceil(frames / frames_per_file))
    return {"files": files, "frames_per_file": frames_per_file, "frames": files * frames_per_file,
            "bytes": files * frames_per_file * frame_bytes}


# ---- running --------------------------------------------------------------------
def _probe_trigger(scan_manager, timeout_s: float) -> bool:
    """One live-view frame within ``timeout_s``; True if a trigger pulse produced it. Not saved."""
    scan_manager.start_live(buffer_size=4)
    try:
        scan_manager.acquire_live_frame(timeout_s=timeout_s)
        return True
    except Exception as exc:
        # TimeoutError as in live view; also an SDK exception class named for a timeout.
        if isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower():
            return False
        raise
    finally:
        scan_manager.stop_live()


def _set_and_verify(scan_manager, roi) -> None:
    if scan_manager.get_trigger_mode() != TRIGGER:
        scan_manager.set_trigger_mode(TRIGGER)
    if scan_manager.get_trigger_mode() != TRIGGER:
        raise RuntimeError("Camera trigger-mode readback differs from external exposure start.")
    scan_manager.set_roi(roi)
    if tuple(scan_manager.get_roi()) != tuple(roi):
        raise RuntimeError(f"Camera ROI readback {scan_manager.get_roi()} differs from the test ROI {roi}.")


def _record(scan_manager, name: str, rows: int, frames: int, files: int, run_id: str, abort, *,
            continuous: bool, step_attrs=None) -> tuple[list[Path], list[dict], BaseException | None]:
    """Record through ``execute_scan``; return saved files, per-file timing and the error, if any."""
    saved: list[Path] = []
    timings: list[dict] = []
    error = None
    before = scan_manager.last_step_timing if hasattr(scan_manager, "last_step_timing") else None
    try:
        for _step, _value, path, _frame in scan_manager.execute_scan(
                experiment_name=name, param_name="ROI rows", start_value=float(rows), step_size=0.0,
                num_steps=files, num_frames=frames, abort_check=abort, run_id=run_id,
                continuous=continuous, step_attrs=step_attrs):
            saved.append(Path(path))
            before = scan_manager.last_step_timing
            timings.append(dict(before))
    except Exception as exc:
        error = exc
        after = getattr(scan_manager, "last_step_timing", None)
        if after is not None and after is not before:
            timings.append(dict(after))  # the failed file's timing
    return saved, timings, error


def _verification(path: Path) -> dict:
    sidecar = path.with_suffix(".verification.json")
    try:
        return json.loads(filesystem_path(sidecar).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "MISSING"}


def _fail_reasons(row: dict, config: TriggeredRoiConfig, disk_mb_s: float | None) -> list[str]:
    reasons = []
    if row["error"]:
        reasons.append(row["error"])
    if row["frames_saved"] != row["frames_requested"]:
        reasons.append(f"{row['frames_saved']} of {row['frames_requested']} frames saved")
    if row["fifo_overflow"]:
        reasons.append("FIFO overflow")
    if row["integrity"] != "VERIFIED":
        reasons.append(f"pixel verification {row['integrity']}")
    if row["missed_pulses"] is None:
        reasons.append("no frame timing")
    elif row["timestamp_method"] != "camera_bcd":
        # A host-clock duration estimate cannot see single missed pulses: never a pass.
        reasons.append(f"camera timestamps missing; host-clock estimate only ({row['missed_pulses']} missed)")
    elif config.divider == 1 and row["missed_pulses"] > 0:
        reasons.append(f"{row['missed_pulses']} missed pulses")
    elif config.divider == 2 and row["irregular_intervals"]:
        reasons.append(f"{row['irregular_intervals']} intervals not exactly 2 pulse periods")
    if row["nonpositive_intervals"]:
        reasons.append(f"{row['nonpositive_intervals']} intervals shorter than half a pulse period")
    if row["counter_gaps"]:
        reasons.append(f"{row['counter_gaps']} gaps in the camera's image counter")
    if row["queue_peak_pct"] is None or row["queue_peak_pct"] > QUEUE_PEAK_LIMIT_PCT:
        reasons.append(f"writer queue peak {row['queue_peak_pct']} % > {QUEUE_PEAK_LIMIT_PCT:g} %")
    if disk_mb_s is None:
        reasons.append("no disk speed test result")
    elif not (row["data_rate_mb_s"] == row["data_rate_mb_s"]) or disk_mb_s < REQUIRED_MARGIN * row["data_rate_mb_s"]:
        reasons.append(f"disk {disk_mb_s:.0f} MB/s < {REQUIRED_MARGIN:g} x data rate {row['data_rate_mb_s']:.0f} MB/s")
    return reasons


def _file_row(kind: str, rows: int, roi, repeat: int, path: Path | None, timing: dict | None, frames: int,
              analysis: dict | None, error: BaseException | None, scan_manager, config, disk_mb_s) -> dict:
    """One per-file result row; every row has the same keys (MATLAB struct array)."""
    width = roi[2] - roi[0]
    frame_bytes = rows * width * 2
    timing = timing or {}
    reader = timing.get("reader") or {}
    verification = _verification(path) if path is not None else {"status": "NOT SAVED"}
    analysis = analysis or {}
    saved = int(timing.get("written_frames", 0)) if path is not None else 0
    batch_bytes = min(frames, BATCH_FRAMES) * frame_bytes
    peak = reader.get("peak_pending_batches")
    budget = getattr(scan_manager, "writer_queue_byte_budget", None)
    if reader.get("capacity_bytes", 0) < reader.get("wanted_capacity_bytes", 0):
        budget = reader["capacity_bytes"]  # little free memory: the queue was planned smaller
    queue_pct = peak * batch_bytes / budget * 100 if peak is not None and budget else None
    write_s = sum(float(timing.get(k, 0.0)) for k in ("hdf5_batch_write_s", "hdf5_periodic_flush_s",
                                                       "hdf5_final_flush_s")) + float(verification.get("sync_s") or 0.0)
    fps = analysis.get("captured_fps", float("nan"))
    message = f"{type(error).__name__}: {error}" if error is not None else ""
    row = {
        "kind": kind, "rows": rows, "width_px": width, "roi": list(roi), "repeat": repeat,
        "file": str(path) if path is not None else "", "frames_requested": frames, "frames_saved": saved,
        "status": "error" if error is not None else "ok", "error": message,
        "timestamp_method": analysis.get("timestamp_method", "none"),
        "captured_fps": fps, "missed_pulses": analysis.get("missed_pulses"),
        "irregular_intervals": analysis.get("irregular_intervals"),
        "nonpositive_intervals": analysis.get("nonpositive_intervals"),
        "max_interval_periods": analysis.get("max_interval_periods"),
        "counter_gaps": analysis.get("counter_gaps"),
        "fifo_overflow": int(error is not None and "fifo overflow" in str(error).lower()),
        "integrity": verification.get("status", "MISSING"),
        "queue_peak_pct": queue_pct, "queue_full_events": reader.get("queue_full_events"),
        "queue_capacity_bytes": reader.get("capacity_bytes"),  # below the budget if little memory was free
        "write_mb_s": saved * frame_bytes / write_s / MB if write_s > 0 and saved else float("nan"),
        "fsync_s": verification.get("sync_s"),
        "data_rate_mb_s": frame_bytes * fps / MB if fps == fps else float("nan"),
        "disk_margin": (disk_mb_s / (frame_bytes * fps / MB)) if disk_mb_s and fps == fps and fps > 0 else None,
    }
    reasons = _fail_reasons(row, config, disk_mb_s)
    row["passed"] = not reasons
    row["fail_reasons"] = "; ".join(reasons)
    return row


def _height_row(rows: int, roi, repeat_rows: list[dict], config: TriggeredRoiConfig) -> dict:
    def finite(key):
        return [r[key] for r in repeat_rows if isinstance(r[key], (int, float)) and r[key] == r[key]]

    reasons = [f"repeat {r['repeat']}: {r['fail_reasons']}" for r in repeat_rows if not r["passed"]]
    if len(repeat_rows) < config.repeats:
        reasons.append(f"only {len(repeat_rows)} of {config.repeats} repeats ran")
    return {
        "rows": rows, "width_px": roi[2] - roi[0], "roi": list(roi), "repeats_run": len(repeat_rows),
        "passed": not reasons and bool(repeat_rows),
        "captured_fps": float(np.mean(finite("captured_fps"))) if finite("captured_fps") else float("nan"),
        "missed_pulses": sum(finite("missed_pulses")), "fifo_overflows": sum(r["fifo_overflow"] for r in repeat_rows),
        "integrity_ok": all(r["integrity"] == "VERIFIED" for r in repeat_rows) and bool(repeat_rows),
        "queue_peak_pct": max(finite("queue_peak_pct"), default=float("nan")),
        "write_mb_s": min(finite("write_mb_s"), default=float("nan")),
        "data_rate_mb_s": max(finite("data_rate_mb_s"), default=float("nan")),
        "disk_margin": min(finite("disk_margin"), default=float("nan")),
        "fail_reasons": "; ".join(reasons),
    }


def run_triggered_roi_test(
    scan_manager,
    config: TriggeredRoiConfig,
    root: Path | str,
    *,
    disk_report: dict | None = None,
    abort_check: Optional[Callable[[], bool]] = None,
    progress: Optional[Callable[[str], None]] = None,
    on_row: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Run the sweep and (optionally) the soak; return the report (also saved as JSON).

    ``root``: data root; a dated test folder is created inside it.
    ``disk_report``: latest disk-test report (``disk_speed.latest_disk_report``);
    without it no height can pass the disk rule. ``on_row`` receives each
    height's summary row. Raises TriggeredRoiRefused before changing anything
    if ``preflight`` refuses. Other failures end in the report's ``state``
    ("complete", "stopped", "no trigger", "camera lockout", "error").
    """
    abort = abort_check or (lambda: False)
    say = progress or (lambda _text: None)
    plan = preflight(scan_manager, config, root)
    camera = scan_manager.camera
    disk_mb_s = (disk_report or {}).get("summary", {}).get("sustained_mb_s") if disk_report else None
    started = datetime.now()
    folder = new_measurement_folder(Path(root) / "triggered_roi_tests",
                                    f"{started:%Y-%m-%d_%H%M%S}_{config.pulse_rate_hz:g}Hz")
    original_roi = tuple(scan_manager.get_roi())
    original_trigger = scan_manager.get_trigger_mode()
    original_dir = scan_manager.storage_dir
    run_id = f"{config.pulse_rate_hz:g}Hz"
    file_rows: list[dict] = []
    height_rows: list[dict] = []
    soak: dict | None = None
    state, message = "complete", ""
    restore = {"roi_restored": False, "trigger_restored": False, "error": None}

    def lockout() -> bool:
        return bool(getattr(camera, "state_unknown", False)) or not camera.is_connected

    try:
        scan_manager.set_storage_dir(folder)
        for roi in plan["rois"]:
            rows = roi[3] - roi[1]
            if abort():
                state = "stopped"
                break
            say(f"Triggered ROI: {rows} rows, setting ROI and trigger mode...")
            _set_and_verify(scan_manager, roi)
            if not _probe_trigger(scan_manager, config.probe_timeout_s):
                state, message = "no trigger", NO_TRIGGER_MESSAGE
                break
            say(f"Triggered ROI: {rows} rows, recording {config.repeats} x {config.frames_per_height} frames...")
            saved, timings, error = _record(
                scan_manager, f"TrigROI_{rows}rows", rows, config.frames_per_height, config.repeats, run_id, abort,
                continuous=False,
                step_attrs=lambda step, value, rows=rows: {"test_pulse_rate_hz": float(config.pulse_rate_hz),
                                                           "test_roi_rows": int(rows), "test_repeat": int(step) + 1})
            repeats = []
            for index in range(max(len(saved), len(timings))):
                path = saved[index] if index < len(saved) else None
                failed = error if path is None else None
                analysis = analyze_file(path, config.pulse_rate_hz, config.divider) if path is not None else None
                repeats.append(_file_row("sweep", rows, roi, index + 1, path,
                                         timings[index] if index < len(timings) else None, config.frames_per_height,
                                         analysis, failed, scan_manager, config, disk_mb_s))
            if error is not None and len(saved) == len(timings):
                repeats.append(_file_row("sweep", rows, roi, len(saved) + 1, None, None, config.frames_per_height,
                                         None, error, scan_manager, config, disk_mb_s))
            file_rows.extend(repeats)
            row = _height_row(rows, roi, repeats, config)
            height_rows.append(row)
            if on_row is not None:
                on_row(dict(row))
            say(f"Triggered ROI: {rows} rows {'PASS' if row['passed'] else 'FAIL'}"
                + (f" ({row['fail_reasons']})" if row["fail_reasons"] else ""))
            if lockout():
                state, message = "camera lockout", LOCKOUT_ADVICE
                break
            if abort():
                state = "stopped"
                break
            if not row["passed"]:
                break  # ascending: taller heights will not do better
        passing = [r for r in height_rows if r["passed"]]
        if config.include_soak and state == "complete" and passing:
            soak, state, message = _run_soak(scan_manager, config, plan, passing[-1], run_id, abort, say,
                                             disk_mb_s, lockout)
    except Exception as exc:
        state, message = "error", f"{type(exc).__name__}: {exc}"
        if lockout():
            state, message = "camera lockout", f"{message}. {LOCKOUT_ADVICE}"
    finally:
        if scan_manager.state == "LIVE":
            try:
                scan_manager.stop_live()
            except Exception as exc:
                restore["error"] = f"stop_live: {exc}"
        errors = [restore["error"]] if restore["error"] else []
        if camera.is_connected and not getattr(camera, "state_unknown", False):
            # Separate attempts: a failed ROI restore must not leave the trigger mode changed.
            try:
                if tuple(scan_manager.get_roi()) != original_roi:
                    scan_manager.set_roi(original_roi)
                restore["roi_restored"] = tuple(scan_manager.get_roi()) == original_roi
            except Exception as exc:
                errors.append(f"ROI: {type(exc).__name__}: {exc}")
            try:
                if scan_manager.get_trigger_mode() != original_trigger:
                    scan_manager.set_trigger_mode(original_trigger)
                restore["trigger_restored"] = scan_manager.get_trigger_mode() == original_trigger
            except Exception as exc:
                errors.append(f"trigger mode: {type(exc).__name__}: {exc}")
        else:
            errors.append("camera disconnected or in an unknown state: ROI and trigger mode not restored")
        try:
            scan_manager.set_storage_dir(original_dir)
        except OSError as exc:
            errors.append(f"storage folder: {exc}")
        restore["error"] = "; ".join(errors) or None

    report = _report(config, plan, folder, started, state, message, height_rows, file_rows, soak, restore,
                     disk_report, disk_mb_s, original_roi, original_trigger, scan_manager, camera)
    try:
        report["report_file"] = str(write_report(folder / REPORT_NAME, report))
    except OSError as exc:
        report["report_file"] = ""
        report["message"] = (report["message"] + "; " if report["message"] else "") + f"report not saved: {exc}"
    return report


def _run_soak(scan_manager, config, plan, best: dict, run_id, abort, say, disk_mb_s, lockout):
    """Soak the tallest passing height with one continuous recording; return (soak, state, message)."""
    roi = tuple(best["roi"])
    rows = roi[3] - roi[1]
    soak = soak_plan(plan["soak_target_bytes"], rows, plan["width"], config.frames_per_height)
    say(f"Soak: {rows} rows, {soak['files']} files, {soak['bytes'] / 2**30:.1f} GiB...")
    _set_and_verify(scan_manager, roi)
    if not _probe_trigger(scan_manager, config.probe_timeout_s):
        return ({**soak, "rows": rows, "passed": False, "fail_reasons": NO_TRIGGER_MESSAGE, "files_saved": 0},
                "no trigger", NO_TRIGGER_MESSAGE)
    started = time.perf_counter()
    saved, timings, error = _record(scan_manager, f"TrigROI_soak_{rows}rows", rows, soak["frames_per_file"],
                                    soak["files"], f"{run_id}_soak", abort, continuous=True)
    wall_s = time.perf_counter() - started
    say(f"Soak: recording done ({len(saved)} files); checking timestamps...")
    file_rows, previous = [], None
    for index, path in enumerate(saved):
        analysis = analyze_file(path, config.pulse_rate_hz, config.divider, previous_us=previous)
        previous = analysis.get("last_time_us") if analysis["timestamp_method"] == "camera_bcd" else None
        file_rows.append(_file_row("soak", rows, roi, index + 1, path, timings[index] if index < len(timings) else None,
                                   soak["frames_per_file"], analysis, None, scan_manager, config, disk_mb_s))
    missed = [r["missed_pulses"] for r in file_rows]
    fps = [r["captured_fps"] for r in file_rows if r["captured_fps"] == r["captured_fps"]]
    queue = [r["queue_peak_pct"] for r in file_rows if r["queue_peak_pct"] is not None]
    reasons = [f"file {r['repeat']}: {r['fail_reasons']}" for r in file_rows if not r["passed"]]
    if error is not None:
        reasons.append(f"{type(error).__name__}: {error}")
    if len(saved) < soak["files"]:
        reasons.append(f"{len(saved)} of {soak['files']} files saved")
    frame_bytes = rows * plan["width"] * 2
    result = {
        **soak, "rows": rows, "roi": list(roi), "files_saved": len(saved), "bytes_saved": len(saved) * soak[
            "frames_per_file"] * frame_bytes, "wall_s": wall_s,
        "captured_fps": float(np.mean(fps)) if fps else float("nan"),
        "missed_pulses": sum(m for m in missed if m is not None) if missed else None,
        "fifo_overflow": int(error is not None and "fifo overflow" in str(error).lower()),
        "integrity_ok": bool(file_rows) and all(r["integrity"] == "VERIFIED" for r in file_rows),
        "queue_peak_pct": max(queue, default=None),
        "write_mb_s": min((r["write_mb_s"] for r in file_rows if r["write_mb_s"] == r["write_mb_s"]), default=None),
        "error": f"{type(error).__name__}: {error}" if error is not None else "",
        "passed": not reasons, "fail_reasons": "; ".join(reasons), "file_rows": file_rows,
    }
    if lockout():
        return result, "camera lockout", LOCKOUT_ADVICE
    if abort():
        return result, "stopped", "Stopped during the soak."
    return result, "complete", ""


def _narrower_width(scan_manager, height_rows, config, disk_mb_s, width) -> dict | None:
    """If no height passed: the widest X range whose data rate fits the disk with 1.5x margin."""
    if not disk_mb_s:
        return None
    timing_ok = [r for r in height_rows if r["missed_pulses"] == 0 and not r["fifo_overflows"]]
    rows = timing_ok[-1]["rows"] if timing_ok else predicted_rows(config.pulse_rate_hz, config.divider)
    step = max(1, int(scan_manager.camera.get_roi_limits()["steps"][0]))
    minimum = max(1, int(scan_manager.camera.get_roi_limits()["minimum"][0]))
    max_width = disk_mb_s * MB / REQUIRED_MARGIN / (rows * 2 * config.expected_fps)
    fitted = int(max_width) - int(max_width) % step
    return {"rows": rows, "max_width_px": fitted, "current_width_px": width,
            "data_rate_at_max_width_mb_s": fitted * rows * 2 * config.expected_fps / MB,
            "note": ("width is not what limits this run (timing, queue or integrity failed)" if fitted >= width
                     else "below the camera's minimum width" if fitted < minimum
                     else "narrow the X range to at most this width to keep 1.5x disk margin")}


def _report(config, plan, folder, started, state, message, height_rows, file_rows, soak, restore,
            disk_report, disk_mb_s, original_roi, original_trigger, scan_manager, camera) -> dict:
    passing = [r for r in height_rows if r["passed"]]
    best = passing[-1] if passing else None
    saved_bytes = sum(p.stat().st_size for p in folder.iterdir() if p.is_file())
    if best is None:
        recommendation = ("No tested height passed"
                          + (f": {height_rows[0]['fail_reasons']}" if height_rows else f" ({state})") + ".")
    else:
        recommendation = (f"Tallest passing height at {config.pulse_rate_hz:g} Hz: {best['rows']} rows x "
                          f"{best['width_px']} px, {best['captured_fps']:.1f} fps, {best['data_rate_mb_s']:.0f} MB/s, "
                          f"disk margin {best['disk_margin']:.2f}x, queue peak {best['queue_peak_pct']:.1f} %.")
        if soak is not None:
            recommendation += " Soak " + ("PASSED." if soak.get("passed") else f"FAILED: {soak.get('fail_reasons')}.")
        elif config.include_soak:
            recommendation += " Soak not run."
    soak_out = None
    if soak is not None:
        soak_out = {k: v for k, v in soak.items() if k != "file_rows"}
        file_rows = file_rows + soak.get("file_rows", [])
    return {
        "test": "triggered_roi", "report_version": 1, "state": state, "message": message,
        "started": started.isoformat(timespec="seconds"), "finished": datetime.now().isoformat(timespec="seconds"),
        "folder": str(folder),
        "settings": {
            "pulse_rate_hz": config.pulse_rate_hz, "every_second_pulse": config.every_second_pulse,
            "expected_fps": config.expected_fps, "heights_requested": list(config.heights),
            "heights_rows": [r[3] - r[1] for r in plan["rois"]], "frames_per_height": config.frames_per_height,
            "repeats": config.repeats, "include_soak": config.include_soak,
            "soak_target_bytes": plan["soak_target_bytes"], "x_range": list(config.x_range),
            "width_px": plan["width"], "exposure_s": plan["exposure_s"], "trigger_mode": TRIGGER.value,
            "original_trigger_mode": original_trigger.value, "original_roi": list(original_roi),
            "probe_timeout_s": config.probe_timeout_s,
            "writer_queue_byte_budget": getattr(scan_manager, "writer_queue_byte_budget", None),
            "camera_model": str(camera.get_sensor_info().get("model", "")) if camera.is_connected else "",
            "estimate": {"total_bytes": plan["total_bytes"], "total_s": plan["total_s"],
                         "free_bytes_at_start": plan["free_bytes"]},
            "criteria": {"missed_pulses": "0" if config.divider == 1 else "every interval exactly 2 pulse periods",
                         "fifo_overflows": 0, "pixel_verification": "VERIFIED",
                         "queue_peak_pct_max": QUEUE_PEAK_LIMIT_PCT, "disk_margin_min": REQUIRED_MARGIN,
                         "soak_bytes_min": plan["soak_target_bytes"]},
        },
        "disk_test": ({"file": disk_report.get("report_file"), "sustained_mb_s": disk_mb_s,
                       "drive": disk_report.get("settings", {}).get("drive"), "written": disk_report.get("written")}
                      if disk_report else None),
        "summary": {
            "tallest_passing_rows": best["rows"] if best else None,
            "tallest_passing_fps": best["captured_fps"] if best else None,
            "tallest_passing_data_rate_mb_s": best["data_rate_mb_s"] if best else None,
            "tallest_passing_disk_margin": best["disk_margin"] if best else None,
            "tallest_passing_queue_peak_pct": best["queue_peak_pct"] if best else None,
            "soak_passed": soak.get("passed") if soak else None,
            "recommendation": recommendation,
            "narrower_width": None if best else _narrower_width(scan_manager, height_rows, config, disk_mb_s,
                                                                plan["width"]),
            "files_saved": sum(1 for p in folder.glob("*.h5")),
            "bytes_in_folder": saved_bytes,
        },
        "restore": restore,
        "heights": height_rows,
        "files": file_rows,
        "soak": soak_out,
    }


def format_triggered_roi(report: dict) -> str:
    """Result text for the dialog and log."""
    summary = report["summary"]
    lines = [f"Triggered ROI test {report['state']}" + (f": {report['message']}" if report["message"] else "."),
             summary["recommendation"]]
    width = summary.get("narrower_width")
    if width:
        lines.append(f"Narrower width: at most {width['max_width_px']} px at {width['rows']} rows ({width['note']}).")
    restore = report["restore"]
    if restore.get("error") or not (restore["roi_restored"] and restore["trigger_restored"]):
        lines.append(f"Restore: ROI {'OK' if restore['roi_restored'] else 'NOT restored'}, trigger "
                     f"{'OK' if restore['trigger_restored'] else 'NOT restored'}"
                     + (f" ({restore['error']})" if restore.get("error") else ""))
    lines.append(f"Folder: {report['folder']} ({summary['files_saved']} HDF5 files, "
                 f"{summary['bytes_in_folder'] / 2**30:.2f} GiB, all kept)")
    lines.append(f"Report: {report.get('report_file', '')}")
    return "\n".join(lines)
