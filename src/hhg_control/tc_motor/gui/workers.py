"""Serialized motor sequencing outside the Qt GUI thread.

The only cross-thread sequencer call is ``request_stop``, whose contract is to
set a threading event without controller I/O. No queued motion survives STOP.
"""

from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Condition, Event
from typing import Callable

from PyQt6.QtCore import QThread, pyqtSignal

from hhg_control.tc_motor.drivers.base import MotorError, MotorLimits, MotorSafetyError
from hhg_control.tc_motor.drivers.labview_inspection import LABVIEW_INSPECTION, LabviewInspectionMotor
from hhg_control.tc_motor.scan_test import (
    ENDURANCE, MOCK_FAULTS, MOTION_TESTS, RECOVERY_CHECK, TRANSPORT_COMPARE, run_motor_test,
)
from hhg_control.tc_motor.sequencer import MotionAborted


@dataclass(frozen=True)
class ConnectionSettings:
    """Explicit connection selection; mock limits never become physical limits."""

    mode: str = "Mock"
    resource: str = ""
    axis: int = 1
    profile_path: str = ""
    transport: str = "visa"


@dataclass(frozen=True)
class ConnectionState:
    """Worker-owned connection state copied to the main thread."""

    connected: bool
    motion_enabled: bool
    has_session: bool
    limits: MotorLimits | None
    communication_uncertain: bool = False
    polling_paused: bool = False


def create_sequencer(settings: ConnectionSettings):
    """Build an unconnected sequencer in the worker; physical imports are lazy."""
    from hhg_control.tc_motor.sequencer import MotorSequencer

    if settings.mode == "Mock":
        from hhg_control.tc_motor.drivers.mock import MockMotor

        # This envelope exists only for the synthetic demonstration.
        limits = MotorLimits(0, 10, 1, 2, 2)
        return MotorSequencer(MockMotor(limits))
    if settings.mode != "Physical":
        raise ValueError("Unknown motor mode.")
    if not settings.resource.strip():
        raise ValueError("Enter the COM port before connecting.")
    from hhg_control.tc_motor.drivers.smc100 import SMC100Motor, SafetyProfile
    from hhg_control.tc_motor.lab_settings import load_lab_profile

    # Every physical connection uses the reviewed lab safety profile by default;
    # an explicit profile path (tests, other setups) may replace it, never remove it.
    profile = (
        SafetyProfile.from_json(settings.profile_path)
        if settings.profile_path.strip()
        else load_lab_profile()
    )
    return MotorSequencer(
        SMC100Motor(settings.resource.strip(), axis=settings.axis, profile=profile,
                    transport="visa" if settings.transport == LABVIEW_INSPECTION else settings.transport)
    )


