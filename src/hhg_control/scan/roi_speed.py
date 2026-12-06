"""ROI speed test: free-running frame rate versus ROI height. Saves no frames.

Like live view, this only times frames: for each height it sets a vertically
centred ROI (same X range as now), records a short free-running burst, and
throws the pixels away. The ROI and trigger mode are restored afterwards.

Why height: the pco.edge 5.5 reads rows sequentially from the sensor centre,
so the frame time grows with the number of rows; width barely matters. On
USB 3.0 in Global Shutter the datasheet gives 455 fps at 2560 x 128 (about
58,000 rows/s), which ``datasheet_fps`` scales by height for comparison.

For an external trigger at ``rate_hz`` the camera can accept a pulse only
when the previous frame is finished, so it captures every k-th pulse with
k = ceil(frame_time * (1 + margin) * rate). The 3 % margin reflects the
benchmark: at 1 kHz a ~2.0 ms frame time missed the pulse 2.0 ms later.
"""

from __future__ import annotations

import math
import time
from typing import Callable, Optional

from hhg_control.camera.drivers.base_camera import TriggerMode

DATASHEET_ROWS_PER_S = 455 * 128  # pco.edge 5.5, USB 3.0, Global Shutter, 2560 x 128 at 455 fps
TRIGGER_MARGIN = 0.03
PULSE_RATES_HZ = (500.0, 1000.0)


def datasheet_fps(rows: int) -> float:
    """Typical USB 3.0 Global Shutter frame rate scaled from 455 fps at 128 rows."""
    return DATASHEET_ROWS_PER_S / rows


def pulses_captured(frame_time_s: float, rate_hz: float, margin: float = TRIGGER_MARGIN) -> tuple[int, float]:
    """Return (k, fps): the camera takes every k-th pulse, giving rate_hz / k frames per second."""
    k = max(1, math.ceil(frame_time_s * (1 + margin) * rate_hz))
    return k, rate_hz / k


def centred_roi(camera, current_roi: tuple[int, int, int, int], rows: int) -> tuple[int, int, int, int]:
    """Same X range as ``current_roi``; ``rows`` high, centred on the sensor and on the camera's Y grid."""
    height = int(camera.get_sensor_info().get("height", 2160))
    limits = camera.get_roi_limits()
    step = max(1, int(limits["steps"][1]))
    minimum = max(1, int(limits["minimum"][1]))
    rows = max(minimum, min(height, rows))
    rows -= rows % step
    if limits["symmetric"][1] and (height - rows) % 2:
        rows -= step
    y0 = (height - rows) // 2
    y0 -= y0 % step
    roi = (current_roi[0], y0, current_roi[2], y0 + rows)
    camera.validate_roi(roi)
    return roi


def measure_roi_speed(
    scan_manager,
    heights: list[int],
    *,
    frames: int = 300,
    abort_check: Optional[Callable[[], bool]] = None,
    progress: Optional[Callable[[str], None]] = None,
    on_row: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Measure free-running fps for each height; return rows and recommendations.

    ``frames`` (>= 10) per height. The camera must be connected and idle (no
    live view or scan). Exposure is left as configured; the trigger mode is
    switched to free-running for the test and restored afterwards.
    """
    if frames < 10:
        raise ValueError("Use at least 10 frames per height.")
    if not heights:
        raise ValueError("Enter at least one ROI height.")
    abort = abort_check or (lambda: False)
    camera = scan_manager.camera
    original_roi = scan_manager.get_roi()
    original_trigger = scan_manager.get_trigger_mode()
    exposure_s = float(camera.get_exposure_time())
    rows_out: list[dict] = []
    state = "complete"
    try:
        if original_trigger != TriggerMode.AUTO_SEQUENCE:
            scan_manager.set_trigger_mode(TriggerMode.AUTO_SEQUENCE)
        for requested in heights:
            if abort():
                state = "stopped"
                break
            roi = centred_roi(camera, original_roi, int(requested))
            scan_manager.set_roi(roi)
            if scan_manager.get_roi() != roi:
                raise RuntimeError("Camera ROI readback differs from the speed-test ROI.")
            times: list[float] = []
            iterator = camera.iter_frames(frames, batch_size=4, stop_check=abort)
            try:
                for _images, metadata in iterator:  # pixels are discarded: timing only
                    received = time.perf_counter_ns()
                    for item in metadata:
                        stamp = item.get("host_frame_read_monotonic_ns")
                        times.append(float(stamp if stamp is not None else received))
            finally:
                iterator.close()
            if abort() and len(times) < frames:
                state = "stopped"
                break
            elapsed = (times[-1] - times[0]) / 1e9 if len(times) > 1 else math.nan
            fps = (len(times) - 1) / elapsed if elapsed and elapsed > 0 else math.nan
            frame_time = 1.0 / fps if fps and math.isfinite(fps) else math.nan
            rows = roi[3] - roi[1]
            row = {"rows": rows, "roi": list(roi), "measured_fps": fps, "frame_time_ms": frame_time * 1000,
                   "datasheet_fps": datasheet_fps(rows), "frames": len(times)}
            for rate in PULSE_RATES_HZ:
                if math.isfinite(frame_time):
                    k, captured = pulses_captured(frame_time, rate)
                else:
                    k, captured = 0, math.nan
                row[f"every_nth_pulse_{int(rate)}hz"] = k
                row[f"triggered_fps_{int(rate)}hz"] = captured
            rows_out.append(row)
            if on_row is not None:
                on_row(row)
            if progress is not None:
                progress(f"ROI speed: {rows} rows -> {fps:.0f} fps ({frame_time * 1000:.2f} ms per frame)")
    finally:
        try:
            scan_manager.set_roi(original_roi)
        finally:
            if scan_manager.get_trigger_mode() != original_trigger:
                scan_manager.set_trigger_mode(original_trigger)

    def tallest(rate: int, k: int):
        fits = [r for r in rows_out if 0 < r[f"every_nth_pulse_{rate}hz"] <= k]
        return max(fits, key=lambda r: r["rows"])["rows"] if fits else None

    return {
        "state": state,
        "exposure_s": exposure_s,
        "rows": rows_out,
        "tallest_rows_every_pulse_1000hz": tallest(1000, 1),
        "tallest_rows_every_2nd_pulse_1000hz": tallest(1000, 2),
        "tallest_rows_every_pulse_500hz": tallest(500, 1),
    }


def format_roi_speed(result: dict) -> str:
    """One-paragraph recommendation for the dialog and log."""
    def rows(value):
        return f"{value} rows" if value else "none of the tested heights"

    return (f"ROI speed test {result['state']} (exposure {result['exposure_s'] * 1000:g} ms). Tallest ROI that "
            f"catches every pulse at 1 kHz: {rows(result['tallest_rows_every_pulse_1000hz'])}; every 2nd pulse at "
            f"1 kHz: {rows(result['tallest_rows_every_2nd_pulse_1000hz'])}; every pulse at 500 Hz: "
            f"{rows(result['tallest_rows_every_pulse_500hz'])}. Free-running rate is the 'Measured fps' column.")
