"""Conservative SMC100CC/LTA-HS adapter, based on Newport EDH0206En2054.

Only PA (absolute move) and addressed ST (controlled stop) change motion.
Connection never resets, homes, enables, zeroes, or programs the controller.
The one exception is ``temporary_velocity``: an explicitly requested, slower
working velocity (VA, not saved to controller memory) that is restored and
verified afterwards.
Native units are not called mm until a reviewed calibration profile matches.
"""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
from math import isclose
from pathlib import Path
import re
from threading import RLock
import time

from .base import BaseMotor, MotorError, MotorInfo, MotorLimits, MotorSafetyError, MotorStatus, finite
from .serial_framing import FramedSerialTransport


# PyVISA ResourceManager instances can share a backend session. Keep one manager
# per backend for this process; disconnect closes only this motor's serial handle.
# Lab hard travel limit for this LTA-HS installation (mm). No profile, scan or
# script may target outside it: the driven stage's mechanical end lies beyond
# 40 mm, and on 2026-11-30 a move toward ~49.5 mm jammed the actuator there.
HARD_TRAVEL_MM = (0.0, 40.0)

_VISA_MANAGERS: dict[str, object] = {}
_MANAGER_LOCK = RLock()


def _new_telemetry() -> dict:
    """Counters for serial transactions, rejected replies, re-asks and timing."""
    return {"queries": 0, "query_s": 0.0, "rejected_replies": 0, "reask_attempts": 0,
            "unrecovered_queries": 0, "by_command": {}, "writes": {}, "moves": 0,
            "move_dispatch_s": 0.0, "settings_checks": 0, "settings_checks_skipped": 0}


def telemetry_snapshot(telemetry: dict) -> dict:
    """Deep copy of a telemetry dict (counts and seconds)."""
    return {key: ({k: (dict(v) if isinstance(v, dict) else v) for k, v in value.items()}
                  if isinstance(value, dict) else value) for key, value in telemetry.items()}


def telemetry_delta(after: dict, before: dict) -> dict:
    """after - before for every numeric counter, recursively."""
    out = {}
    for key, value in after.items():
        old = before.get(key, 0 if not isinstance(value, dict) else {})
        out[key] = telemetry_delta(value, old) if isinstance(value, dict) else value - old
    return out


def _is_finite_number(body: str) -> bool:
    """Accept only a finite decimal reply body; anything else is re-asked."""
    try:
        value = float(body)
    except ValueError:
        return False
    return value == value and value not in (float("inf"), float("-inf"))


@dataclass(frozen=True)
class SafetyProfile:
    """Human-reviewed physical setup, in the controller's existing mm coordinates.

    The encoder increment must come from this actuator's calibration/control
    report, not a nominal catalog value. Clearance is a reviewed allowance for
    stopping/rounding outside target bounds, not a software guarantee of safety.
    """

    limits: MotorLimits
    expected_controller_version: str
    expected_stage_reference: str
    expected_encoder_increment_mm: float
    stop_clearance_mm: float
    units_confirmed_mm: bool
    controller_confirmed_cc: bool
    mounting_clearance_checked: bool

    def __post_init__(self) -> None:
        """Reject incomplete reviews, unsupported actuators, and invalid scaling."""
        if not isinstance(self.limits, MotorLimits):
            raise MotorSafetyError("A reviewed MotorLimits envelope is required.")
        for name in ("units_confirmed_mm", "controller_confirmed_cc", "mounting_clearance_checked"):
            if getattr(self, name) is not True:
                raise MotorSafetyError(f"Physical motion requires {name}=true after review.")
        if not isinstance(self.expected_controller_version, str) or not self.expected_controller_version.strip():
            raise MotorSafetyError("Exact inspected controller version is required.")
        if self.expected_stage_reference != "LTA-HS":
            raise MotorSafetyError("This driver supports the reviewed LTA-HS only.")
        for name in ("expected_encoder_increment_mm", "stop_clearance_mm"):
            value = finite(getattr(self, name), name)
            if value <= 0:
                raise MotorSafetyError(f"{name} must be positive.")
            object.__setattr__(self, name, value)
        if self.expected_encoder_increment_mm > self.stop_clearance_mm:
            raise MotorSafetyError("Clearance must exceed an encoder increment.")
        low, high = HARD_TRAVEL_MM
        if self.limits.min_position_mm < low or self.limits.max_position_mm > high:
            raise MotorSafetyError(f"Profile limits must stay inside the hard travel limit {low:g}–{high:g} mm.")

    @classmethod
    def from_json(cls, path: str | Path) -> "SafetyProfile":
        """Load an explicit schema-1 profile; reject missing/unknown fields."""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.pop("schema_version", None) != 1:
                raise ValueError("Expected schema_version 1.")
            data["limits"] = MotorLimits(**data["limits"])
            return cls(**data)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise MotorSafetyError(f"Invalid physical safety profile: {exc}") from exc


