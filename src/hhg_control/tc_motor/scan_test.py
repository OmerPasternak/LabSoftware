"""Bounded TC motor acceptance tests run by the existing I/O owner."""

from dataclasses import asdict
from datetime import datetime, timezone
from itertools import product
from pathlib import Path
import time

from .drivers.base import MotorError, MotorLimits, MotorSafetyError
from .drivers.mock import MockMotor
from .reporting import save_setup_report
from .range_tests import EXPERIMENT, FINE_SCAN, FREE_RUN, LARGE_STEPS, RANGE_TESTS, run_range_test
from .drivers.smc100 import telemetry_delta, telemetry_snapshot
from .sequencer import MotionAborted, MotorSequencer
from .transport_compare import TRANSPORT_COMPARE, run_transport_comparison

ENDURANCE = "link_endurance"
MOCK_FAULTS = "mock_faults"
SHORT_MOVE = "short_move"
PACE_MATRIX = "pace_matrix"
RECOVERY_CHECK = "reply_recovery_check"
RECOVERY_LIVE_SECONDS = 300
RECOVERY_LIVE_POLL_S = 0.05
MOTION_TESTS = frozenset({SHORT_MOVE, PACE_MATRIX}) | RANGE_TESTS
STEP_SIZES = (0.001, 0.005, 0.01)
DWELLS = (1.0, 0.5, 0.1, 0.0)
TEST_MIN, TEST_MAX = 0.0, 100.0


def _check_cancel(cancel) -> None:
    """Check the owner's cancellation latch between bounded operations."""
    if cancel.is_set():
        raise MotionAborted("TC motor test cancelled.")


def _endurance(seq, seconds, poll_s, cancel, report) -> None:
    """Exercise TS and TP without replacing the open VISA session."""
    started = time.monotonic()
    deadline = started + seconds
    progress = report["endurance"] = {
        "requested_duration_s": seconds, "minimum_poll_interval_s": poll_s,
        "verified_pairs": 0, "worst_pair_time_s": None,
    }
    read = getattr(seq.driver, "persistent_status", seq.driver.get_status)
    while time.monotonic() < deadline:
        _check_cancel(cancel)
        before = time.monotonic()
        status = read()
        elapsed = time.monotonic() - before
        if not status.is_ready or status.is_moving or status.error_code:
            raise MotorError(f"Stationary endurance requires fault-free READY; got {status.state}.")
        if status.native_position is None and status.position_mm is None:
            raise MotorError("Stationary endurance did not obtain a position.")
        progress["verified_pairs"] += 1
        progress["worst_pair_time_s"] = max(progress["worst_pair_time_s"] or 0.0, elapsed)
        progress["last_status"] = asdict(status)
        delay = min(poll_s - elapsed, deadline - time.monotonic())
        if delay > 0:
            cancel.wait(delay)
    _check_cancel(cancel)


class _FaultMotor(MockMotor):
    """Mock that loses one reply at a specified motion checkpoint."""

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


def _mock_faults(cancel, report) -> None:
    """Require zero measurements, zero replays and a verified simulated STOP."""
    results = report["mock_cases"] = []
    for fault in ("before_dispatch", "after_dispatch", "moving", "arrival", "unverified_stop"):
        _check_cancel(cancel)
        motor = _FaultMotor(fault)
        seq = MotorSequencer(motor)
        seq.connect()
        measured = []
        try:
            try:
                seq.scan([5.1, 5.2], measured.append, timeout_s=2, cancel_event=cancel)
            except MotorError as error:
                _check_cancel(cancel)
                stop_error = getattr(error, "stop_cleanup_error", None)
                stop_handled = (str(stop_error) == "Synthetic STOP verification failed." if fault == "unverified_stop"
                                else stop_error is None and not motor.get_status().is_moving)
                passed = (str(error).splitlines()[0] == f"Synthetic lost reply: {fault}"
                          and stop_handled
                          and motor.dispatched == (0 if fault == "before_dispatch" else 1)
                          and motor.stops == 1 and not measured and seq.stop_requested)
                results.append({"case": fault, "passed": passed, "error": str(error),
                                "stop_verification_error": str(stop_error) if stop_error else None})
                if passed:
                    continue
            raise MotorError(f"Mock fault containment failed at {fault}.")
        finally:
            seq.disconnect()


