"""Offline checks of the per-step serial budget, readback freshness and telemetry."""

import json
from pathlib import Path
from threading import Event

import pytest

from hhg_control.tc_motor import range_tests
from hhg_control.tc_motor.drivers.base import MotorSafetyError
from hhg_control.tc_motor.drivers.smc100 import SafetyProfile, SMC100Motor
from hhg_control.tc_motor.recovery_selftest import _ScriptedLine
from hhg_control.tc_motor.scan_test import run_motor_test
from hhg_control.tc_motor.sequencer import MotorSequencer
from hhg_control.tc_motor.transport_compare import TRANSPORT_COMPARE

PROFILE = Path(range_tests.__file__).parent / "profiles" / "TC_motor_LTA-HS_COM21_profile.json"
LAB_REPLIES = {"VE": "SMC_CC - Controller-driver version  3. 1. 2", "SU?": "3.53932e-05",
               "VA?": "5", "AC?": "20", "SL?": "0", "SR?": "50", "TP": "24.6"}


def lab_driver():
    line = _ScriptedLine()
    line.replies.update(LAB_REPLIES)
    driver = SMC100Motor("COM21", profile=SafetyProfile.from_json(PROFILE), transport_factory=lambda: line)
    driver.connect()
    return driver, line


def scan(driver, targets):
    seq = MotorSequencer(driver, poll_interval_s=0.001)
    return seq.scan(targets, lambda status: status.position_mm, timeout_s=5)


def test_steady_state_step_uses_seven_queries_and_fresh_position_reads():
    driver, line = lab_driver()
    before = driver.telemetry["queries"], driver.telemetry["by_command"].get("TP", {}).get("queries", 0)
    targets = [round(24.6 + 0.001 * i, 6) for i in range(1, 21)]
    points = scan(driver, targets)
    queries = driver.telemetry["queries"] - before[0]
    tp_reads = driver.telemetry["by_command"]["TP"]["queries"] - before[1]
    assert [p.measurement for p in points] == pytest.approx(targets)
    # Fresh pre-move TS/TP, TE after PA, two agreeing TS/TP readings at arrival.
    assert queries <= 7 * len(targets) + 2  # +2: the scan's one initial READY check
    assert tp_reads >= 3 * len(targets)
    assert driver.telemetry["settings_checks"] == 0
    assert driver.telemetry["settings_checks_skipped"] == len(targets)
    assert driver.telemetry["moves"] == len(targets)


def test_settings_and_identity_are_rechecked_periodically_and_catch_changes(monkeypatch):
    monkeypatch.setattr(SMC100Motor, "SETTINGS_RECHECK_MOVES", 5)
    driver, line = lab_driver()
    scan(driver, [24.601, 24.602, 24.603, 24.604, 24.605])
    assert driver.telemetry["settings_checks"] == 0
    line.replies["SR?"] = "30"  # A changed controller limit must be found at the next re-check.
    line.writes.clear()
    with pytest.raises(MotorSafetyError):
        scan(driver, [24.606])
    assert not any(w.startswith("1PA") for w in line.writes)
    assert not driver.motion_enabled


def test_stop_and_faults_force_a_full_recheck_before_the_next_move():
    driver, line = lab_driver()
    scan(driver, [24.601])
    driver.stop()
    driver.acknowledge_stop()
    assert driver._settings_check_due()
    driver._mark_settings_verified()
    driver._fail("synthetic fault")
    assert driver._settings_check_due()


def test_report_records_transaction_telemetry_and_per_move_breakdown(tmp_path):
    driver, _ = lab_driver()
    seq = MotorSequencer(driver, poll_interval_s=0.001)
    path = tmp_path / "experiment.json"
    run_motor_test(seq, range_tests.EXPERIMENT, seconds=0, poll_s=0, cycles=1, timeout_s=5, settle_s=0,
                   cancel=Event(), path=path, progress=lambda _m: None, on_position=lambda _s: None,
                   options={"start_mm": 24.6, "end_mm": 24.62, "step_mm": 0.002, "dwell_s": 0, "sweeps": 1})
    report = json.loads(path.read_text(encoding="utf-8"))
    telemetry = report["telemetry_during_test"]
    assert report["outcome"] == "passed"
    assert telemetry["moves"] >= 10 and telemetry["queries"] > 0
    assert telemetry["writes"]["PA"] == telemetry["moves"]
    assert telemetry["rejected_replies"] == 0 and telemetry["reask_attempts"] == 0
    assert telemetry["per_move"]["queries"] <= 8
    assert set(telemetry["by_command"]) >= {"TS", "TP", "TE"}
    assert report["transport"]["telemetry"]["queries"] >= 0


def test_rejected_replies_and_reasks_are_counted():
    driver, line = lab_driver()
    line.bad["TS"] = 2
    driver.persistent_status()
    assert driver.telemetry["rejected_replies"] == 2
    assert driver.telemetry["reask_attempts"] == 2
    assert driver.telemetry["by_command"]["TS"]["rejected"] == 2
    assert driver.telemetry["unrecovered_queries"] == 0


def test_transport_comparison_alternates_blocks_and_summarises(tmp_path, monkeypatch):
    from hhg_control.tc_motor import transport_compare
    made = []

    def factory(resource, axis, transport):
        line = _ScriptedLine()
        line.replies.update(LAB_REPLIES)
        if transport == "serial":
            line.corrupt_every = 4  # The native path is given some slips in this synthetic run.
        made.append(transport)
        return SMC100Motor(resource, axis=axis, transport_factory=lambda: line)

    monkeypatch.setattr(transport_compare, "_default_motor_factory", factory)
    path = tmp_path / "compare.json"
    run_motor_test(None, TRANSPORT_COMPARE, seconds=0, poll_s=0, cycles=1, timeout_s=0, settle_s=0,
                   cancel=Event(), path=path, progress=lambda _m: None, on_position=lambda _s: None,
                   options={"resource": "COM21", "axis": 1, "block_s": 0.2, "blocks_per_transport": 2,
                            "poll_s": 0.0})
    report = json.loads(path.read_text(encoding="utf-8"))
    summary = report["comparison"]["summary"]
    assert made == ["visa", "serial", "visa", "serial"]
    assert report["outcome"] == "passed"
    assert summary["visa"]["pairs"] > 0 and summary["serial"]["pairs"] > 0
    assert summary["visa"]["rejected_replies"] == 0 and summary["serial"]["rejected_replies"] > 0
    assert summary["serial"]["unrecovered_queries"] == 0
