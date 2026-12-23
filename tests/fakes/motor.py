"""Project-owned SMC100/LTA-HS simulator; no Newport software or hardware access."""

from collections.abc import Callable
from contextlib import contextmanager
from math import sqrt
from threading import RLock
import time

from hhg_control.tc_motor.drivers.base import BaseMotor, MotorError, MotorInfo, MotorLimits, MotorSafetyError, MotorStatus, finite


# Same numbers as the lab profile, but synthetic: never a physical profile.
SIMULATED_SCAN_MOTOR_LIMITS = MotorLimits(0.00005, 40.0, 5.0, 20.0, 39.99995)


class MockMotor(BaseMotor):
    """Simulate a single already-referenced actuator with mechanical mm units.

    The explicit envelope is synthetic and must never be reused as a physical
    apparatus profile. Motion uses a symmetric acceleration/cruise/deceleration
    model, not an assertion about real servo dynamics or positioning accuracy.
    The injectable monotonic clock permits deterministic tests without sleeping.
    """

    # The acceptance tests refuse a motor without an encoder increment (SU, mm).
    # This one is too small to change any rounded target.
    inspection_settings = {"SU": 1e-15}

    def __init__(
        self,
        limits: MotorLimits,
        *,
        initial_position_mm: float = 0.0,
        velocity_mm_s: float | None = None,
        acceleration_mm_s2: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        encoder_increment_mm: float = 0.0,
        hard_travel_mm: tuple[float, float] | None = None,
    ) -> None:
        """Set synthetic position, mm/s speed, and mm/s² acceleration within limits.

        ``encoder_increment_mm`` (mm, default 0 = exact) reproduces the real
        controller's rounding: ``validate_target`` keeps half of it clear of
        the limits. Pass the lab SU, 3.53932e-05, to mimic the real stage.
        ``hard_travel_mm`` (low, high) lets it start outside ``limits``, like
        the real stage, whose hard travel is (0, 40).
        """
        self._encoder_increment_mm = finite(encoder_increment_mm, "encoder_increment_mm")
        if self._encoder_increment_mm < 0:
            raise MotorSafetyError("Encoder increment must not be negative.")
        if not isinstance(limits, MotorLimits):
            raise MotorSafetyError("The mock requires explicit synthetic MotorLimits.")
        super().__init__(limits)
        self._hard_travel = hard_travel_mm
        self._position = self.validate_readback(initial_position_mm)
        self._velocity = finite(
            limits.max_velocity_mm_s if velocity_mm_s is None else velocity_mm_s,
            "Mock velocity (mm/s)",
        )
        self._acceleration = finite(
            limits.max_acceleration_mm_s2 if acceleration_mm_s2 is None else acceleration_mm_s2,
            "Mock acceleration (mm/s²)",
        )
        if not 0 < self._velocity <= limits.max_velocity_mm_s:
            raise MotorSafetyError("Mock velocity exceeds the synthetic envelope.")
        if not 0 < self._acceleration <= limits.max_acceleration_mm_s2:
            raise MotorSafetyError("Mock acceleration exceeds the synthetic envelope.")
        self._clock = clock
        self._lock = RLock()
        self._profile: tuple[float, float, float, float, float, float] | None = None
        self._state_code = "32"

    @contextmanager
    def temporary_velocity(self, velocity_mm_s: float):
        """Simulate a slower working velocity, restoring the original afterwards."""
        velocity = finite(velocity_mm_s, "velocity_mm_s")
        if not 0 < velocity <= self._velocity:
            raise MotorSafetyError("Only a slower velocity than the current one is allowed.")
        original, self._velocity = self._velocity, velocity
        try:
            yield original
        finally:
            self._velocity = original

    def connect(self) -> MotorInfo:
        """Open the simulated session at its existing position; never home or zero."""
        with self._lock:
            if not self.is_connected:
                self.info = MotorInfo("MOCK SMC100CC (project emulator)", "MOCK LTA-HS", 1, True, True)
                self._is_connected = True
                self._motion_enabled = True
            assert self.info is not None
            return self.info

    def close(self) -> None:
        """Freeze simulated motion and close; retain the existing coordinate."""
        with self._lock:
            if self.is_connected:
                self.stop()
                self._motion_enabled = False
                self._is_connected = False
                self.info = None

    def _update(self) -> None:
        """Advance the synthetic mm readback from the clock without blocking."""
        if self._profile is None:
            return
        started, origin, target, accel_s, cruise_s, peak_velocity = self._profile
        elapsed = finite(self._clock(), "Mock clock (s)") - started
        if elapsed < 0:
            raise MotorError("Mock clock moved backwards.")
        duration = 2 * accel_s + cruise_s
        if elapsed >= duration:
            self._position = target
            self._profile = None
            self._state_code = "33"
            return
        direction = 1 if target > origin else -1
        if elapsed < accel_s:
            distance = 0.5 * self._acceleration * elapsed * elapsed
        elif elapsed < accel_s + cruise_s:
            distance = 0.5 * self._acceleration * accel_s * accel_s
            distance += peak_velocity * (elapsed - accel_s)
        else:
            remaining = duration - elapsed
            distance = abs(target - origin) - 0.5 * self._acceleration * remaining * remaining
        self._position = origin + direction * distance

    def get_status(self) -> MotorStatus:
        """Read synthetic mechanical mm position and READY/MOVING state."""
        with self._lock:
            self.require_connected()
            self._update()
            moving = self._profile is not None
            return MotorStatus(self._position, "MOVING" if moving else "READY", self._state_code, 0, moving, not moving)

    def _hard_travel_mm(self) -> tuple[float, float] | None:
        """The simulated hard travel in mm, or None."""
        return self._hard_travel

    def _half_count_mm(self) -> float:
        """Half the simulated encoder increment in mm."""
        return self._encoder_increment_mm / 2

    def move_to(self, target_mm: float) -> None:
        """Start an absolute mm move, enforcing current, target, step and ready state.

        The target must also keep half an encoder count clear of the limits
        (``validate_target``), like the physical driver.
        """
        with self._lock:
            target = self.validate_target(target_mm)
            self._update()
            self.check_motion_guard()
            if self._profile is not None:
                raise MotorSafetyError("Mock motor is moving; stop or await completion first.")
            assert self.limits is not None
            self.validate_move(self._position, target)
            distance = abs(target - self._position)
            if distance == 0:
                return
            accel_s = min(self._velocity / self._acceleration, sqrt(distance / self._acceleration))
            peak_velocity = self._acceleration * accel_s
            cruise_s = max(0.0, distance / peak_velocity - accel_s)
            started = finite(self._clock(), "Mock clock (s)")
            self.check_motion_guard()
            self._profile = (started, self._position, target, accel_s, cruise_s, peak_velocity)
            self._state_code = "28"

    def stop(self) -> None:
        """Freeze at the current simulated position, retaining servo and coordinates."""
        with self._lock:
            self.require_connected()
            self.request_stop()
            self._update()
            self._profile = None
            self._state_code = "33"
