"""The measurement's parameters as one readable block for ``.verification.json``.

The block goes into the status file of the first step only (``step_0000``). It
is read back from the root attributes of the closed ``.h5`` file, so it says
what was really saved, and a storage worker process does it after recording:
the camera, the motor and the measurement never wait for it.

The ``.h5`` file stays the reference. Two things are only here, because the
file has no place for them: the program version, and where the TC motor stood
when the program did not move it.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np

from ...safe_io import filesystem_path

NOT_READ = "the TC motor position was not read"


def _plain(value: Any) -> Any:
    """JSON-safe copy of an HDF5 attribute; NaN and infinity become None."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if isinstance(value, (np.ndarray, np.generic)):
        value = value.tolist()
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _scaled(value: Any, factor: float) -> float | None:
    """``value * factor`` without floating-point tails, or None if it is missing."""
    return None if value is None else round(float(value) * factor, 6)


def _motor(attrs: dict[str, Any], standing_motor: dict[str, Any] | None) -> dict[str, Any]:
    """Motor position in mm; ``position_mm`` is always where the stage stood for the first step."""
    if "motor_setpoint_mm" in attrs:
        return {"position_mm": attrs.get("motor_position_before_acquisition_mm"),
                "moved_by_program": True,
                "target_mm": attrs["motor_setpoint_mm"],
                "position_after_recording_mm": attrs.get("motor_position_after_acquisition_mm")}
    return {"position_mm": None, "moved_by_program": False,
            **(_plain(standing_motor) if standing_motor else {"note": NOT_READ})}


def read_step_parameters(path: Path | str, *, program_version: str = "unknown",
                         standing_motor: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the parameters of one closed step file, grouped and with units in the names.

    Reads root attributes only, never the images, and changes nothing.
    ``standing_motor`` is what the window knew about the motor when it records
    without moving it (``position_mm``, ``read_utc``, perhaps a ``note``); it is
    ignored if the file has the motor's own readbacks. A parameter the file does
    not have is None.
    """
    import h5py

    with h5py.File(filesystem_path(path), "r") as h5:
        attrs = {key: _plain(value) for key, value in h5.attrs.items()}
    try:
        readback = _plain(json.loads(attrs.get("camera_configuration_json") or "{}"))
    except ValueError:
        readback = {}
    roi = attrs.get("roi_bounds")
    x0, y0, x1, y1 = roi if roi else (None,) * 4
    moved = "motor_setpoint_mm" in attrs
    return {
        "measurement": attrs.get("experiment_name"),
        "run_id": attrs.get("run_id"),
        "recorded_utc": attrs.get("acquisition_timestamp_utc_iso8601"),
        "program_version": program_version,
        "frames": {"per_step": attrs.get("num_frames"), "steps": attrs.get("scan_num_steps"),
                   "saved_in_this_file": attrs.get("frames_written")},
        "roi": {"x": [x0, x1], "y": [y0, y1], "columns": x1 - x0, "rows": y1 - y0,
                "camera_columns_from_1": [x0 + 1, x1], "camera_rows_from_1": [y0 + 1, y1]} if roi else None,
        "camera": {
            "exposure_ms": _scaled(attrs.get("exposure_time_s"), 1e3),
            "exposure_requested_ms": _scaled(attrs.get("exposure_time_requested_s"), 1e3),
            "shutter": attrs.get("readout_mode"),
            "trigger": attrs.get("trigger_mode"),
            "trigger_delay_ms": _scaled(readback.get("delay time"), 1e3),
            "pixel_rate_mhz": _scaled(attrs.get("camera_pixel_rate_hz"), 1e-6),
            "noise_filter": attrs.get("camera_noise_filter"),
            "timestamp": attrs.get("camera_timestamp_mode"),
            "model": attrs.get("camera_model"),
            "serial": attrs.get("camera_serial"),
            "all_settings_read_back": readback,
        },
        "motor": _motor(attrs, standing_motor),
        "scan": {"parameter": attrs.get("scan_parameter_name"), "start": attrs.get("scan_start_value"),
                 "step": attrs.get("scan_step_size"), "steps": attrs.get("scan_num_steps"),
                 "values_are_only_labels": not moved},
        "metadata": {key[len("meta_"):]: value for key, value in sorted(attrs.items()) if key.startswith("meta_")},
    }
