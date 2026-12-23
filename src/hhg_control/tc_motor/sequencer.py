"""Reusable, serialized motor operations with bounded motion and latched STOP."""

from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import threading
import time
# Diagnostics clock, bound at import so tests that fake ``time`` keep working.
from time import perf_counter_ns as _diagnostic_ns
from typing import Generic, TypeVar

from . import lab_settings
from .drivers.base import READBACK_TOLERANCE_MM, BaseMotor, MotorError, MotorInfo, MotorLimits, MotorSafetyError, MotorStatus, finite

T = TypeVar("T")


class MotionAborted(MotorError):
    """Motion or measurement sequencing was cancelled; completion is not claimed."""


class MotionTimeout(MotorError, TimeoutError):
    """Motion, settling, or stop verification exceeded its bounded deadline."""


@dataclass(frozen=True)
class ScanPoint(Generic[T]):
    """Position/state readback paired with the unmodified measurement result."""

    status: MotorStatus
    measurement: T


class MotorSequencer:
    """Own one driver and serialize its I/O for GUI workers or measurement loops.

    ``request_stop`` is the only method intended for another thread during an
    operation. It sets a persistent event; the I/O owner sends STOP on its next
    bounded poll. ``acknowledge_stop`` explicitly rearms an idle sequencer.
    A software STOP depends on working communication and is not an emergency
    hardware interlock. Measurement callbacks must themselves have bounded waits.
    """

    def __init__(
        self,
        driver: BaseMotor,
        poll_interval_s: float = 0.05,
        position_tolerance_mm: float = 0.001,
        *,
        stop_timeout_s: float = 3.0,
    ) -> None:
        """Set positive poll/stop times in s and arrival tolerance in mechanical mm."""
        self.driver = driver
        self.poll_interval_s = self._positive(poll_interval_s, "Poll interval (s)")
        self.position_tolerance_mm = self._positive(position_tolerance_mm, "Position tolerance (mm)")
        self.stop_timeout_s = self._positive(stop_timeout_s, "Stop verification timeout (s)")
        self._operation_lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._stop_generation = 0
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._inspection_status: MotorStatus | None = None
        # Timeline of the most recent single-target move (diagnostics only).
        self.last_move_timing: dict = {}

    @staticmethod
    def _positive(value: float, name: str) -> float:
        """Validate a finite, strictly positive duration or tolerance."""
        number = finite(value, name)
        if number <= 0:
            raise MotorSafetyError(f"{name} must be positive.")
        return number

    @property
    def limits(self) -> MotorLimits | None:
        """Expose the driver's immutable envelope, if a profile was supplied."""
        return self.driver.limits

    @property
    def is_connected(self) -> bool:
        """Return cached session ownership without performing hardware I/O."""
        return self.driver.is_connected

    @property
    def motion_enabled(self) -> bool:
        """Return cached motion permission without performing hardware I/O."""
        return self.driver.motion_enabled

    @property
    def communication_uncertain(self) -> bool:
        """Return the driver's latched serial fault without performing I/O."""
        return self.driver.communication_uncertain

    @property
    def query_only(self) -> bool:
        """Whether this driver deliberately has no STOP or motion commands."""
        return self.driver.query_only

    @property
    def stop_requested(self) -> bool:
        """Return whether STOP is latched and requires explicit acknowledgement."""
        return self._stop_event.is_set()

    @property
    def inspection_settings(self) -> dict:
        """Copy cached controller inspection values without performing hardware I/O."""
        return dict(getattr(self.driver, "inspection_settings", {}))

    @contextmanager
    def _operation(self):
        """Reject concurrent operations instead of queueing stale motion commands."""
        if not self._operation_lock.acquire(blocking=False):
            raise MotorError("Another motor operation is active; use request_stop() to cancel it.")
        try:
            yield
        finally:
            self._operation_lock.release()

    def connect(self) -> MotorInfo:
        """Connect without clearing STOP, homing, zeroing, or changing settings."""
        with self._operation():
            if not self.is_connected:
                self._inspection_status = None
            return self.driver.connect()

    def snapshot(self) -> MotorStatus:
        """Read one status on the I/O owner; do not poll concurrently with moves."""
        with self._operation():
            status = self.driver.get_status()
            if self.query_only:
                self._inspection_status = status
            return status

    def setup_report(self) -> dict:
        """Inspect current state without motion; keep native units explicitly unverified.

        Settings come from connection/preflight readbacks. Query-only sessions
        use their cached snapshot so a report can be saved after a serial fault.
        """
        with self._operation():
            info = self.driver.info
            if info is None or not self.is_connected:
                raise MotorError("Connect before collecting a setup report.")
            uncertain = self.communication_uncertain
            if self.query_only:
                status = None if uncertain else self._inspection_status
            else:
                status = self.driver.get_status()
            if status is None:
                reference_check = "Current READY status is unconfirmed. Do not infer reference from position alone."
            elif status.is_ready:
                reference_check = "Controller reports READY; physical reference/zero still needs review."
            else:
                reference_check = "Controller does not report READY. Do not infer reference from position alone."
            return {
                "schema_version": 1,
                "report_type": "tc_motor_setup_inspection",
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "identity": asdict(info),
                "status": asdict(status) if status is not None else None,
                "status_source": "Last completed inspection snapshot" if self.query_only else "Fresh readback",
                "last_successful_status": asdict(self._inspection_status) if self._inspection_status is not None else None,
                "communication_uncertain": uncertain,
                "native_settings": self.inspection_settings,
                "transport": dict(getattr(self.driver, "transport_details", {})),
                "settings_source": "Last connection/preflight readbacks; not re-queried for export.",
                "units_note": (
                    "Native settings/position are controller units. SU readback alone does not prove mm; "
                    "position_mm is populated only after the reviewed profile matches."
                ),
                "reviewed_limits": asdict(self.limits) if self.limits is not None else None,
                "motion_profile_enabled": self.motion_enabled,
                "stop_latched": self.stop_requested,
                "move_permitted_now": bool(status is not None and self.motion_enabled and status.is_ready
                                           and not status.is_moving and not self.stop_requested),
                "reference_check": reference_check,
                "homing_supported": False,
                "homing_note": "Home type/speed/timeout are not collected. Homing needs a separate reviewed procedure.",
                "not_proven_by_report": [
                    "Physical controller label and installed actuator/serial pairing.",
                    "Stage-specific encoder calibration and actual mm displacement/direction.",
                    "Mounted safe travel, per-move limit, cable clearance, and stopping distance.",
                    "Supervised physical motion, STOP/holding, and disconnect acceptance.",
                ],
            }

    def request_stop(self) -> None:
        """Set sequencer/driver cancellation events from any thread, without I/O."""
        with self._stop_lock:
            self._stop_generation += 1
            self._stop_event.set()
            # The driver method is event-only, so it can interrupt its own
            # read-only preflight before it dispatches a later move command.
            self.driver.request_stop()

    def acknowledge_stop(self) -> None:
        """Explicitly clear STOP only while connected, idle, and confirmed stopped."""
        with self._operation():
            with self._stop_lock:
                generation = self._stop_generation
            if self.driver.get_status().is_moving:
                raise MotorSafetyError("Cannot acknowledge STOP while the motor is moving.")
            with self._stop_lock:
                if generation != self._stop_generation:
                    raise MotionAborted("A new STOP arrived during acknowledgement; STOP remains latched.")
                self.driver.acknowledge_stop()
                self._stop_event.clear()

    def _check_cancel(self, cancel_event: threading.Event | None) -> None:
        """Raise on either cancellation source; retain the persistent STOP latch."""
        if self._stop_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
            self.request_stop()
            raise MotionAborted("Motor operation aborted; STOP remains latched.")

    def _stop_and_verify(self) -> MotorStatus:
        """Send a controlled STOP and confirm a nonmoving state within a deadline."""
        deadline = time.monotonic() + self.stop_timeout_s
        self.driver.stop()
        while True:
            status = self.driver.get_status()
            if time.monotonic() >= deadline:
                raise MotionTimeout("STOP verification timed out; stopping is uncertain.")
            if not status.is_moving:
                return status
            self._pause_event.wait(min(self.poll_interval_s, max(0.0, deadline - time.monotonic())))

    def _cleanup_after_error(self, original: BaseException) -> None:
        """Preserve the original error and explicitly attach uncertain STOP cleanup."""
        self.request_stop()
        try:
            self._stop_and_verify()
        except BaseException as cleanup:
            detail = f"STOP/cleanup uncertain: {type(cleanup).__name__}: {cleanup}"
            original.args = (f"{original}\n{detail}",)
            setattr(original, "stop_cleanup_error", cleanup)

    def stop(self) -> MotorStatus:
        """Latch STOP, send it on the owner thread, and verify motion has stopped."""
        self.request_stop()
        with self._operation():
            return self._stop_and_verify()

    def disconnect(self) -> bool:
        """Close the driver; return True if a faulted inspection release is unverified.

        Motion-capable sessions still require confirmed standstill. A read-only
        inspection session that has lost communication may release its port
        without pretending that STOP or a fresh position was verified.
        """
        self.request_stop()
        with self._operation():
            if not self.driver.is_connected:
                return False
            if self.query_only:
                uncertain = self.driver.communication_uncertain
                self.driver.close()
                return uncertain
            if self.driver.can_release_inspection_session:
                self.driver.close()
                return True
            try:
                status = self.driver.get_status()
            except Exception:
                if self.driver.can_release_inspection_session:
                    self.driver.close()
                    return True
                self._stop_and_verify()
            else:
                if status.is_moving or self.driver.motion_enabled:
                    self._stop_and_verify()
            self.driver.close()
            return self.driver.communication_uncertain

    def release_after_manual_verification(self) -> None:
        """Release a failed physical connection after an external standstill check.

        The driver enforces communication-loss and attempted-STOP prerequisites.
        No further serial query or motion command is issued here.
        """
        self.request_stop()
        with self._operation():
            self.driver.release_after_manual_verification()

    def _checked_status(self, *, require_ready: bool = False, outside_limits_ok: bool = False) -> MotorStatus:
        """Reject faults, unknown mm coordinates, or travel outside the reviewed range.

        ``outside_limits_ok`` accepts a readback anywhere in the hard travel: only
        for the start of a move, and during a move that started outside the limits.
        """
        status = self.driver.get_status()
        if status.error_code:
            raise MotorError(f"Controller error {status.error_code:#x}, state {status.state_code}: {status.state}.")
        if status.is_ready and status.is_moving:
            raise MotorError("Controller returned contradictory READY and MOVING status.")
        if status.position_mm is None:
            raise MotorSafetyError("Mechanical millimetre units have not been verified.")
        position = finite(status.position_mm, "Position readback (mm)")
        assert self.limits is not None
        if outside_limits_ok:
            self.driver.validate_readback(position)
        else:
            self.limits.validate_position(position)
        if require_ready and (not status.is_ready or status.is_moving):
            raise MotorSafetyError(f"Motor is not READY (state {status.state_code}: {status.state}).")
        return status

    def _timing(self, timeout_s: float, settle_s: float | None) -> tuple[float, float]:
        """Validate per-position total timeout and stable settling time in s.

        ``None`` means the lab-wide ``lab_settings.MOTOR_SETTLE_S``, read now.
        """
        timeout = self._positive(timeout_s, "Motion timeout (s)")
        if settle_s is None:
            settle_s = lab_settings.MOTOR_SETTLE_S
        settle = finite(settle_s, "Settling time (s)")
        if settle < 0:
            raise MotorSafetyError("Settling time must not be negative.")
        return timeout, settle

    def _wait(self, deadline: float, cancel_event: threading.Event | None) -> None:
        """Sleep with bounded cancellation latency rather than busy-polling."""
        self._check_cancel(cancel_event)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MotionTimeout("Motion/settling timed out.")
        self._stop_event.wait(min(self.poll_interval_s, remaining))

    def _check_motion_deadline(self, deadline: float, cancel_event: threading.Event | None) -> None:
        """Refuse cancellation or an expired deadline before any motion dispatch."""
        self._check_cancel(cancel_event)
        if time.monotonic() >= deadline:
            raise MotionTimeout("Motion/settling timed out before motion dispatch.")

    def _move(
        self,
        target_mm: float,
        timeout_s: float,
        settle_s: float,
        cancel_event: threading.Event | None,
        on_status: Callable[[MotorStatus], None] | None,
        *, deadline: float | None = None, initial: MotorStatus | None = None,
    ) -> MotorStatus:
        """Run one target and confirm arrival with two agreeing READY readbacks in mm.

        ``last_move_timing`` records this move's timeline in ``perf_counter_ns``
        (start, PA dispatched, first not-moving reading, arrival confirmed,
        settled) and the number of status polls after dispatch. It only reads
        the clock; it never changes how the move is commanded or confirmed.
        """
        timing: dict = {"target_mm": float(target_mm), "started_ns": _diagnostic_ns(), "status_polls": 0}
        self.last_move_timing = timing
        if deadline is None:
            deadline = time.monotonic() + timeout_s
        self._check_motion_deadline(deadline, cancel_event)
        if initial is None:
            initial = self._checked_status(require_ready=True, outside_limits_ok=True)
        assert self.limits is not None and initial.position_mm is not None
        self.driver.validate_move(initial.position_mm, target_mm)
        # Targets are always inside the limits, so a move from outside only leads back
        # in. A start on a limit counts as outside: encoder noise may cross it.
        low = self.limits.min_position_mm + READBACK_TOLERANCE_MM
        high = self.limits.max_position_mm - READBACK_TOLERANCE_MM
        started_outside = not low < initial.position_mm < high
        # Check once more immediately before dispatch so queued STOP is not lost.
        self._check_motion_deadline(deadline, cancel_event)
        with self.driver.motion_guard(lambda: self._check_motion_deadline(deadline, cancel_event)):
            self.driver.move_to(target_mm)
        timing["dispatched_ns"] = _diagnostic_ns()
        arrival_positions: list[float] = []
        confirmed_position: float | None = None
        settled_since: float | None = None
        while True:
            self._check_cancel(cancel_event)
            status = self._checked_status(outside_limits_ok=started_outside)
            if started_outside and low < status.position_mm < high:
                started_outside = False  # Back inside: the limits are watched as usual.
            timing["status_polls"] += 1
            now = time.monotonic()
            if now >= deadline:
                raise MotionTimeout("Motion/settling timed out.")
            if not status.is_moving and "first_stopped_ns" not in timing:
                timing["first_stopped_ns"] = _diagnostic_ns()
            if status.is_moving:
                if arrival_positions:
                    raise MotorError("Motor resumed motion after reporting READY.")
            else:
                if not status.is_ready:
                    raise MotorError(f"Motor stopped without READY (state {status.state_code}: {status.state}).")
                assert status.position_mm is not None
                position = status.position_mm
                tolerance = self.position_tolerance_mm
                at_target = abs(position - target_mm) <= tolerance
                if settled_since is None:
                    agrees = at_target and any(
                        abs(previous - target_mm) <= tolerance and abs(previous - position) <= tolerance
                        for previous in arrival_positions
                    )
                    arrival_positions.append(position)
                    if not agrees:
                        if len(arrival_positions) == 3:
                            raise MotorError(f"Arrival at {target_mm:g} mm could not be confirmed by two agreeing "
                                             f"READY readings. Readbacks (mm): {arrival_positions}.")
                        self._wait(deadline, cancel_event)
                        continue
                    confirmed_position = position
                    settled_since = now
                    timing["confirmed_ns"] = _diagnostic_ns()
                else:
                    assert confirmed_position is not None
                    if not at_target or abs(position - confirmed_position) > tolerance:
                        raise MotorError(f"Position changed while settling at {target_mm:g} mm: {position:g} mm.")
            if on_status is not None:
                on_status(status)
            self._check_motion_deadline(deadline, cancel_event)
            if settled_since is not None and now - settled_since >= settle_s:
                timing["settled_ns"] = _diagnostic_ns()
                return status
            self._wait(deadline, cancel_event)

    def move_to(
        self,
        target_mm: float,
        *,
        timeout_s: float = 30.0,
        settle_s: float | None = None,
        cancel_event: threading.Event | None = None,
        on_status: Callable[[MotorStatus], None] | None = None,
    ) -> MotorStatus:
        """Move to mechanical mm and settle; timeout includes motion and settling.

        The progress callback runs on the owning worker, never an extra thread.
        Abort, fault, timeout, or callback failure causes best-effort STOP and
        remains an exception; uncertain cleanup is attached to that exception.
        """
        with self._operation():
            timeout, settle = self._timing(timeout_s, settle_s)
            # A refused target is a plain refusal: no motion, no STOP, no latch.
            target = self.driver.validate_target(target_mm)
            try:
                return self._move(target, timeout, settle, cancel_event, on_status)
            except BaseException as error:
                self._cleanup_after_error(error)
                raise

    def move_relative(
        self,
        delta_mm: float,
        *,
        timeout_s: float = 30.0,
        settle_s: float | None = None,
        cancel_event: threading.Event | None = None,
        on_status: Callable[[MotorStatus], None] | None = None,
    ) -> MotorStatus:
        """Compute a fresh absolute mm target and enforce the same motion safeguards."""
        delta = finite(delta_mm, "Relative displacement (mm)")
        with self._operation():
            timeout, settle = self._timing(timeout_s, settle_s)
            if not self.motion_enabled or self.limits is None:
                raise MotorSafetyError("Motion is locked; a reviewed safety profile is required.")
            refused = False
            try:
                deadline = time.monotonic() + timeout
                self._check_motion_deadline(deadline, cancel_event)
                current = self._checked_status(require_ready=True, outside_limits_ok=True)
                assert current.position_mm is not None
                try:
                    target = self.driver.validate_target(current.position_mm + delta)
                except MotorSafetyError:
                    refused = True  # Nothing was commanded: no STOP, no latch.
                    raise
                return self._move(target, timeout, settle, cancel_event, on_status, deadline=deadline, initial=current)
            except BaseException as error:
                if not refused:
                    self._cleanup_after_error(error)
                raise

    def scan(
        self,
        positions_mm: Iterable[float],
        measure: Callable[[MotorStatus], T],
        *,
        timeout_s: float = 30.0,
        settle_s: float | None = None,
        cancel_event: threading.Event | None = None,
        on_status: Callable[[MotorStatus], None] | None = None,
    ) -> list[ScanPoint[T]]:
        """Prevalidate an entire mm path, then move/settle/measure in that order.

        Timeout applies to each position including settling. Measurement results
        are returned unchanged with their readbacks; no camera or data processing
        is performed here. On failure, ``error.partial_results`` retains completed
        callback results; saving external data remains the callback owner's
        responsibility. Callbacks must honor their own
        bounded waits/cancellation; a Python callback cannot be forcibly stopped.
        """
        with self._operation():
            timeout, settle = self._timing(timeout_s, settle_s)
            if not callable(measure):
                raise TypeError("measure must be callable.")
            targets = [self.driver.validate_target(value) for value in positions_mm]
            if not targets:
                return []
            results: list[ScanPoint[T]] = []
            try:
                self._check_cancel(cancel_event)
                initial = self._checked_status(require_ready=True, outside_limits_ok=True)
                assert self.limits is not None and initial.position_mm is not None
                current = initial.position_mm
                for target in targets:
                    self.driver.validate_move(current, target)
                    current = target
                previous = initial
                for target in targets:
                    deadline = time.monotonic() + timeout
                    # The previous arrival (or the scan's initial READY check) is the
                    # starting point; the driver still reads a fresh TS/TP before PA.
                    status = self._move(target, timeout, settle, cancel_event, on_status,
                                        deadline=deadline, initial=previous)
                    self._check_motion_deadline(deadline, cancel_event)
                    measurement = measure(status)
                    results.append(ScanPoint(status, measurement))
                    previous = status
                    self._check_cancel(cancel_event)
                return results
            except BaseException as error:
                setattr(error, "partial_results", tuple(results))
                self._cleanup_after_error(error)
                raise
