"""Offline checks for the TC motor acceptance workloads and reports."""

import json
from threading import Event
from types import SimpleNamespace

import pytest

from hhg_control.tc_motor import scan_test, sequencer
from hhg_control.tc_motor.drivers.base import MotorError, MotorLimits, MotorSafetyError
from tests.fakes.motor import MockMotor
from hhg_control.tc_motor.scan_test import DWELLS, ENDURANCE, PACE_MATRIX, STEP_SIZES, run_motor_test


class FakeClockEvent(Event):
    """Advance simulated time instead of sleeping between mock status polls."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock

    def wait(self, timeout=None):
        if not self.is_set():
            self.clock.now += timeout
        return self.is_set()


@pytest.fixture
def fake_clock(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(scan_test, "time", clock)
    monkeypatch.setattr(sequencer, "time", clock)
    from hhg_control.tc_motor import range_tests
    monkeypatch.setattr(range_tests, "time", clock)
    return clock


def test_acceptance_matrix_confirms_every_step_and_retains_original_tolerance(fake_clock, tmp_path):
    motor = MockMotor(MotorLimits(0, 50, 5, 20, 2), initial_position_mm=20, clock=fake_clock.monotonic)
    seq = sequencer.MotorSequencer(motor)
    seq._stop_event = FakeClockEvent(fake_clock)
    seq.connect()
    confirmed = []
    path = tmp_path / "matrix.json"
    run_motor_test(seq, PACE_MATRIX, seconds=300, poll_s=0.05, cycles=1, timeout_s=5, settle_s=0,
                   cancel=Event(), path=path, progress=lambda _: None, on_position=confirmed.append)
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["outcome"] == "passed"
    assert {(block["step_mm"], block["extra_dwell_s"]) for block in report["blocks"]} == {
        (step, dwell) for step in STEP_SIZES for dwell in DWELLS
    }
    assert len(report["blocks"]) == 12 and len(confirmed) == 48
    for block in report["blocks"]:
        assert len(block["steps"]) == 4
        assert [row["position_mm"] for row in block["steps"]] == block["targets_mm"]
        assert all(row["seconds_since_previous_step"] >= block["extra_dwell_s"] for row in block["steps"])
    assert seq.position_tolerance_mm == 0.001 and confirmed[-1].position_mm == 20


def test_matrix_checks_outer_targets_before_dispatch(fake_clock, tmp_path, monkeypatch):
    motor = MockMotor(MotorLimits(-1, 49, 5, 20, 2), initial_position_mm=0.005, clock=fake_clock.monotonic)
    seq = sequencer.MotorSequencer(motor)
    seq.connect()
    monkeypatch.setattr(motor, "move_to", lambda _: pytest.fail("Unsafe matrix dispatched a move."))
    path = tmp_path / "failure.json"
    with pytest.raises(MotorSafetyError, match="test and controller ranges"):
        run_motor_test(seq, PACE_MATRIX, seconds=300, poll_s=0.05, cycles=1, timeout_s=5, settle_s=0,
                       cancel=Event(), path=path, progress=lambda _: None, on_position=lambda _: None)
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["outcome"] == "failed" and not any(block["steps"] for block in report["blocks"])


def test_endurance_uses_persistent_reads_and_reports_pacing(fake_clock, tmp_path):
    motor = MockMotor(MotorLimits(0, 10, 1, 2, 2), initial_position_mm=5, clock=fake_clock.monotonic)
    seq = sequencer.MotorSequencer(motor)
    seq.connect()
    read = motor.get_status
    mock_reads = []

    def read_persistent():
        mock_reads.append(fake_clock.now)
        return read()

    motor.persistent_status = read_persistent
    path = tmp_path / "endurance.json"
    run_motor_test(seq, ENDURANCE, seconds=1, poll_s=0.25, cycles=1, timeout_s=5, settle_s=0,
                   cancel=FakeClockEvent(fake_clock), path=path, progress=lambda _: None, on_position=lambda _: None)
    assert mock_reads == [0, 0.25, 0.5, 0.75]
    assert json.loads(path.read_text(encoding="utf-8"))["endurance"]["verified_pairs"] == 4


class _FaultMotor(MockMotor):
    """Fake that loses one reply at a specified motion checkpoint."""

    def __init__(self, fault):
        """Set a simulated position and an optional single STOP verification failure."""
        super().__init__(MotorLimits(0, 10, 1, 2, 2), initial_position_mm=5)
        self.fault = fault
        self.fail_stop = fault == "unverified_stop"
        self.dispatched = 0
        self.stops = 0

    def _lose_reply(self):
        """Consume the injected fault so a later synthetic read can succeed."""
        fault, self.fault = self.fault, None
        raise MotorError(f"Synthetic lost reply: {fault}")

    def move_to(self, target_mm):
        """Inject loss before or just after one synthetic dispatch."""
        if self.fault == "before_dispatch":
            self._lose_reply()
        super().move_to(target_mm)
        self.dispatched += 1
        if self.fault == "after_dispatch":
            self._lose_reply()

    def get_status(self):
        """Inject loss during synthetic motion or at READY arrival."""
        status = super().get_status()
        fault = ("moving", "unverified_stop") if status.is_moving else ("arrival",)
        if self.dispatched and self.fault in fault:
            self._lose_reply()
        return status

    def stop(self):
        """Record the commanded synthetic stop."""
        self.stops += 1
        if self.fail_stop:
            self.fail_stop = False
            raise MotorError("Synthetic STOP verification failed.")
        super().stop()


@pytest.mark.parametrize("fault", ["before_dispatch", "after_dispatch", "moving", "arrival", "unverified_stop"])
def test_lost_reply_gives_no_measurement_no_repeated_move_and_one_stop(fault):
    """A scan that loses a motor reply records nothing, never re-sends the move and latches STOP."""
    motor = _FaultMotor(fault)
    seq = sequencer.MotorSequencer(motor)
    seq.connect()
    measured = []
    try:
        with pytest.raises(MotorError) as caught:
            seq.scan([5.1, 5.2], measured.append, timeout_s=2, cancel_event=Event())
        assert str(caught.value).splitlines()[0] == f"Synthetic lost reply: {fault}"
        stop_error = getattr(caught.value, "stop_cleanup_error", None)
        if fault == "unverified_stop":
            assert str(stop_error) == "Synthetic STOP verification failed."
        else:
            assert stop_error is None and not motor.get_status().is_moving
        assert motor.dispatched == (0 if fault == "before_dispatch" else 1)
        assert motor.stops == 1 and measured == [] and seq.stop_requested
    finally:
        seq.disconnect()


def _run_recovery(seq, tmp_path):
    path = tmp_path / "recovery.json"
    messages = []
    run_motor_test(seq, scan_test.RECOVERY_CHECK, seconds=0, poll_s=0, cycles=0, timeout_s=0, settle_s=0,
                   cancel=Event(), path=path, progress=messages.append, on_position=lambda _s: None)
    return json.loads(path.read_text(encoding="utf-8")), messages


def test_recovery_check_runs_offline_parts_without_a_connection(tmp_path):
    report, messages = _run_recovery(None, tmp_path)
    assert report["outcome"] == "passed"
    assert len(report["recovery_selftest"]) == 7
    assert all(case["passed"] for case in report["recovery_selftest"])
    assert "skipped" in report["live"]
    assert any("2/2 skipped" in message for message in messages)


def test_recovery_check_live_part_counts_recovered_replies(tmp_path, monkeypatch):
    from hhg_control.tc_motor import recovery_selftest
    monkeypatch.setattr(scan_test, "RECOVERY_LIVE_SECONDS", 0.5)
    driver, line = recovery_selftest._driver()
    driver.connect()
    line.corrupt_every = 4
    seq = sequencer.MotorSequencer(driver)
    report, _ = _run_recovery(seq, tmp_path)
    live = report["live"]
    assert report["outcome"] == "passed"
    assert live["verified_pairs"] > 0 and live["recovered_replies"] > 0
    assert live["recoveries"][0]["rejected"][0]["wire"]["rx_hex"]
    during = report["reply_recoveries_during_test"]
    assert during["recovered"] == live["recovered_replies"] and len(during["entries"]) == during["recovered"]


def _range_run(fake_clock, tmp_path, kind, *, max_move=2.0, cycles=1):
    from hhg_control.tc_motor import range_tests  # noqa: F401
    motor = MockMotor(MotorLimits(5, 30, 5, 20, max_move), initial_position_mm=20, clock=fake_clock.monotonic)
    seq = sequencer.MotorSequencer(motor)
    seq._stop_event = FakeClockEvent(fake_clock)
    seq.connect()
    moves = []
    original = motor.move_to
    motor.move_to = lambda target: (moves.append(target), original(target))[1]
    path = tmp_path / f"{kind}.json"
    messages = []
    run_motor_test(seq, kind, seconds=0, poll_s=0, cycles=cycles, timeout_s=30, settle_s=0,
                   cancel=Event(), path=path, progress=messages.append, on_position=lambda _s: None)
    return json.loads(path.read_text(encoding="utf-8")), moves, motor, messages


def test_large_steps_clip_to_profile_and_step_one_mm_up_and_down(fake_clock, tmp_path):
    from hhg_control.tc_motor.range_tests import LARGE_STEPS
    report, moves, motor, messages = _range_run(fake_clock, tmp_path, LARGE_STEPS)
    assert report["outcome"] == "passed"
    assert report["plan"]["used_range_mm"] == [15.0, 30.0] and report["plan"]["clipped_to_reviewed_limits"]
    up, down = [p for p in report["phases"] if p["name"].startswith("steps")]
    assert [row["target_mm"] for row in up["steps"]] == [15.5 + 0.5 * i for i in range(30)]
    assert [row["target_mm"] for row in down["steps"]] == [29.5 - 0.5 * i for i in range(30)]
    assert all(abs(row["position_mm"] - row["target_mm"]) <= 0.001 for row in up["steps"] + down["steps"])
    assert all(abs(b - a) <= 2 for a, b in zip([20.0] + moves, moves))
    assert motor.get_status().position_mm == pytest.approx(20)
    assert any("using 15.000–30.000 mm" in m for m in messages)


def test_large_steps_refuse_before_moving_when_profile_max_move_is_below_one_mm(fake_clock, tmp_path):
    from hhg_control.tc_motor.range_tests import LARGE_STEPS
    with pytest.raises(MotorSafetyError, match="max_move_mm slightly above"):
        _range_run(fake_clock, tmp_path, LARGE_STEPS, max_move=0.5)


def test_free_run_splits_legs_by_max_move_and_reports_leg_times(fake_clock, tmp_path):
    from hhg_control.tc_motor.range_tests import FREE_RUN
    report, moves, motor, _ = _range_run(fake_clock, tmp_path, FREE_RUN, cycles=2)
    legs = [p for p in report["phases"] if p["name"].startswith("leg")]
    assert [leg["name"] for leg in legs] == ["leg up 1", "leg down 1", "leg up 2", "leg down 2"]
    assert all(leg["distance_mm"] == 20 and leg["duration_s"] > 0 for leg in legs)
    assert report["plan"]["hops_per_leg"] == 11 and "raise it" in report["plan"]["note"]
    assert motor.get_status().position_mm == pytest.approx(20)


def test_fine_scan_timing_covers_600_steps_and_reports_duration(fake_clock, tmp_path):
    from hhg_control.tc_motor.range_tests import FINE_SCAN
    report, _, motor, messages = _range_run(fake_clock, tmp_path, FINE_SCAN)
    fine = report["summary"]["fine_scan"]
    assert fine["steps"] == 600 and fine["range_mm"] == [24.6, 25.2]
    assert fine["total_duration_s"] > 0 and fine["step_time_s"]["median"] > 0
    scan = [p for p in report["phases"] if p["name"] == "fine scan"][0]
    assert scan["steps"][-1]["target_mm"] == 25.2
    assert report["summary"]["worst_arrival_error_mm"] <= 0.00025
    assert motor.get_status().position_mm == pytest.approx(20)
    assert any("Fine scan timing: 600 steps" in m for m in messages)


def test_lab_profile_connects_and_plans_every_range_test_with_the_real_encoder_step():
    """The committed lab profile must pass connect checks and every range-test plan."""
    from pathlib import Path
    from hhg_control.tc_motor import range_tests
    from hhg_control.tc_motor.drivers.smc100 import SafetyProfile, SMC100Motor
    from hhg_control.tc_motor.recovery_selftest import _ScriptedLine
    path = Path(range_tests.__file__).parent / "profiles" / "TC_motor_LTA-HS_COM21_profile.json"
    profile = SafetyProfile.from_json(path)
    line = _ScriptedLine()
    line.replies.update({"VE": "SMC_CC - Controller-driver version  3. 1. 2", "SU?": "3.53932e-05",
                         "VA?": "5", "AC?": "20", "SL?": "0", "SR?": "50", "TP": "19.99997"})
    driver = SMC100Motor("COM21", profile=profile, transport_factory=lambda: line)
    driver.connect()
    assert driver.motion_enabled
    seq = sequencer.MotorSequencer(driver)
    # The lab chose: every target between 0 and 40 mm, but never 0 or 40 or beyond.
    for allowed in (0.0001, 0.05, 0.1, 39.9999):
        assert driver.validate_target(allowed) == allowed
    for refused in (0.0, 40.0, -0.0001, 40.0001, 45.0):
        with pytest.raises(MotorSafetyError):
            driver.validate_target(refused)
    margin = 3.53932e-05 / 2
    for kind in (range_tests.LARGE_STEPS, range_tests.FREE_RUN, range_tests.FINE_SCAN):
        phases, described = range_tests._plan(seq, kind, 19.99997, 2, margin)
        assert phases
    _, large = range_tests._plan(seq, range_tests.LARGE_STEPS, 19.99997, 1, margin)
    assert large["used_range_mm"] == [15.0, 35.0] and large["steps"] == 80
    # Stage-jam incident (2026-11-30): keep well below the driven stage's end.
    assert profile.limits.max_position_mm <= 40.0
    _, free = range_tests._plan(seq, range_tests.FREE_RUN, 19.99997, 1, margin)
    assert free["hops_per_leg"] == 1


def test_range_targets_stay_inside_limits_with_a_real_encoder_step(fake_clock, tmp_path):
    from hhg_control.tc_motor.range_tests import FREE_RUN
    motor = MockMotor(MotorLimits(5, 35, 5, 20, 1), initial_position_mm=20, clock=fake_clock.monotonic)
    motor.inspection_settings = {"SU": 3.53932e-05}
    seq = sequencer.MotorSequencer(motor)
    seq._stop_event = FakeClockEvent(fake_clock)
    seq.connect()
    path = tmp_path / "free.json"
    run_motor_test(seq, FREE_RUN, seconds=0, poll_s=0, cycles=1, timeout_s=30, settle_s=0,
                   cancel=Event(), path=path, progress=lambda _m: None, on_position=lambda _s: None)
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["outcome"] == "passed" and report["plan"]["used_range_mm"] == [10.0, 34.999]


def test_free_run_lowers_and_restores_velocity(fake_clock, tmp_path):
    from hhg_control.tc_motor.range_tests import FREE_RUN, FREE_RUN_SPEED_MM_S
    report, _, motor, messages = _range_run(fake_clock, tmp_path, FREE_RUN)
    assert report["velocity"]["free_run_mm_s"] == FREE_RUN_SPEED_MM_S
    assert report["velocity"]["restored_mm_s"] == 5
    assert motor._velocity == 5
    assert any("free-run velocity 5 mm/s" in m for m in messages)


def test_experiment_run_sweeps_with_dwell_and_reports_timing(fake_clock, tmp_path):
    from hhg_control.tc_motor.range_tests import EXPERIMENT
    motor = MockMotor(MotorLimits(5, 30, 5, 20, 2), initial_position_mm=20, clock=fake_clock.monotonic)
    seq = sequencer.MotorSequencer(motor)
    seq._stop_event = FakeClockEvent(fake_clock)
    seq.connect()
    path = tmp_path / "experiment.json"
    options = {"start_mm": 24.6, "end_mm": 24.65, "step_mm": 0.01, "dwell_s": 0.5, "sweeps": 3}
    run_motor_test(seq, EXPERIMENT, seconds=0, poll_s=0, cycles=3, timeout_s=30, settle_s=0,
                   cancel=Event(), path=path, progress=lambda _m: None, on_position=lambda _s: None,
                   options=options)
    report = json.loads(path.read_text(encoding="utf-8"))
    experiment = report["summary"]["experiment"]
    assert report["outcome"] == "passed" and experiment["sweeps"] == 3 and experiment["points_per_sweep"] == 6
    sweeps = [p for p in report["phases"] if p["name"].startswith("sweep")]
    assert all([row["target_mm"] for row in s["steps"]] == [24.61, 24.62, 24.63, 24.64, 24.65] for s in sweeps)
    assert all(row["seconds_since_previous_step"] >= 0.5 for s in sweeps for row in s["steps"])
    assert motor.get_status().position_mm == pytest.approx(20)


def test_experiment_options_reject_bad_settings():
    from hhg_control.tc_motor.range_tests import experiment_options
    for bad in ({"start_mm": 25, "end_mm": 24}, {"step_mm": 0}, {"dwell_s": -1}, {"sweeps": 0}):
        with pytest.raises(MotorSafetyError):
            experiment_options(bad)


def test_smc100_temporary_velocity_is_slower_only_and_restored():
    from pathlib import Path
    from hhg_control.tc_motor import range_tests
    from hhg_control.tc_motor.drivers.smc100 import SafetyProfile, SMC100Motor
    from hhg_control.tc_motor.recovery_selftest import _ScriptedLine
    profile = SafetyProfile.from_json(Path(range_tests.__file__).parent / "profiles" /
                                      "TC_motor_LTA-HS_COM21_profile.json")
    line = _ScriptedLine()
    line.replies.update({"VE": "SMC_CC - Controller-driver version  3. 1. 2", "SU?": "3.53932e-05",
                         "VA?": "5", "AC?": "20", "SL?": "0", "SR?": "50", "TP": "19.99997"})
    driver = SMC100Motor("COM21", profile=profile, transport_factory=lambda: line)
    driver.connect()
    with pytest.raises(MotorSafetyError, match="slower"):
        with driver.temporary_velocity(6):
            pass
    with driver.temporary_velocity(1.0) as original:
        assert original == 5 and line.replies["VA?"] == "1"
        driver.move_to(25)
    assert line.replies["VA?"] == "5"
    assert [w for w in line.writes if w.startswith("1VA") and w != "1VA?"] == ["1VA1", "1VA5"]


def test_smc100_temporary_velocity_at_current_speed_writes_nothing():
    from pathlib import Path
    from hhg_control.tc_motor import range_tests
    from hhg_control.tc_motor.drivers.smc100 import SafetyProfile, SMC100Motor
    from hhg_control.tc_motor.recovery_selftest import _ScriptedLine
    profile = SafetyProfile.from_json(Path(range_tests.__file__).parent / "profiles" /
                                      "TC_motor_LTA-HS_COM21_profile.json")
    line = _ScriptedLine()
    line.replies.update({"VE": "SMC_CC - Controller-driver version  3. 1. 2", "SU?": "3.53932e-05",
                         "VA?": "5", "AC?": "20", "SL?": "0", "SR?": "50", "TP": "19.99997"})
    driver = SMC100Motor("COM21", profile=profile, transport_factory=lambda: line)
    driver.connect()
    with driver.temporary_velocity(range_tests.FREE_RUN_SPEED_MM_S) as original:
        assert original == 5
    assert not [w for w in line.writes if w.startswith("1VA") and w != "1VA?"]