class MotorWorker(QThread):
    """Own a sequencer on one persistent thread with at most one accepted action.

    STOP cancels an accepted, unstarted move, latches cancellation during active
    motion, and requests a verified controlled stop. Disconnect/close waits for
    the sequencer's safe-cleanup success. No thread is forcibly terminated.
    """

    status_ready = pyqtSignal(object)
    info_ready = pyqtSignal(object)
    connection_changed = pyqtSignal(object)
    busy_changed = pyqtSignal(bool)
    stop_latched = pyqtSignal(bool)
    activity = pyqtSignal(str)
    error = pyqtSignal(str)
    cleanup_done = pyqtSignal(bool, str)

    def __init__(self, factory: Callable = create_sequencer, parent=None):
        """Start with no driver/session; constructing the worker performs no I/O."""
        super().__init__(parent)
        self._factory = factory
        self._condition = Condition()
        self._cancel = Event()
        self._test_cancel = Event()
        self._test_kind = None
        self._sequencer = None
        self._connection_settings = None
        self._pending = None
        self._pending_stop = False
        self._pending_disconnect = False
        self._shutdown_on_disconnect = False
        self._busy = False
        self._active_operation = None
        self._stop_generation = 0
        self._poll_faulted = False
        self._logged_inspection_recovery = None
        self._logged_reply_recoveries = 0

    def _log_reply_recoveries(self) -> None:
        """Report each in-session bad-reply re-ask once, with the raw rejected bytes."""
        driver = getattr(self._sequencer, "driver", None)
        entries = list(getattr(driver, "reply_recoveries", None) or [])
        total = getattr(driver, "reply_recovery_count", 0)
        new = total - self._logged_reply_recoveries
        if new <= 0:
            self._logged_reply_recoveries = total
            return
        self._logged_reply_recoveries = total
        for entry in [e for e in entries if e.get("recovered")][-new:]:
            raw = "; ".join(item.get("wire", {}).get("rx_hex", "") or "<none>" for item in entry["rejected"])
            self.activity.emit(f"Bad {entry['command']} reply re-asked and recovered "
                               f"({len(entry['rejected'])} rejected; RX hex {raw}).")

    @property
    def is_busy(self) -> bool:
        """Return the latest reservation rather than relying on queued Qt signals."""
        with self._condition:
            return self._busy

    @property
    def is_stop_latched(self) -> bool:
        """Read the cancellation latch without performing controller I/O."""
        return self._cancel.is_set()

    @property
    def test_kind(self) -> str | None:
        """Return the pending or active acceptance test for the STOP control."""
        with self._condition:
            return self._test_kind

    def _test_slot_available(self) -> bool:
        """Check for an idle worker or a lone background poll under the condition lock."""
        if self._pending_stop or self._pending_disconnect:
            return False
        if self._pending is not None:
            return self._active_operation is None and self._pending[0] == "snapshot"
        return not self._busy or self._active_operation == "snapshot"

    @property
    def can_submit_test(self) -> bool:
        """Keep the test controls available during a background status poll."""
        with self._condition:
            return self._test_slot_available()

    AFTER_POLL_OPERATIONS = frozenset({
        "run_motor_test", "acknowledge_stop", "save_setup_report",
        "move_to", "move_relative", "release_after_manual_verification",
    })

    def submit(self, operation: str, *args) -> bool:
        """Allow an explicit test or cached inspection export to follow a background poll."""
        with self._condition:
            report_after_poll = (
                operation == "save_setup_report" and self._active_operation == "snapshot"
                and self._sequencer is not None and self._sequencer.query_only
                and not self._pending_disconnect and not self._pending_stop
            )
            if operation in self.AFTER_POLL_OPERATIONS:
                # Like tests, these may follow (or replace) a lone background poll,
                # so the GUI buttons do not blink with every 0.5 s status read.
                if not self._test_slot_available():
                    return False
            elif self._pending is not None or (self._busy and not report_after_poll):
                return False
            if operation == "snapshot" and self._poll_faulted:
                return False
            if operation in {"move_to", "move_relative"} and self._cancel.is_set():
                return False
            if operation == "run_motor_test":
                if args[0] in MOTION_TESTS and self._cancel.is_set():
                    return False
                self._test_cancel.clear()
                self._test_kind = args[0]
            self._pending = (operation, args)
            self._busy = True
            self._condition.notify()
        self.busy_changed.emit(True)
        return True

    def request_stop(self) -> None:
        """Latch immediate cancellation without performing hardware I/O here."""
        with self._condition:
            self._test_cancel.set()
            profiled_test_session = (
                self._connection_settings is not None and self._connection_settings.transport == LABVIEW_INSPECTION
                and self._sequencer is not None and not self._sequencer.query_only
            )
            if self._test_kind is not None and self._test_kind not in MOTION_TESTS and not profiled_test_session:
                return
            self._stop_generation += 1
            self._cancel.set()
            if self._sequencer is not None:
                self._sequencer.request_stop()
            if self._pending is not None and self._pending[0] in {
                "move_to", "move_relative", "acknowledge_stop", "run_motor_test"
            }:
                if self._pending[0] == "run_motor_test":
                    self._test_kind = None
                self._pending = None
            self._pending_stop = True
            self._busy = True
            self._condition.notify()
        self.stop_latched.emit(True)
        self.busy_changed.emit(True)

    def request_disconnect(self, *, close_window: bool = False) -> None:
        """Atomically latch cancellation and queue disconnect as the next action.

        Publishing STOP before the disconnect flag creates a race where the
        worker can dispatch a separate ST first, including in inspection mode.
        """
        with self._condition:
            self._stop_generation += 1
            self._cancel.set()
            self._test_cancel.set()
            if self._sequencer is not None:
                self._sequencer.request_stop()
            if self._pending is not None and self._pending[0] == "run_motor_test":
                self._test_kind = None
            self._pending = None
            self._pending_stop = False
            self._pending_disconnect = True
            self._shutdown_on_disconnect = close_window
            self._busy = True
            self._condition.notify()
        self.stop_latched.emit(True)
        self.busy_changed.emit(True)

    def _publish_connection(self) -> None:
        """Copy sequencer state; this method executes exclusively in the worker."""
        seq = self._sequencer
        if seq is not None and seq.stop_requested:
            self._cancel.set()
            self.stop_latched.emit(True)
        self.connection_changed.emit(ConnectionState(
            connected=bool(seq is not None and seq.is_connected),
            motion_enabled=bool(seq is not None and seq.motion_enabled),
            has_session=seq is not None,
            limits=seq.limits if seq is not None else None,
            communication_uncertain=bool(seq is not None and seq.communication_uncertain),
            polling_paused=self._poll_faulted,
        ))

    def _execute(self, operation: str, args: tuple) -> bool:
        """Perform one serialized operation; True means safe thread shutdown."""
        self.activity.emit(operation.replace("_", " ").capitalize())
        if operation == "connect":
            if self._sequencer is not None:
                raise RuntimeError("Disconnect the existing session before connecting another.")
            if args[0].mode == "Physical":
                self.activity.emit("Serial transport: " + args[0].transport)
            seq = self._factory(args[0])
            self._connection_settings = args[0]
            self._logged_inspection_recovery = None
            self._logged_reply_recoveries = 0
            with self._condition:
                self._sequencer = seq
                if self._cancel.is_set() and (not seq.query_only or self._pending_disconnect or self._pending_stop):
                    seq.request_stop()
            self.info_ready.emit(seq.connect())
            self.status_ready.emit(seq.snapshot())
            self._poll_faulted = False
            if args[0].mode == "Physical":
                settings = getattr(seq, "inspection_settings", {})
                if settings:
                    self.activity.emit("Inspected native controller settings: " + repr(settings))
                stale = getattr(seq.driver, "stale_command_error_at_connect", None)
                if stale:
                    self.activity.emit(f"Inspected native controller settings: cleared an earlier command error "
                                       f"code {stale!r} left by a previous program or session (not a stage fault).")
        elif operation == "disconnect":
            released_unverified = False
            message = "Stopped and disconnected."
            if self._sequencer is not None:
                if self._sequencer.query_only:
                    message = "Inspection port disconnected."
                released_unverified = self._sequencer.disconnect()
                self._sequencer = None
                self._connection_settings = None
            self._poll_faulted = False
            self._publish_connection()
            self.cleanup_done.emit(True, (
                "Inspection port released after serial fault; current standstill was not reconfirmed."
                if released_unverified else message
            ))
            return self._shutdown_on_disconnect
        elif operation == "release_after_manual_verification":
            if self._sequencer is None:
                raise MotorError("No motor session is open for manual release.")
            self._sequencer.release_after_manual_verification()
            self._sequencer = None
            self._connection_settings = None
            self._poll_faulted = False
            self._publish_connection()
            self.cleanup_done.emit(True, "COM port released after your physical standstill confirmation; "
                                   "software STOP remains unverified.")
        elif operation == "stop":
            if self._sequencer is not None and self._sequencer.is_connected:
                self.status_ready.emit(self._sequencer.stop())
            self.activity.emit("STOP latched. Resume explicitly before another move.")
        elif operation == "acknowledge_stop":
            if self._sequencer is None:
                raise RuntimeError("Connect before resuming motion.")
            # A concurrent STOP must win over an in-progress acknowledgement.
            with self._condition:
                generation = self._stop_generation
            self._sequencer.acknowledge_stop()
            with self._condition:
                if generation == self._stop_generation:
                    self._cancel.clear()
                else:
                    self._sequencer.request_stop()
            self.stop_latched.emit(self._cancel.is_set())
            self.activity.emit("STOP remains latched." if self._cancel.is_set() else
                               "STOP acknowledged; a new move may be requested.")
        elif operation == "snapshot":
            self.status_ready.emit(self._sequencer.snapshot())
        elif operation == "save_setup_report":
            from hhg_control.tc_motor.reporting import save_setup_report

            if self._sequencer is None:
                raise RuntimeError("Connect before saving a setup report.")
            profile_path = self._connection_settings.profile_path
            if profile_path and Path(args[0]).resolve() == Path(profile_path).resolve():
                raise ValueError("Choose a report filename separate from the active safety profile.")
            report = self._sequencer.setup_report()
            report["connection_request"] = asdict(self._connection_settings)
            save_setup_report(report, args[0])
            self.activity.emit("Setup report saved: " + str(args[0]))
        elif operation == "run_motor_test":
            kind, path, seconds, poll_s, cycles, timeout_s, settle_s, *extra = args
            options = extra[0] if extra else None
            settings = self._connection_settings
            seq = self._sequencer
            live_ready = bool(seq is not None and settings is not None and settings.transport == LABVIEW_INSPECTION
                              and seq.is_connected and not self._poll_faulted and not seq.communication_uncertain)
            if kind == RECOVERY_CHECK:
                test_seq = seq if live_ready else None
            elif kind == MOCK_FAULTS:
                test_seq = None
            elif kind == TRANSPORT_COMPARE:
                # Opens its own short inspection-only sessions on each transport.
                if seq is not None:
                    raise MotorSafetyError("Disconnect first: the transport comparison opens its own sessions.")
                test_seq = None
            else:
                test_seq = seq
            if kind not in (MOCK_FAULTS, RECOVERY_CHECK, TRANSPORT_COMPARE):
                if seq is None or settings.transport != LABVIEW_INSPECTION or not seq.is_connected:
                    raise MotorSafetyError("Connect in TC motor test mode first.")
                if self._poll_faulted or seq.communication_uncertain:
                    raise MotorSafetyError("The latest status poll failed. Resolve the fault before starting a test.")
                if kind in MOTION_TESTS and (seq.query_only or not seq.motion_enabled):
                    raise MotorSafetyError("Connect in test mode with the reviewed motion profile.")
            if settings and settings.profile_path and Path(path).resolve() == Path(settings.profile_path).resolve():
                raise ValueError("Choose a test report filename separate from the active safety profile.")
            Path(path).parent.mkdir(exist_ok=True)
            self.activity.emit(f"Motor test report: {path}")
            try:
                run_motor_test(test_seq, kind, seconds=seconds,
                               poll_s=poll_s, cycles=cycles, timeout_s=timeout_s, settle_s=settle_s,
                               cancel=self._test_cancel, path=path, progress=self.activity.emit,
                               on_position=self.status_ready.emit, options=options)
            except MotionAborted as error:
                if getattr(error, "stop_cleanup_error", None):
                    raise
                self.activity.emit("Motor test stopped.")
            else:
                self.activity.emit("Motor test passed.")
        elif operation in {"move_to", "move_relative"}:
            if self._connection_settings.transport == LABVIEW_INSPECTION:
                raise MotorSafetyError("Use the supervised test controls for motion in test mode.")
            if self._cancel.is_set():
                raise RuntimeError("Move cancelled before execution; STOP is latched.")
            value, timeout_s, settle_s = args
            method = getattr(self._sequencer, operation)
            self.status_ready.emit(method(
                value,
                timeout_s=timeout_s,
                settle_s=settle_s,
                cancel_event=self._cancel,
                on_status=self.status_ready.emit,
            ))
            self.activity.emit("Move complete; motor is stationary.")
        else:
            raise ValueError(f"Unknown operation: {operation}")
        if self._sequencer is not None:
            recovery = getattr(self._sequencer.driver, "recovered_exchange", None)
            if recovery is not None and recovery is not self._logged_inspection_recovery:
                self._logged_inspection_recovery = recovery
                self.activity.emit("Inspection recovered on a fresh session: " + recovery["error"])
            self._log_reply_recoveries()
        self._publish_connection()
        return False

    def run(self) -> None:
        """Process serialized work until an explicitly requested safe shutdown."""
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._pending_disconnect or
                                         self._pending_stop or self._pending is not None)
                if self._pending_disconnect:
                    self._pending_disconnect = False
                    self._pending_stop = False
                    item = ("disconnect", ())
                elif self._pending_stop:
                    self._pending_stop = False
                    item = ("stop", ())
                else:
                    item = self._pending
                    self._pending = None
                operation, args = item
                self._active_operation = operation
            should_exit = False
            try:
                should_exit = self._execute(operation, args)
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"
                if operation == "snapshot":
                    self._poll_faulted = True
                if operation == "run_motor_test" and (args[0] == ENDURANCE or (
                        args[0] == RECOVERY_CHECK and self._sequencer is not None
                        and self._sequencer.communication_uncertain)):
                    self._poll_faulted = True
                if operation == "connect" and self._sequencer is not None and not self._sequencer.is_connected:
                    self._sequencer = None
                    self._connection_settings = None
                self.error.emit(message)
                if operation == "disconnect":
                    self._shutdown_on_disconnect = False
                    prefix = ("Inspection port close failed: " if self._sequencer is not None
                              and self._sequencer.query_only else "Disconnect/stop unconfirmed: ")
                    self.cleanup_done.emit(False, prefix + message)
                self._publish_connection()
            finally:
                with self._condition:
                    self._active_operation = None
                    if operation == "run_motor_test":
                        self._test_kind = None
                    self._busy = bool(self._pending_disconnect or self._pending_stop or
                                      self._pending is not None)
                    busy = self._busy
                self.busy_changed.emit(busy)
            if should_exit:
                return