class VisaSerialTransport(FramedSerialTransport):
    """Lazy PyVISA serial session: 57600 baud, 8N1, no flow control, CRLF.

    A resource is opened only by ``open``. No discovery or auto-reconnection.
    The default backend uses the existing system VISA installation (NI-VISA
    when installed); ``@py`` can be selected explicitly by Python callers.
    """

    FLUSH_ON_OPEN = True

    def __init__(self, resource: str, *, backend: str = "", timeout_ms: int = 300):
        """Remember an explicit COM/ASRL resource and bounded I/O timeout in ms."""
        super().__init__(resource, timeout_ms=timeout_ms)
        self.backend = backend
        self._manager = None

    def open(self) -> None:
        """Open and configure only the host serial port; discard stale input bytes."""
        try:
            import pyvisa
            from pyvisa import constants
        except ImportError as exc:
            raise MotorError(
                'PyVISA is missing from the GUI Python environment. Double-click '
                'src\\hhg_control\\tc_motor\\setup_physical_mode.vbs, then restart the GUI. '
                'Setup installs the Python dependency and checks the system VISA runtime without opening a port.'
            ) from exc
        try:
            with _MANAGER_LOCK:
                if self.backend not in _VISA_MANAGERS:
                    try:
                        _VISA_MANAGERS[self.backend] = pyvisa.ResourceManager(self.backend)
                    except Exception as exc:
                        raise MotorError(
                            'PyVISA is installed, but the VISA runtime could not be loaded. '
                            'Install or repair the system VISA runtime (normally NI-VISA), then restart the GUI. '
                            f'Backend error: {exc}'
                        ) from exc
                self._manager = _VISA_MANAGERS[self.backend]
            self._session = self._manager.open_resource(
                self.resource, access_mode=constants.AccessModes.exclusive_lock,
                open_timeout=self.timeout_ms,
            )
            self._configure_port(constants)
            receive_method = self._configure_receive(constants)
            self._session.write_termination = "\r\n"
            self._session.encoding = "ascii"
            self._expected_host = {"baud_rate": 57600, "data_bits": 8, "parity": 0,
                                   "stop_bits": 10, "flow_control": 0}
            if self._host_settings() != self._expected_host:
                raise MotorError("VISA did not apply the requested serial settings.")
            if self.FLUSH_ON_OPEN:
                self._session.flush(constants.BufferOperation.discard_read_buffer)
            self.session_details = {
                "transport": "visa", "query_gap_s": self.QUERY_GAP_S,
                "host_settings_source": "VISA serial attributes",
                "resource": self.resource,
                "driver_file": str(Path(__file__).resolve()),
                "pyvisa_version": getattr(pyvisa, "__version__", "unknown"),
                "visa_library": str(getattr(self._manager, "visalib", "unknown")),
                "receive_method": receive_method,
                "timeout_ms": self.timeout_ms,
                "baud_rate": self._session.baud_rate,
                "data_bits": self._session.data_bits,
                "parity": int(self._session.parity),
                "stop_bits": int(self._session.stop_bits),
                "flow_control": int(self._session.flow_control),
            }
        except Exception:
            self.close()
            raise

    def _configure_port(self, constants) -> None:
        """Configure the host serial port for the standard VISA transport."""
        self._session.timeout = self.timeout_ms
        self._session.baud_rate = 57600
        self._session.data_bits = 8
        self._session.parity = constants.Parity.none
        self._session.stop_bits = constants.StopBits.one
        # No host flow control: a reply-start framing slip can turn a reply byte into
        # 0x13 (XOFF). With XON/XOFF on, Windows then silently holds every later
        # write, including STOP, until an XON that never comes (seen on 1SR? replies).
        self._session.flow_control = constants.ControlFlow.none

    def _configure_receive(self, constants) -> str:
        """Configure the standard transport's raw serial reads."""
        self._session.xon_char = "\x11"
        self._session.xoff_char = "\x13"
        self._session.discard_null = False
        self._session.read_termination = None
        self._session.end_input = constants.SerialTermination.none
        self._session.end_output = constants.SerialTermination.none
        return "available-byte-count / strict ASCII CRLF"

    def _host_settings(self) -> dict:
        """Read live VISA serial attributes, never controller settings."""
        return {"baud_rate": self._session.baud_rate, "data_bits": self._session.data_bits,
                "parity": int(self._session.parity), "stop_bits": int(self._session.stop_bits),
                "flow_control": int(self._session.flow_control)}

    def _available(self) -> int:
        """Return VISA's serial input-buffer count without a read request."""
        return self._session.bytes_in_buffer

    def _read_count(self, count: int, remaining_ms: int) -> bytes:
        """Perform one VISA read and restore its bounded timeout, without retries."""
        timeout = self._session.timeout
        try:
            self._session.timeout = remaining_ms
            with self._session.ignore_warning(0x3FFF0006):  # Normal full-count status.
                chunk, _ = self._session.visalib.read(self._session.session, count)
            return chunk
        finally:
            self._session.timeout = timeout

    def write(self, command: str) -> None:
        """Write one command with the configured CRLF terminator."""
        count = self._session.write(command)
        self._last_write_at = time.monotonic()
        if count != len((command + "\r\n").encode("ascii")):
            raise MotorError("Incomplete VISA command write; delivery is uncertain.")

    def close(self) -> None:
        """Close only this serial session; never close a shared resource manager."""
        if self._session is not None:
            try:
                self._session.close()
            except Exception as exc:
                raise MotorError(f"VISA port cleanup failed: {exc}") from exc
            self._session = None