def _recovery_check(seq, cancel, report, progress) -> None:
    """One click: offline re-ask cases, offline fault containment, then live read-only polling.

    The live part runs only on a connected test-mode session. It polls TS/TP
    on one session for RECOVERY_LIVE_SECONDS and records every re-asked reply.
    """
    from .recovery_selftest import run_recovery_selftest

    progress("Recovery check 1/3: offline bad-reply re-ask cases.")
    cases = report["recovery_selftest"] = run_recovery_selftest(cancel)
    failed = [case["case"] for case in cases if not case["passed"]]
    if failed:
        raise MotorError("Offline re-ask self-check failed: " + "; ".join(failed))
    progress(f"Recovery check 1/3 passed ({len(cases)} cases).")
    progress("Recovery check 2/3: offline fault containment.")
    _mock_faults(cancel, report)
    progress("Recovery check 2/3 passed.")
    if seq is None:
        report["live"] = {"skipped": "Not connected in test mode; connect to include the live part."}
        progress("Recovery check 3/3 skipped: connect in test mode to include live read-only polling.")
        return
    driver = seq.driver
    start_count = getattr(driver, "reply_recovery_count", 0)
    start_entries = len(getattr(driver, "reply_recoveries", []))
    live = report["live"] = {"duration_s": RECOVERY_LIVE_SECONDS}
    progress(f"Recovery check 3/3: {RECOVERY_LIVE_SECONDS} s read-only TS/TP polling on the live session.")
    try:
        _endurance(seq, RECOVERY_LIVE_SECONDS, RECOVERY_LIVE_POLL_S, cancel, report)
    finally:
        entries = list(getattr(driver, "reply_recoveries", []))[start_entries:]
        pairs = report.get("endurance", {}).get("verified_pairs", 0)
        live["verified_pairs"] = pairs
        live["recovered_replies"] = getattr(driver, "reply_recovery_count", 0) - start_count
        live["recoveries"] = entries
        live["bad_replies_per_100_pairs"] = (100 * live["recovered_replies"] / pairs) if pairs else None
    progress(f"Recovery check 3/3 passed: {live['verified_pairs']} status/position pairs, "
             f"{live['recovered_replies']} bad replies recovered.")


def _motion_test(seq, kind, cycles, timeout_s, settle_s, cancel, report, progress, on_position, checkpoint) -> None:
    """Validate all targets in mm before dispatching short reciprocal scans."""
    info = seq.driver.info
    if info is None or not info.units_verified or not seq.motion_enabled or seq.limits is None:
        raise MotorSafetyError("Connect with a reviewed motion profile before running a physical test.")
    _check_cancel(cancel)
    initial = seq.snapshot()
    anchor = initial.position_mm
    if anchor is None or not initial.is_ready or initial.is_moving or initial.error_code:
        raise MotorSafetyError("The motor must be at a verified READY position before testing.")
    settings = seq.inspection_settings
    increment = settings.get("SU", 0.0)
    if not info.simulation and increment <= 0:
        raise MotorSafetyError("A verified encoder increment is required for test motion.")
    margin = increment / 2
    conditions = [(0.01, 1.0)] if kind == SHORT_MOVE else [
        (step, dwell) for dwell, step in product(DWELLS, STEP_SIZES)
    ]
    if timeout_s <= settle_s + max(dwell for _, dwell in conditions):
        raise MotorSafetyError("Completion timeout must exceed the settling time plus test dwell.")
    lower, upper = settings.get("SL", TEST_MIN), settings.get("SR", TEST_MAX)
    blocks = report["blocks"] = []
    report["anchor_mm"] = anchor
    report["requested_test_envelope_mm"] = [TEST_MIN, TEST_MAX]
    report["reviewed_limits"] = asdict(seq.limits)
    report["controller_range_mm"] = [settings.get("SL"), settings.get("SR")]
    for step, dwell in conditions:
        tolerance = min(seq.position_tolerance_mm, step / 4)
        if margin >= tolerance:
            raise MotorSafetyError(f"The encoder increment is too large for the {step:g} mm step test.")
        targets = [anchor + step, anchor, anchor - step, anchor] * (1 if kind == SHORT_MOVE else cycles)
        previous = anchor
        for target in targets:
            for bound in (target - margin, target + margin):
                if not max(TEST_MIN, lower) <= bound <= min(TEST_MAX, upper):
                    raise MotorSafetyError("Test targets and encoder rounding must stay inside the test and controller ranges.")
                seq.limits.validate_move(previous, bound)
            previous = target
        blocks.append({"step_mm": step, "extra_dwell_s": dwell, "arrival_tolerance_mm": tolerance,
                       "targets_mm": targets, "steps": [], "worst_observed_tp_s": None})

    original_tolerance = seq.position_tolerance_mm
    try:
        for block in blocks:
            _check_cancel(cancel)
            progress(f"Motor test: {block['step_mm']:g} mm step, {block['extra_dwell_s']:g} s dwell.")
            previous_time = time.monotonic()

            def record(status):
                nonlocal previous_time
                now = time.monotonic()
                index = len(block["steps"])
                block["steps"].append({"target_mm": block["targets_mm"][index],
                                       "position_mm": status.position_mm,
                                       "seconds_since_previous_step": now - previous_time})
                previous_time = now
                on_position(status)

            def sample_latency(_status):
                wire = getattr(seq.driver, "transport_details", {}).get("last_serial_exchange", {})
                elapsed = wire.get("elapsed_s")
                if wire.get("command", "").endswith("TP") and elapsed is not None:
                    block["worst_observed_tp_s"] = max(block["worst_observed_tp_s"] or 0.0, elapsed)

            seq.position_tolerance_mm = block["arrival_tolerance_mm"]
            seq.scan(block["targets_mm"], record, timeout_s=timeout_s,
                     settle_s=settle_s + block["extra_dwell_s"], cancel_event=cancel, on_status=sample_latency)
            checkpoint()
    finally:
        seq.position_tolerance_mm = original_tolerance


