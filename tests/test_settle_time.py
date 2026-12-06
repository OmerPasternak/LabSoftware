"""Offline tests for the settle-time search with a simulated stage that rings down after each move."""

import json
import math

import pytest

from hhg_control.scan.phase_tests import SIMULATED_SCAN_MOTOR_LIMITS
from hhg_control.scan.settle_test import (
    SettleTestConfig, format_settle_result, measure_settle_time, save_settle_report,
)
from hhg_control.tc_motor.drivers.base import MotorSafetyError
from hhg_control.tc_motor.drivers.mock import MockMotor
from hhg_control.tc_motor.sequencer import MotionAborted, MotorSequencer


class _Clock:
    """Deterministic time: every status read advances it by one sample interval."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _RingingMotor(MockMotor):
    """After each arrival the readback decays from 0.8 µm toward the target (time constant tau)."""

    def __init__(self, clock: _Clock, tau_s: float, amplitude_mm: float = 0.0008, read_s: float = 0.005):
        super().__init__(SIMULATED_SCAN_MOTOR_LIMITS, initial_position_mm=5.0, clock=clock)
        self.clock, self.tau_s, self.amplitude_mm, self.read_s = clock, tau_s, amplitude_mm, read_s
        self.stopped_at: float | None = None
        self.sign = 1.0
        self.jitter_mm = 0.0
        self.reads = 0

    def move_to(self, target_mm: float) -> None:
        self.sign = 1.0 if target_mm >= self._position else -1.0
        self.stopped_at = None
        super().move_to(target_mm)

    def get_status(self):
        self.clock.now += self.read_s  # one serial status read takes this long
        status = super().get_status()
        if status.is_moving:
            return status
        if self.stopped_at is None:
            self.stopped_at = self.clock.now
        offset = self.sign * self.amplitude_mm * math.exp(-(self.clock.now - self.stopped_at) / self.tau_s)
        self.reads += 1
        offset += self.jitter_mm * (1 if self.reads % 2 else -1)
        return type(status)(status.position_mm + offset, status.state, status.state_code, status.error_code,
                            status.is_moving, status.is_ready)


def _sequencer(tau_s: float):
    clock = _Clock()
    motor = _RingingMotor(clock, tau_s)
    sequencer = MotorSequencer(motor, poll_interval_s=0.001)
    sequencer._stop_event.wait = lambda timeout=None: clock.__setattr__("now", clock.now + (timeout or 0)) or False
    sequencer.connect()
    return sequencer, clock


@pytest.mark.parametrize("tau_s", [0.05, 0.2])
def test_recommendation_tracks_how_long_the_stage_rings(tau_s):
    sequencer, clock = _sequencer(tau_s)
    config = SettleTestConfig(start_mm=5.0, step_sizes_mm=(0.001, 0.01), repeats=2, window_s=2.0,
                              tolerance_mm=0.0001)
    result = measure_settle_time(sequencer, config, clock=clock)
    # 0.8 µm * exp(-t/tau) stays above 0.1 µm until t = tau * ln 8 after the stage stops.
    strict_expected = tau_s * math.log(8)
    strict = result["all_moves"]["strict_settle_mean_s"]
    assert strict == pytest.approx(strict_expected, abs=0.03 + 0.15 * strict_expected)
    recommended = result["recommended_settle_s"]
    assert recommended is not None and 0 <= recommended <= strict  # the average criterion is less strict
    assert result["all_moves"]["moves"] == config.moves == 8
    assert result["all_moves"]["mean_abs_offset_from_target_mm"] < 1e-6
    assert "Recommended settle time" in format_settle_result(result)


def test_a_readback_that_never_settles_gives_no_recommendation():
    sequencer, clock = _sequencer(tau_s=0.05)
    sequencer.driver.jitter_mm = 0.0003  # keeps alternating ±0.3 µm, above the 0.1 µm tolerance
    config = SettleTestConfig(start_mm=5.0, step_sizes_mm=(0.01,), repeats=1, window_s=0.5, tolerance_mm=0.0001)
    result = measure_settle_time(sequencer, config, clock=clock)
    assert result["recommended_settle_s"] is None
    assert "Not settled" in format_settle_result(result)


def test_range_is_checked_before_motion_and_stop_aborts(tmp_path):
    sequencer, clock = _sequencer(tau_s=0.05)
    with pytest.raises(MotorSafetyError):
        measure_settle_time(sequencer, SettleTestConfig(start_mm=39.95, step_sizes_mm=(0.1,)), clock=clock)
    assert sequencer.snapshot().position_mm == pytest.approx(5.0, abs=1e-3)  # never moved
    with pytest.raises(MotionAborted):
        measure_settle_time(sequencer, SettleTestConfig(start_mm=5.0, step_sizes_mm=(0.01,), repeats=1),
                            abort_check=lambda: True, clock=clock)
    result = measure_settle_time(sequencer, SettleTestConfig(start_mm=5.0, step_sizes_mm=(0.01,), repeats=1,
                                                             window_s=0.5), clock=clock)
    path = save_settle_report(result, tmp_path / "settle")
    assert json.loads(path.read_text(encoding="utf-8"))["config"]["start_mm"] == 5.0