class SMC100Motor(BaseMotor):
    """Physical adapter with explicit identity, unit, state, and limit checks.

    ``profile=None`` is inspection-only. A valid profile permits bounded PA
    moves only while READY. Configuration is verified at connect and periodically
    (SETTINGS_RECHECK_MOVES/_S, and after any fault, STOP or VA change) and
    is never rewritten. Any observed fault latches movement off until reconnect.
    """

    READY = {"32", "33", "34", "35"}
    MOVING = {"28", "1E", "1F", "46", "47"}
    # Total tries per read query (1 + re-asks) after a garbled reply.
    QUERY_ATTEMPTS = 4
    RECOVERY_LOG_SIZE = 50
    # Identity (ZX?/VE) and settings (SU..BH, TE) are verified at connect and then
    # re-verified before a move at least every SETTINGS_RECHECK_MOVES moves or
    # SETTINGS_RECHECK_S seconds, and always after a fault, STOP or VA change.
    # The port is opened exclusively, so no other program can change them between.
    SETTINGS_RECHECK_MOVES = 100
    SETTINGS_RECHECK_S = 120.0

    def __init__(self, resource: str, axis: int = 1, profile: SafetyProfile | None = None,
                 *, transport_factory=None, backend: str = "", timeout_ms: int = 300,
                 transport: str = "visa"):
        """Prepare one axis (1–31) without opening hardware; use reviewed mm limits."""
        if isinstance(axis, bool) or not isinstance(axis, int) or not 1 <= axis <= 31:
            raise MotorSafetyError("Axis must be an integer from 1 to 31; broadcasts are forbidden.")
        if profile is not None and not isinstance(profile, SafetyProfile):
            raise MotorSafetyError("profile must be a SafetyProfile or None.")
        super().__init__(profile.limits if profile else None)
        # Validate the serial resource even with an injected offline transport.
        if transport == "visa":
            template = VisaSerialTransport(resource, backend=backend, timeout_ms=timeout_ms)
        elif transport == "serial" and not backend:
            from .direct_serial import DirectSerialTransport
            template = DirectSerialTransport(resource, timeout_ms=timeout_ms)
        else:
            raise MotorSafetyError("Select transport='visa' or 'serial'; VISA backend applies only to VISA.")
        self._transport_factory = transport_factory or (lambda: template)
        self._transport = None
        self.axis = axis
        self.profile = profile
        self._lock = RLock()
        self._fault = ""
        self._stream_uncertain = False
        self._owned_motion = False
        self._preparing_move = False
        self._units_verified = False
        self._last_status_moving = True
        self._stop_attempted = False
        self.inspection_settings: dict[str, float] = {}
        self.reply_recovery_count = 0
        # Seconds spent on rejected attempts and line drains before a re-ask
        # succeeded (diagnostics only; summed over the session).
        self.reply_recovery_s = 0.0
        self.reply_recoveries: list[dict] = []
        self.stale_command_error_at_connect: str | None = None
        self._settings_verified_at: float | None = None
        self._moves_since_verify = 0
        self.telemetry = _new_telemetry()

    @property
    def transport_details(self) -> dict:
        """Copy cached host connection diagnostics, without serial I/O."""
        details = dict(getattr(self._transport, "session_details", {}))
        details["last_serial_exchange"] = dict(getattr(self._transport, "last_exchange", {}))
        details["stale_command_error_at_connect"] = self.stale_command_error_at_connect
        details["telemetry"] = telemetry_snapshot(self.telemetry)
        details["settings_recheck"] = {"every_moves": self.SETTINGS_RECHECK_MOVES,
                                       "every_s": self.SETTINGS_RECHECK_S}
        details["reply_recovery_count"] = self.reply_recovery_count
        details["reply_recovery_s"] = self.reply_recovery_s
        details["reply_recoveries"] = list(self.reply_recoveries)
        return details

    @property
    def communication_uncertain(self) -> bool:
        """Expose a latched serial framing/decoding failure without more I/O."""
        return self._stream_uncertain

    @property
    def can_release_inspection_session(self) -> bool:
        """Allow port release after a fault only if this session never owned motion.

        Inspection-only connect first confirms a stationary controller. A later
        serial failure cannot reconfirm standstill, but closing this read-only
        session does not issue a motor command or change servo holding.
        """
        return (self._is_connected and self.profile is None and self._stream_uncertain
                and not self._owned_motion and not self._last_status_moving)

    def _release_port_unverified(self) -> None:
        """Close only this VISA handle; do not claim a confirmed motor STOP."""
        self._transport.close()
        self._is_connected = False
        self._motion_enabled = False
        self._owned_motion = False
        self._units_verified = False
        self.info = None

    def release_after_manual_verification(self) -> None:
        """Release an uncertain port after an operator verifies standstill/holding.

        This recovery sends no controller command. It is available only after
        a communication fault and an attempted STOP; the operator must confirm
        the physical state outside this driver.
        """
        with self._lock:
            self.require_connected()
            if not self._stream_uncertain or not self._stop_attempted:
                raise MotorSafetyError("Manual release requires communication loss and an attempted STOP.")
            self._release_port_unverified()

    def _fail(self, message: str, *, stream: bool = False) -> None:
        """Latch faults so clearing controller error registers cannot re-enable motion."""
        self._motion_enabled = False
        self._fault = self._fault or message
        self._stream_uncertain |= stream
        self._settings_verified_at = None
        self._units_verified = False
        if self.info is not None:
            self.info = replace(self.info, units_verified=False)

    def _check_preparation(self) -> None:
        """Abort move preparation on a guard failure or STOP before any query."""
        if self._preparing_move:
            self.check_motion_guard()
        if self._preparing_move and self.stop_requested:
            raise MotorSafetyError("STOP requested during motion preparation; no new move is allowed.")

    def _exchange(self, command: str, valid) -> str:
        """Send one read query and return its body, or raise on any malformed reply."""
        response = self._transport.query(f"{self.axis}{command}")
        prefix = f"{self.axis}{command[:2]}"
        if not isinstance(response, str) or not response.startswith(prefix):
            raise ValueError(f"Unexpected reply for {prefix}: {response!r}")
        body = response[len(prefix):].strip()
        if not body or "\r" in body or "\n" in body:
            raise ValueError(f"Malformed reply for {prefix}.")
        if valid is not None and not valid(body):
            raise ValueError(f"Invalid reply body for {prefix}: {body!r}")
        return body

    def _query(self, command: str, valid=None) -> str:
        """Run one read-only query, re-asking after a bad reply once the line is quiet.

        Every SMC100 query here is a read, so asking again cannot move the
        stage. Each rejected reply is kept verbatim in ``reply_recoveries``.
        After ``QUERY_ATTEMPTS`` consecutive bad replies, or if the line never
        goes quiet, the session latches as uncertain exactly as before.
        Transports without ``drain_to_quiet`` keep the original single attempt.
        """
        self._check_preparation()
        if self._stream_uncertain:
            raise MotorError("Serial response stream is uncertain; stop cannot be verified through this session.")
        drain = getattr(self._transport, "drain_to_quiet", None)
        attempts = self.QUERY_ATTEMPTS if drain is not None else 1
        rejected = []
        first_started = time.monotonic()
        for attempt in range(1, attempts + 1):
            try:
                if attempt > 1:
                    self._check_preparation()
                    self.telemetry["reask_attempts"] += 1
                started = time.monotonic()
                try:
                    body = self._exchange(command, valid)
                finally:
                    self._count_query(command, time.monotonic() - started)
            except MotorSafetyError as exc:
                self._fail(str(exc), stream=True)
                raise
            except Exception as exc:
                self.telemetry["rejected_replies"] += 1
                self.telemetry["by_command"][command]["rejected"] += 1
                rejected.append({"command": command, "attempt": attempt, "error": str(exc),
                                 "wire": dict(getattr(self._transport, "last_exchange", {}))})
                if attempt == attempts:
                    self.telemetry["unrecovered_queries"] += 1
                    self._record_recovery(command, rejected, recovered=False,
                                          seconds_lost=time.monotonic() - first_started)
                    self._fail(str(exc), stream=True)
                    raise MotorError(f"SMC100 query {command} failed: {exc}") from exc
                try:
                    rejected[-1]["discarded_hex"] = drain().hex(" ")
                except Exception as drain_error:
                    self._record_recovery(command, rejected, recovered=False,
                                          seconds_lost=time.monotonic() - first_started)
                    self._fail(f"{exc}; resynchronization failed: {drain_error}", stream=True)
                    raise MotorError(f"SMC100 query {command} failed: {exc}; "
                                     f"resynchronization failed: {drain_error}") from exc
                continue
            if rejected:
                # Time before the successful attempt began: rejected attempts plus drains.
                self._record_recovery(command, rejected, recovered=True, seconds_lost=started - first_started)
            return body
        raise AssertionError("unreachable")

    def _count_query(self, command: str, seconds: float) -> None:
        """Count one query attempt and its wall time, overall and per command."""
        t = self.telemetry
        t["queries"] += 1
        t["query_s"] += seconds
        per = t["by_command"].setdefault(command, {"queries": 0, "rejected": 0, "s": 0.0})
        per["queries"] += 1
        per["s"] += seconds

    def _count_write(self, kind: str) -> None:
        """Count a command that has no reply (PA, ST, VA)."""
        self.telemetry["writes"][kind] = self.telemetry["writes"].get(kind, 0) + 1

    def _settings_check_due(self) -> bool:
        """True when identity/settings must be re-verified before the next move."""
        return (self._settings_verified_at is None
                or self._moves_since_verify >= self.SETTINGS_RECHECK_MOVES
                or time.monotonic() - self._settings_verified_at >= self.SETTINGS_RECHECK_S)

    def _mark_settings_verified(self) -> None:
        self._settings_verified_at = time.monotonic()
        self._moves_since_verify = 0

    def _record_recovery(self, command: str, rejected: list, *, recovered: bool,
                         seconds_lost: float = 0.0) -> None:
        """Keep a bounded log of bad replies; TS/TE re-reads may have cleared a register.

        ``seconds_lost`` (s) is the time spent before the successful attempt,
        or before giving up; recovered ones add to ``reply_recovery_s``.
        """
        self.reply_recovery_count += recovered
        if recovered:
            self.reply_recovery_s += seconds_lost
        entry = {"command": command, "recovered": recovered, "seconds_lost": seconds_lost,
                 "time_utc": datetime.now(timezone.utc).isoformat(),
                 "rejected": rejected,
                 "register_may_be_cleared": command in ("TS", "TE")}
        self.reply_recoveries.append(entry)
        del self.reply_recoveries[:-self.RECOVERY_LOG_SIZE]

    def _number(self, command: str) -> float:
        """Read finite native numeric values without guessing units or stripping prefixes."""
        body = self._query(command, _is_finite_number)
        return finite(float(body), command)

    def _command_error(self) -> None:
        """Read and preserve the clearing TE register; @ means no command error.

        If the TE reply had to be re-asked, the first (garbled) read may have
        cleared a real error code. After PA that is still safe: a rejected move
        never reaches the target, so the sequencer's arrival check fails.
        """
        code = self._query("TE", lambda body: re.fullmatch(r"[@A-Z]", body) is not None)
        if code != "@":
            meaning = " (command rejected while controller reported MOVING)" if code == "M" else ""
            self._fail(f"Controller command error {code}{meaning}")
            raise MotorError(self._fault)

    def _read_settings(self) -> dict[str, float]:
        """Inspect scaling, speed, acceleration, limits, and compensation, without writes."""
        settings = {key: self._number(key + "?") for key in ("SU", "VA", "AC", "SL", "SR", "BA", "BH")}
        self._command_error()
        self.inspection_settings = settings
        return settings

    def _validate_settings(self, settings: dict[str, float]) -> None:
        """Require reviewed scaling, adequate clearance, and unchanged safe configuration."""
        profile = self.profile
        if profile is None:
            return
        limits = profile.limits
        if not isclose(settings["SU"], profile.expected_encoder_increment_mm, rel_tol=1e-8, abs_tol=0):
            raise MotorSafetyError("Encoder increment differs from the reviewed mm calibration.")
        if not 0 < settings["VA"] <= limits.max_velocity_mm_s:
            raise MotorSafetyError("Controller velocity exceeds the reviewed maximum or is invalid.")
        if not 0 < settings["AC"] <= limits.max_acceleration_mm_s2:
            raise MotorSafetyError("Controller acceleration exceeds the reviewed maximum or is invalid.")
        if settings["BA"] != 0 or settings["BH"] != 0:
            raise MotorSafetyError("Nonzero backlash/hysteresis compensation requires a separate excursion review.")
        clearance = profile.stop_clearance_mm
        if (settings["SL"] + clearance > limits.min_position_mm
                or settings["SR"] - clearance < limits.max_position_mm):
            raise MotorSafetyError("Reviewed target envelope lacks clearance inside controller limits.")
        if self.info.controller_version != profile.expected_controller_version:
            raise MotorSafetyError("Controller version does not match the reviewed identity.")
        if self.info.stage_reference != profile.expected_stage_reference:
            raise MotorSafetyError("Stage reference does not match the reviewed identity.")

    def connect(self) -> MotorInfo:
        """Open only the requested port and inspect identity/configuration; never move."""
        with self._lock:
            if self._is_connected:
                raise MotorError("Already connected; disconnect before reconnecting.")
            self._fault = ""
            self._stream_uncertain = False
            self._units_verified = False
            self._last_status_moving = True
            self._stop_attempted = False
            self._settings_verified_at = None
            self._transport = self._transport_factory()
            # Own the connection attempt until even a failed open is cleaned up.
            # A cleanup failure must remain visible to the GUI close guard.
            self._is_connected = True
            try:
                self._transport.open()
                version = self._query("VE")
                stage = self._query("ZX?")
                if "SMC" not in version.upper() or stage != "LTA-HS":
                    raise MotorSafetyError(f"Wrong instrument: controller={version!r}, stage={stage!r}.")
                self.info = MotorInfo(version, stage, self.axis, False, False)
                # TS errors may clear on read: read/latch them before any other status operation.
                status = self.get_status()
                if status.error_code or status.is_moving:
                    raise MotorSafetyError("Connect requires a stationary, fault-free controller.")
                # TE holds the last command error until it is read, including errors
                # left by another program (e.g. LabVIEW) or an earlier session. It
                # describes a past command, not the stage: record it and clear it.
                # Stage health is checked above (TS) and later TE reads stay strict.
                stale = self._query("TE", lambda body: re.fullmatch(r"[@A-Z]", body) is not None)
                self.stale_command_error_at_connect = None if stale == "@" else stale
                self._validate_settings(self._read_settings())
                self._mark_settings_verified()
                if self.profile is not None:
                    self._units_verified = True
                    self.info = replace(self.info, units_verified=True)
                    status = self.get_status()
                    self.profile.limits.validate_position(status.position_mm)
                self._motion_enabled = self.profile is not None and status.is_ready and not self._fault
                return self.info
            except Exception as exc:
                self._motion_enabled = False
                self._units_verified = False
                if self.info is not None:
                    self.info = replace(self.info, units_verified=False)
                try:
                    self._transport.close()
                except Exception as cleanup:
                    raise MotorError(f"Connect failed: {exc}; resource cleanup also failed: {cleanup}") from exc
                self._is_connected = False
                self.info = None
                raise

    def get_status(self) -> MotorStatus:
        """Read TS then TP; mm is withheld when calibration has not been reviewed."""
        with self._lock:
            self.require_connected()
            state, error = self._read_controller_state()
            return self._status_with_position(state, error)

    def persistent_status(self) -> MotorStatus:
        """Read TS and TP on the current session for stationary endurance testing."""
        with self._lock:
            self.require_connected()
            state, error = self._read_controller_state(stop_on_unexpected_motion=False)
            return self._status_with_position(state, error)

    def _read_controller_state(self, *, stop_on_unexpected_motion: bool = True) -> tuple[str, int]:
        """Read and latch a TS result immediately under the owner's lock."""
        body = self._query("TS", lambda reply: re.fullmatch(r"[0-9a-fA-F]{6}", reply) is not None)
        if not re.fullmatch(r"[0-9a-fA-F]{6}", body):
            self._fail("Malformed controller status", stream=True)
            raise MotorError(f"Malformed TS response: {body!r}")
        error = int(body[:4], 16)
        state = body[4:].upper()
        known_states = {f"{code:02X}" for code in range(0x0A, 0x12)} | {"14", "3C", "3D", "3E"} | self.READY | self.MOVING
        if state not in known_states:
            self._last_status_moving = True
            self._fail(f"Unknown controller state {state}", stream=True)
            raise MotorError(f"Unknown controller state {state}; standstill is unconfirmed.")
        self._last_status_moving = state in self.MOVING
        if error:
            self._fail(f"Positioner error 0x{error:04X}")
        if self._motion_enabled and state not in self.READY:
            if state != "28" or not self._owned_motion:
                self._fail(f"Unexpected state/reference change ({state}); reconnect and review coordinates.")
                if state in self.MOVING and stop_on_unexpected_motion:
                    self.stop()
        if state in self.READY:
            self._owned_motion = False
        return state, error

    def _status_with_position(self, state: str, error: int) -> MotorStatus:
        """Read a fresh native position, exposing mm only when already verified."""
        position = self._number("TP")
        verified = self._units_verified
        label = "READY" if state in self.READY else "MOVING" if state in self.MOVING else "NOT READY"
        return MotorStatus(position if verified else None,
                           (self._fault or label), state, error,
                           state in self.MOVING, state in self.READY and not error and not self._fault,
                           native_position=position)

    def _half_count_mm(self) -> float:
        """Half the cached SU encoder increment in mm (0 before settings are read)."""
        return self.inspection_settings.get("SU", 0.0) / 2

    def _hard_travel_mm(self) -> tuple[float, float]:
        """The 0-40 mm hard travel, mm."""
        return HARD_TRAVEL_MM

    def move_to(self, target_mm: float) -> None:
        """Start one PA move after readiness/position and rounded-target checks.

        ``target_mm`` (mm) is first checked by ``validate_target``: target
        +/- half an encoder count must stay inside the hard travel and profile
        limits. That refusal sends nothing and does not latch a fault.

        A fresh TS/TP readback (READY, position) precedes every PA. Identity and
        settings are re-verified when due (see SETTINGS_RECHECK_MOVES/_S), and
        always after connect, any fault, STOP or VA change. TE is checked after
        every PA. PA is never re-sent automatically.
        """
        with self._lock:
            dispatch_started = time.monotonic()
            # Refused before the try below, so a refused target never latches a fault.
            target = self.validate_target(target_mm)
            if self._fault:
                raise MotorSafetyError(f"Motion is latched off: {self._fault}")
            if self.stop_requested:
                raise MotorSafetyError("STOP requested; explicitly resume only after standstill.")
            self._preparing_move = True
            try:
                # Detect a changed stage/configuration without silently reprogramming it.
                if self._settings_check_due():
                    if (self._query("ZX?") != self.info.stage_reference
                            or self._query("VE") != self.info.controller_version):
                        raise MotorSafetyError("Instrument identity changed during this session.")
                    self._validate_settings(self._read_settings())
                    self._mark_settings_verified()
                    self.telemetry["settings_checks"] += 1
                else:
                    self.telemetry["settings_checks_skipped"] += 1
                settings = self.inspection_settings
                status = self.get_status()
                if not status.is_ready:
                    raise MotorSafetyError(f"Controller is not READY: {status.state} ({status.state_code}).")
                self.limits.validate_move(status.position_mm, target)
                # Native PA rounds to encoder counts; require all possible rounding
                # to remain in the reviewed target envelope and per-move limit.
                half_count = settings["SU"] / 2
                for rounded_bound in (target - half_count, target + half_count):
                    self.limits.validate_move(status.position_mm, rounded_bound)
                self.check_motion_guard()
                if self.stop_requested:
                    raise MotorSafetyError("STOP requested during motion preparation; move cancelled.")
                self._preparing_move = False
                self._owned_motion = True  # A failed write may still have reached the motor.
                self._transport.write(f"{self.axis}PA{target:.12f}")
                self._count_write("PA")
                self._command_error()
                self._moves_since_verify += 1
                self.telemetry["moves"] += 1
                self.telemetry["move_dispatch_s"] += time.monotonic() - dispatch_started
            except Exception as exc:
                self._preparing_move = False
                if not self.stop_requested or self._owned_motion:
                    self._fail(str(exc))
                if self._owned_motion:
                    try:
                        self.stop()
                    except Exception as cleanup:
                        raise MotorError(f"Move failed: {exc}; STOP is unconfirmed: {cleanup}") from exc
                raise
            finally:
                self._preparing_move = False

    @contextmanager
    def temporary_velocity(self, velocity_mm_s: float):
        """Run a block at a slower VA, then restore and verify the original VA.

        Only a reduction is allowed, only with motion enabled under a reviewed
        profile. VA set outside configuration mode is not saved in controller
        memory, so a power cycle also restores the stored value. If the restore
        cannot be verified, the session latches a fault and the controller is
        left at the slower (safer) speed.
        """
        with self._lock:
            if not self.motion_enabled or self.profile is None or self._fault:
                raise MotorSafetyError("A slower velocity needs an enabled, fault-free reviewed motion session.")
            velocity = finite(velocity_mm_s, "velocity_mm_s")
            original = self._number("VA?")
            if not 0 < velocity <= original:
                raise MotorSafetyError("Only a slower velocity than the controller's current VA is allowed.")
            changed = not isclose(velocity, original, rel_tol=1e-9, abs_tol=1e-12)
            if changed:
                self._set_velocity(velocity)
        try:
            yield original
        finally:
            with self._lock:
                if changed:
                    self._set_velocity(original)

    def _set_velocity(self, velocity: float) -> None:
        """Write VA, check TE and confirm by readback; any doubt latches a fault."""
        self._settings_verified_at = None
        self._transport.write(f"{self.axis}VA{velocity:.6g}")
        self._count_write("VA")
        self._command_error()
        readback = self._number("VA?")
        if not isclose(readback, velocity, rel_tol=1e-6, abs_tol=1e-9):
            self._fail(f"VA readback {readback:g} differs from requested {velocity:g} mm/s")
            raise MotorError(self._fault)
        self.inspection_settings = {**self.inspection_settings, "VA": readback}

    def stop(self) -> None:
        """Send addressed ST only; preserves servo holding and does not prove standstill."""
        with self._lock:
            self.require_connected()
            self.request_stop()
            # STOP aborts any preparation. Its TE verification must remain usable
            # even when called from a status check within that preparation.
            self._preparing_move = False
            try:
                self._stop_attempted = True
                self._settings_verified_at = None
                self._transport.write(f"{self.axis}ST")
                self._count_write("ST")
                if self._stream_uncertain:
                    raise MotorError("STOP sent, but communication loss prevents verification.")
                self._command_error()
            except Exception as exc:
                self._fail(f"STOP uncertain: {exc}")
                raise MotorError(f"STOP could not be confirmed: {exc}") from exc

    def close(self) -> None:
        """Confirm standstill, or release a faulted read-only inspection session."""
        with self._lock:
            if not self.is_connected:
                return
            if self.can_release_inspection_session:
                self._release_port_unverified()
                return
            if self._owned_motion or self._stream_uncertain:
                self.stop()
            deadline = time.monotonic() + 3.0
            try:
                status = self.get_status()
            except Exception:
                if self.can_release_inspection_session:
                    self._release_port_unverified()
                    return
                raise
            if status.is_moving:
                self.stop()
            while status.is_moving:
                if time.monotonic() >= deadline:
                    raise MotorError("Disconnect refused: standstill was not confirmed.")
                time.sleep(0.05)
                status = self.get_status()
            self._transport.close()
            self._is_connected = False
            self._motion_enabled = False
            self._owned_motion = False
            self.info = None