def _telemetry_summary(delta: dict, elapsed_s: float) -> dict:
    """Totals plus per-move and per-query averages for one test's serial traffic."""
    queries, moves = delta["queries"], delta["moves"]
    summary = dict(delta)
    summary["rejected_per_1000_queries"] = 1000 * delta["rejected_replies"] / queries if queries else None
    summary["mean_query_s"] = delta["query_s"] / queries if queries else None
    if moves:
        summary["per_move"] = {
            "queries": queries / moves,
            "dispatch_s": delta["move_dispatch_s"] / moves,
            "wall_s": elapsed_s / moves,
        }
    return summary


def run_motor_test(seq, kind, *, seconds, poll_s, cycles, timeout_s, settle_s,
                   cancel, path: str | Path, progress, on_position, options: dict | None = None) -> None:
    """Write a local report with completed work and any abort or raw serial error."""
    report = {
        "schema_version": 1, "report_type": "tc_motor_acceptance_test", "test": kind,
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "identity": asdict(seq.driver.info) if seq is not None and seq.driver.info is not None else None,
        "transport": dict(getattr(seq.driver, "transport_details", {})) if seq is not None else {},
        "outcome": "running",
    }
    save_setup_report(report, path)
    started = time.monotonic()
    problem = None
    driver = getattr(seq, "driver", None)
    recoveries_before = {id(entry) for entry in getattr(driver, "reply_recoveries", []) or []}
    count_before = getattr(driver, "reply_recovery_count", 0)
    telemetry_before = telemetry_snapshot(driver.telemetry) if hasattr(driver, "telemetry") else None
    try:
        _check_cancel(cancel)
        if kind == MOCK_FAULTS:
            _mock_faults(cancel, report)
        elif kind == TRANSPORT_COMPARE:
            run_transport_comparison(options, cancel, report, progress,
                                     checkpoint=lambda: save_setup_report(report, path))
        elif kind == RECOVERY_CHECK:
            _recovery_check(seq, cancel, report, progress)
        elif kind == ENDURANCE:
            if not 1 <= seconds <= 28800 or not 0.05 <= poll_s <= 60:
                raise ValueError("Endurance requires 1–28800 s duration and a 0.05–60 s poll interval.")
            _endurance(seq, seconds, poll_s, cancel, report)
        elif kind in MOTION_TESTS:
            if not isinstance(cycles, int) or not 1 <= cycles <= 30:
                raise ValueError("The test requires 1–30 reciprocal cycles per combination.")
            if kind in RANGE_TESTS:
                run_range_test(seq, kind, cycles, timeout_s, settle_s, cancel, report, progress,
                               on_position, lambda: save_setup_report(report, path), _check_cancel, options)
            else:
                _motion_test(seq, kind, cycles, timeout_s, settle_s, cancel, report,
                             progress, on_position, lambda: save_setup_report(report, path))
        else:
            raise ValueError("Unknown TC motor test.")
        report["outcome"] = "passed"
    except Exception as error:
        problem = error
        report["outcome"] = "cancelled" if isinstance(error, MotionAborted) else "failed"
        report["error"] = str(error)
        report["stop_verification_error"] = str(error.stop_cleanup_error) if hasattr(error, "stop_cleanup_error") else None
        if seq is not None:
            report["stop_latched"] = seq.stop_requested
            report["communication_uncertain"] = seq.communication_uncertain
            report["last_transport_evidence"] = dict(getattr(seq.driver, "transport_details", {}))
    report["elapsed_s"] = time.monotonic() - started
    if driver is not None and hasattr(driver, "reply_recovery_count"):
        # The "transport" block above is a snapshot from the start; record the
        # bad replies that were re-asked while this test itself ran.
        if telemetry_before is not None:
            report["telemetry_during_test"] = _telemetry_summary(
                telemetry_delta(driver.telemetry, telemetry_before), report["elapsed_s"])
        report["reply_recoveries_during_test"] = {
            "recovered": driver.reply_recovery_count - count_before,
            "entries": [entry for entry in driver.reply_recoveries if id(entry) not in recoveries_before],
        }
    try:
        save_setup_report(report, path)
    except OSError as save_error:
        if problem is not None:
            raise MotorError(f"{problem}\nTest report could not be updated: {save_error}") from problem
        raise
    if problem is not None:
        raise problem
