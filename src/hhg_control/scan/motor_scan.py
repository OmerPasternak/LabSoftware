"""Stop-and-go delay scans: move the TC motor, confirm, record, read back.

For every step the sequence is:

1. Move to the setpoint and confirm arrival with the motor sequencer's own
   rule (two agreeing READY readbacks), then hold for ``settle_s``. The last
   readback of that hold is the position *before* recording.
2. Record the camera step file (one FIFO recording per step; the camera is
   never recording while the stage moves).
3. Once the recording has stopped, read the position again *before* the file
   closes. Both readbacks, the drift between them and the step timing are
   written as root attributes of that step's HDF5 file.

Units: positions in mechanical mm (controller coordinates), times in s.
Timestamps named ``*_perf_ns`` use ``time.perf_counter_ns`` on the
acquisition PC, the same clock as each frame's ``host_frame_read_monotonic_ns``,
so motion, recorder start and frame delivery can be lined up per step.

Safety: every setpoint (and the backlash approach point) is validated against
the connected motor's reviewed limits before anything moves. A motor fault or
an unreadable position stops the scan before the next move; files that are
already closed still finish their integrity checks. Raw camera data are never
changed or dropped: a step whose stage drifted during recording is flagged in
its metadata, not discarded.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

import numpy as np

from hhg_control.camera.sequencer.scan_manager import AcquisitionAborted
from hhg_control.tc_motor.drivers.base import MotorError, MotorSafetyError, MotorStatus
from hhg_control.tc_motor import lab_settings
from hhg_control.tc_motor.sequencer import MotionAborted

MOTOR_STEP_METADATA_VERSION = "1.0"
DEFAULT_PARAMETER_NAME = "TC motor position (mm)"
# Setpoints are rounded to 1 nm so start + i*step float noise never reaches PA.
SETPOINT_DECIMALS = 6


class MotorScanError(MotorError):
    """The scan stopped because the motor could not be moved or read reliably."""


@dataclass(frozen=True)
class MotorScanPlan:
    """Scan geometry in mechanical mm and timing in s.

    ``start_mm`` and ``step_mm``: setpoint i is ``start_mm + i * step_mm``
    (the step may be 0 for a stationary test, or negative).
    ``frames_per_step``: camera frames recorded at every setpoint.
    ``settle_s``: stable hold after confirmed arrival, before recording (>= 0);
    ``None`` (default) takes the lab-wide ``lab_settings.MOTOR_SETTLE_S``,
    which scans should keep using.
    ``move_timeout_s``: per-step limit for move, arrival check and settle (> 0).
    ``drift_tolerance_mm``: readback change during recording that flags the
    step in its metadata (> 0). Flagged data are kept, never dropped.
    ``approach_mm``: before the first recorded step, stop this far before it
    on the side opposite the scan direction, so every point is approached
    from the same side (backlash). 0 disables it.
    """

    start_mm: float
    step_mm: float
    num_steps: int
    frames_per_step: int
    settle_s: float | None = None
    move_timeout_s: float = 30.0
    drift_tolerance_mm: float = 0.002
    approach_mm: float = 0.05

    def __post_init__(self) -> None:
        if self.settle_s is None:
            object.__setattr__(self, "settle_s", lab_settings.MOTOR_SETTLE_S)
        for name in ("start_mm", "step_mm", "settle_s", "move_timeout_s", "drift_tolerance_mm", "approach_mm"):
            value = float(getattr(self, name))
            if not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number.")
            object.__setattr__(self, name, value)
        for name in ("num_steps", "frames_per_step"):
            value = getattr(self, name)
            if isinstance(value, bool) or int(value) != value or value < 1:
                raise ValueError(f"{name} must be a whole number >= 1.")
            object.__setattr__(self, name, int(value))
        if self.settle_s < 0 or self.approach_mm < 0:
            raise ValueError("settle_s and approach_mm must not be negative.")
        if self.move_timeout_s <= 0 or self.drift_tolerance_mm <= 0:
            raise ValueError("move_timeout_s and drift_tolerance_mm must be positive.")

    @property
    def direction(self) -> float:
        """+1 for an increasing (or stationary) scan, -1 for a decreasing one."""
        return -1.0 if self.step_mm < 0 else 1.0

    def setpoint(self, step: int) -> float:
        """Setpoint of step ``step`` in mm, rounded to 1 nm."""
        return round(self.start_mm + step * self.step_mm, SETPOINT_DECIMALS)

    def approach_point(self, start_step: int) -> float | None:
        """Backlash approach position before ``start_step``, or None if disabled."""
        if self.approach_mm == 0:
            return None
        return round(self.setpoint(start_step) - self.direction * self.approach_mm, SETPOINT_DECIMALS)


class _AbortFlag:
    """Present a GUI abort callback as the event the motor sequencer polls."""

    def __init__(self, check: Callable[[], bool]) -> None:
        self._check = check

    def is_set(self) -> bool:
        return bool(self._check())


def _state_text(status: MotorStatus) -> str:
    return f"{status.state_code}: {status.state}"


def _position(status: MotorStatus | None) -> float:
    """HDF5 attributes cannot hold None; an unknown position is NaN."""
    if status is None or status.position_mm is None:
        return float("nan")
    return float(status.position_mm)


def _recovery_count(motor) -> int:
    """Total serial re-asks so far, or -1 when the driver does not count them."""
    count = getattr(motor.driver, "reply_recovery_count", None)
    return int(count) if count is not None else -1


def _recovery_seconds(motor) -> float:
    """Total seconds lost to serial re-asks so far, or NaN when not counted."""
    seconds = getattr(motor.driver, "reply_recovery_s", None)
    return float(seconds) if seconds is not None else float("nan")


def _interval_s(timeline: dict, later: str, earlier: str) -> float:
    """Seconds between two ``perf_counter_ns`` entries, NaN if either is missing."""
    a, b = timeline.get(later), timeline.get(earlier)
    return (a - b) / 1e9 if a is not None and b is not None else float("nan")


def _record_parts(calls, record_call_s: float) -> dict[str, Any]:
    """Split the camera's record() call into the vendor's own timed SDK calls (s).

    ``calls``: (layer, name, seconds) from the PCO driver. ``record_old_recorder_s``
    is stopping and deleting the previous step's recorder, ``record_init_s``
    allocating this step's FIFO buffers, ``record_unlogged_s`` the time no
    vendor call reported (Python inside pco). NaN / "" when not measured.
    """
    nan = float("nan")
    if not calls:
        return {"record_arm_s": nan, "record_old_recorder_s": nan, "record_create_s": nan,
                "record_init_s": nan, "record_start_s": nan, "record_other_sdk_s": nan,
                "record_unlogged_s": nan, "record_sdk_call_count": 0, "record_sdk_calls": ""}

    def total(layer: str, *names: str) -> float:
        return float(sum(s for lay, name, s in calls if lay == layer and name in names))

    named = {
        "record_arm_s": total("sdk", "arm_camera"),
        "record_old_recorder_s": total("rec", "stop_record", "delete"),
        "record_create_s": total("rec", "create"),
        "record_init_s": total("rec", "init"),
        "record_start_s": total("rec", "start_record"),
    }
    logged = float(sum(s for *_, s in calls))
    return {
        **named,
        "record_other_sdk_s": logged - sum(named.values()),
        "record_unlogged_s": record_call_s - logged,
        "record_sdk_call_count": len(calls),
        "record_sdk_calls": "; ".join(f"{lay}.{name} {s:.3f}" for lay, name, s in calls),
    }


def step_timing(record: dict[str, Any], camera_timing: dict, writer_timing: dict, reader: dict) -> dict[str, Any]:
    """Per-step timing breakdown in s (NaN = not measured), for benchmark reports only.

    ``record`` is the scan's own per-step record (move, readback and hand-off
    times), ``camera_timing`` the driver's ``last_recording_timing``,
    ``writer_timing``/``reader`` the scan manager's ``last_step_timing`` and
    reader summary. Nothing here is written to the HDF5 file. Intervals, in order:
    approach (first step only) -> motor dispatch (READY check + PA) -> travel
    (PA -> first not-moving reading) -> confirm (-> two agreeing READY) ->
    settle -> camera setup (file open, writer/reader start, SDK reads) ->
    record() -> first frame -> recording and stop -> post readback -> file
    close and hand-off to the storage checks.
    """
    move = record.get("move_timing", {})
    t = {
        "move_started": record.get("move_started_ns"),
        "target_move_started": move.get("started_ns"),
        "dispatched": move.get("dispatched_ns"),
        "first_stopped": move.get("first_stopped_ns"),
        "confirmed": move.get("confirmed_ns"),
        "settled": move.get("settled_ns"),
        "ready": record.get("ready_ns"),
        "record_called": camera_timing.get("record_called_ns"),
        "record_returned": camera_timing.get("record_returned_ns"),
        "first_frame": camera_timing.get("first_frame_ns"),
        "finished": record.get("acquisition_finished_ns"),
        "readback_started": record.get("readback_started_ns"),
        "readback_done": record.get("readback_done_ns"),
        "handed": record.get("handed_to_storage_ns"),
    }
    nan = float("nan")
    camera_setup = _interval_s(t, "record_called", "ready")
    hdf5_open = float(writer_timing.get("hdf5_open_and_setup_s", nan))
    recoveries_before = record.get("recoveries_before", -1)
    recoveries_after = record.get("recoveries_after", -1)
    record_call = _interval_s(t, "record_returned", "record_called")
    return {
        "approach_s": _interval_s(t, "target_move_started", "move_started"),
        "motor_dispatch_s": _interval_s(t, "dispatched", "target_move_started"),
        "motor_travel_s": _interval_s(t, "first_stopped", "dispatched"),
        "motor_confirm_s": _interval_s(t, "confirmed", "first_stopped"),
        "motor_settle_s": _interval_s(t, "settled", "confirmed"),
        "motor_status_polls": int(move.get("status_polls", -1)),
        "motor_reply_recoveries": (recoveries_after - recoveries_before
                                   if recoveries_after >= 0 and recoveries_before >= 0 else -1),
        "motor_reply_recovery_s": record.get("recovery_s_after", nan) - record.get("recovery_s_before", nan),
        "move_confirm_settle_s": _interval_s(t, "ready", "move_started"),
        "camera_setup_s": camera_setup,
        "hdf5_open_and_setup_s": hdf5_open,
        "writer_reader_start_s": camera_setup - hdf5_open,
        "record_call_s": record_call,
        **_record_parts(camera_timing.get("record_sdk_calls"), record_call),
        "record_fifo_bytes": int(camera_timing.get("fifo_bytes", -1)),
        "first_frame_wait_s": _interval_s(t, "first_frame", "record_returned"),
        "ready_to_first_frame_s": _interval_s(t, "first_frame", "ready"),
        "first_frame_to_stopped_s": _interval_s(t, "finished", "first_frame"),
        "post_readback_s": _interval_s(t, "readback_done", "readback_started"),
        "close_and_handoff_s": _interval_s(t, "handed", "readback_done"),
        "writer_drain_s": float(writer_timing.get("writer_drain_after_producer_s", nan)),
        "hdf5_close_s": float(writer_timing.get("hdf5_close_s", nan)),
        "hdf5_batch_write_s": float(writer_timing.get("hdf5_batch_write_s", nan)),
        "frames_written": int(writer_timing.get("written_frames", -1)),
        "reader_peak_pending_batches": int(reader.get("peak_pending_batches", -1)),
        "reader_capacity_bytes": int(reader.get("capacity_bytes", -1)),
        "reader_queue_full_events": int(reader.get("queue_full_events", -1)),
        "step_total_s": _interval_s(t, "handed", "move_started"),
        "move_started_ns": t["move_started"] if t["move_started"] is not None else -1,
        "handed_to_storage_ns": t["handed"] if t["handed"] is not None else -1,
    }


def preflight_motor_scan(motor, plan: MotorScanPlan, start_step: int = 0) -> MotorStatus:
    """Check the motor and the whole path before any motion; return the readback.

    Requires a connected, motion-enabled sequencer under a reviewed profile
    that reports READY without a controller error. Every remaining setpoint
    and the approach point must be inside the limits, and each consecutive
    move (from the current position) must respect the per-move limit. A
    latched STOP from an earlier, stopped segment is acknowledged here; this
    is only reached from an explicit measurement, benchmark or long-scan start.
    """
    if not 0 <= start_step < plan.num_steps:
        raise ValueError(f"start_step must be between 0 and {plan.num_steps - 1}.")
    if not motor.is_connected:
        raise MotorSafetyError("Connect the TC motor before a motor scan.")
    if not motor.motion_enabled or motor.limits is None:
        raise MotorSafetyError("TC motor motion is locked; connect with the reviewed lab profile.")
    if motor.communication_uncertain:
        raise MotorSafetyError("TC motor communication is uncertain; reconnect before scanning.")
    if motor.stop_requested:
        motor.acknowledge_stop()
    # validate_target also keeps half an encoder count (mm) clear of the limits.
    targets = []
    for i in range(start_step, plan.num_steps):
        try:
            targets.append(motor.driver.validate_target(plan.setpoint(i)))
        except MotorSafetyError as exc:
            raise MotorSafetyError(f"Scan step {i + 1} refused: {exc}") from exc
    approach = plan.approach_point(start_step)
    if approach is not None:
        try:
            motor.driver.validate_target(approach)
        except MotorSafetyError as exc:
            raise MotorSafetyError(f"Scan approach point refused: {exc}") from exc
    status = motor.snapshot()
    if status.error_code:
        raise MotorSafetyError(f"TC motor reports controller error {status.error_code:#x}.")
    if status.is_moving or not status.is_ready or status.position_mm is None:
        raise MotorSafetyError(f"TC motor is not READY ({_state_text(status)}).")
    current = status.position_mm
    for target in ([approach] if approach is not None else []) + targets:
        motor.driver.validate_move(current, target)
        current = target
    return status


def run_motor_camera_scan(
    scan_manager,
    motor,
    plan: MotorScanPlan,
    *,
    experiment_name: str,
    param_name: str = DEFAULT_PARAMETER_NAME,
    start_step: int = 0,
    run_id: str | None = None,
    abort_check: Optional[Callable[[], bool]] = None,
    preview=None,
    on_step_start: Optional[Callable[[int, float], None]] = None,
    motor_source: str = "unknown",
    clock_ns: Callable[[], int] = time.perf_counter_ns,
    measurement_attrs: Optional[dict[str, Any]] = None,
    on_motor_status: Optional[Callable[[MotorStatus], None]] = None,
) -> Iterator[tuple[int, float, Path, np.ndarray, dict[str, Any]]]:
    """Run a stop-and-go scan; yield ``(step, setpoint_mm, file, last_frame, motor_metadata)``.

    ``measurement_attrs`` (the operator's scan metadata) are written unchanged
    as root attributes in every step file, next to the motor attributes.
    ``on_motor_status`` receives each status read during the moves (display only).
    ``scan_manager`` is a connected ``CameraScanManager``; ``motor`` is a
    connected ``MotorSequencer``. The camera's ROI, exposure and trigger mode
    are whatever is configured and verified before the call; they are not
    changed between steps. Normal exhaustion means every step was recorded and
    every closed file passed its checks. When ``abort_check`` returns True the
    scan ends after the current batch or move, like the camera scan's STOP;
    the caller decides whether that was a stop. A motor fault raises
    ``MotorScanError`` after already closed files finish their checks.
    """
    abort = abort_check or (lambda: False)
    preflight_motor_scan(motor, plan, start_step)
    cancel = _AbortFlag(abort)
    plan_json = json.dumps({**asdict(plan), "start_step": int(start_step)}, sort_keys=True)
    limits_json = json.dumps(asdict(motor.limits), sort_keys=True)
    steps: dict[int, dict[str, Any]] = {}
    errors: list[BaseException] = []

    def move(step: int, value: float) -> None:
        if errors:
            # A motor problem was recorded after the previous recording.
            raise AcquisitionAborted("Scan stopped: the TC motor state could not be confirmed.")
        target = plan.setpoint(step)
        if on_step_start is not None:
            on_step_start(step, target)
        record: dict[str, Any] = {
            "move_started_utc": datetime.now(timezone.utc).isoformat(),
            "move_started_ns": clock_ns(),
            "recoveries_before": _recovery_count(motor),
            "recovery_s_before": _recovery_seconds(motor),
            "approach_position_mm": float("nan"),
        }
        try:
            approach = plan.approach_point(start_step) if step == start_step else None
            if approach is not None:
                motor.move_to(approach, timeout_s=plan.move_timeout_s, settle_s=0.0, cancel_event=cancel,
                              on_status=on_motor_status)
                record["approach_position_mm"] = approach
            ready = motor.move_to(target, timeout_s=plan.move_timeout_s, settle_s=plan.settle_s,
                                  cancel_event=cancel, on_status=on_motor_status)
            record["move_timing"] = dict(getattr(motor, "last_move_timing", {}) or {})
        except MotionAborted as exc:
            if not abort():
                errors.append(exc)
            raise AcquisitionAborted(str(exc)) from exc
        except BaseException as exc:
            errors.append(exc)
            raise AcquisitionAborted(f"TC motor move to {target:g} mm failed: {exc}") from exc
        record["ready_ns"] = clock_ns()
        record["before"] = ready
        steps[step] = record

    def attrs_before(step: int, value: float) -> dict[str, Any]:
        record = steps[step]
        before: MotorStatus = record["before"]
        return {
            "motor_step_metadata_version": MOTOR_STEP_METADATA_VERSION,
            "motor_source": str(motor_source),
            "motor_setpoint_mm": plan.setpoint(step),
            "motor_position_before_acquisition_mm": _position(before),
            "motor_state_before_acquisition": _state_text(before),
            "motor_error_code_before_acquisition": int(before.error_code),
            "motor_settle_s": plan.settle_s,
            "motor_move_timeout_s": plan.move_timeout_s,
            "motor_arrival_tolerance_mm": float(motor.position_tolerance_mm),
            "motor_drift_tolerance_mm": plan.drift_tolerance_mm,
            "motor_approach_direction": plan.direction,
            "motor_approach_mm": plan.approach_mm,
            "motor_approach_position_mm": record["approach_position_mm"],
            "motor_move_started_utc": record["move_started_utc"],
            "motor_move_confirm_settle_s": (record["ready_ns"] - record["move_started_ns"]) / 1e9,
            "motor_limits_json": limits_json,
            "motor_scan_plan_json": plan_json,
            "timing_motor_move_started_perf_ns": int(record["move_started_ns"]),
            "timing_motor_ready_perf_ns": int(record["ready_ns"]),
        }

    def attrs_after(step: int, value: float) -> dict[str, Any]:
        record = steps[step]
        finished = clock_ns()
        record["acquisition_finished_ns"] = finished
        attrs: dict[str, Any] = {"timing_acquisition_finished_perf_ns": int(finished)}
        record["readback_started_ns"] = clock_ns()
        try:
            after = motor.snapshot()
            record["readback_done_ns"] = clock_ns()
        except BaseException as exc:
            errors.append(exc)
            attrs.update({
                "motor_position_after_acquisition_mm": float("nan"),
                "motor_post_check_error": f"Position readback after recording failed: {exc}",
                "motor_drift_exceeded": True,
            })
            record["after_attrs"] = attrs
            return attrs
        recoveries_after = _recovery_count(motor)
        record["recoveries_after"] = recoveries_after
        record["recovery_s_after"] = _recovery_seconds(motor)
        before_mm = _position(record["before"])
        after_mm = _position(after)
        drift = after_mm - before_mm
        exceeded = not (abs(drift) <= plan.drift_tolerance_mm)  # NaN counts as exceeded
        attrs.update({
            "motor_position_after_acquisition_mm": after_mm,
            "motor_state_after_acquisition": _state_text(after),
            "motor_error_code_after_acquisition": int(after.error_code),
            "motor_moving_after_acquisition": bool(after.is_moving),
            "motor_drift_during_acquisition_mm": drift,
            "motor_drift_exceeded": bool(exceeded),
            "motor_reply_recoveries_during_step": (
                recoveries_after - record["recoveries_before"]
                if recoveries_after >= 0 and record["recoveries_before"] >= 0 else -1
            ),
        })
        if after.error_code or after.is_moving or not after.is_ready:
            message = (f"TC motor was not READY and still after step {step + 1} "
                       f"({_state_text(after)}, error {after.error_code:#x}).")
            attrs["motor_post_check_error"] = message
            errors.append(MotorScanError(message))
        record["after_attrs"] = attrs
        return attrs

    for step, value, path, frame in scan_manager.execute_scan(
        experiment_name=experiment_name,
        param_name=param_name,
        start_value=plan.start_mm,
        step_size=plan.step_mm,
        num_steps=plan.num_steps,
        num_frames=plan.frames_per_step,
        start_step=start_step,
        on_step_start=move,
        abort_check=abort,
        run_id=run_id,
        measurement_attrs=measurement_attrs,
        continuous=False,
        preview=preview,
        step_attrs=attrs_before,
        after_frames=attrs_after,
    ):
        record = steps.pop(step, {})
        summary = {**attrs_before_summary(record), **record.get("after_attrs", {})}
        if record:
            # Diagnostics for benchmark reports only; not written to the step file.
            record["handed_to_storage_ns"] = clock_ns()
            writer_timing = dict(getattr(scan_manager, "last_step_timing", {}) or {})
            summary["step_timing"] = step_timing(
                record, dict(getattr(scan_manager.camera, "last_recording_timing", {}) or {}),
                writer_timing, writer_timing.get("reader", {}) or {})
        yield step, plan.setpoint(step), path, frame, summary
    if errors:
        raise MotorScanError(f"Motor scan stopped: {errors[0]}") from errors[0]


def attrs_before_summary(record: dict[str, Any]) -> dict[str, Any]:
    """Small per-step summary for logs: readback before recording and move time."""
    if not record:
        return {}
    return {
        "motor_position_before_acquisition_mm": _position(record.get("before")),
        "motor_move_confirm_settle_s": (record["ready_ns"] - record["move_started_ns"]) / 1e9,
    }
