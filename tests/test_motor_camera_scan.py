"""Offline tests for stop-and-go TC motor + camera scans and their per-step metadata."""

import math

import h5py
import pytest

from hhg_control.camera.drivers.mock_camera import MockPcoCamera
from hhg_control.camera.sequencer.scan_manager import CameraScanManager
from hhg_control.scan.motor_scan import MotorScanPlan, preflight_motor_scan, run_motor_camera_scan
from hhg_control.scan.phase_tests import PHASE1_CASES, SIMULATED_SCAN_MOTOR_LIMITS, run_phase1
from hhg_control.scan.scan_report import format_summary, summarize_motor_scan
from hhg_control.tc_motor.drivers.base import MotorLimits, MotorSafetyError
from hhg_control.tc_motor.drivers.mock import MockMotor
from hhg_control.tc_motor.sequencer import MotorSequencer

SU = 3.53932e-05  # the lab stage's encoder increment, mm


def _camera(tmp_path):
    camera = MockPcoCamera()
    camera.connect()
    camera.set_exposure_time(0.001)
    camera.set_roi((1024, 1072, 1536, 1088))
    return camera, CameraScanManager(camera, tmp_path, writer_queue_byte_budget=64 * 2**20,
                                     writer_memory_reserve_bytes=0)


def _motor(limits=SIMULATED_SCAN_MOTOR_LIMITS, position=5.0, encoder_increment_mm=0.0):
    sequencer = MotorSequencer(
        MockMotor(limits, initial_position_mm=position, encoder_increment_mm=encoder_increment_mm),
        poll_interval_s=0.01)
    sequencer.connect()
    return sequencer


def test_plan_validates_inputs_and_rounds_setpoints():
    plan = MotorScanPlan(start_mm=0.1, step_mm=0.05, num_steps=4, frames_per_step=10)
    assert plan.setpoint(3) == 0.25  # 0.1 + 3 * 0.05 is 0.25000000000000006 unrounded
    assert plan.approach_point(0) == pytest.approx(0.05)
    assert MotorScanPlan(5, -0.01, 2, 1).approach_point(1) == pytest.approx(5.04)
    assert MotorScanPlan(5, 0.01, 2, 1, approach_mm=0).approach_point(0) is None
    for bad in ({"num_steps": 0}, {"frames_per_step": 1.5}, {"settle_s": -1}, {"start_mm": math.nan}):
        with pytest.raises(ValueError):
            MotorScanPlan(**{"start_mm": 1, "step_mm": 0.1, "num_steps": 2, "frames_per_step": 1, **bad})


def test_preflight_rejects_unsafe_paths_before_any_motion():
    motor = _motor(MotorLimits(0.1, 40.0, 5.0, 20.0, 2.0), position=5.0)
    dispatched = []
    original = motor.driver.move_to
    motor.driver.move_to = lambda target: (dispatched.append(target), original(target))
    with pytest.raises(MotorSafetyError):  # last setpoint beyond 40 mm
        preflight_motor_scan(motor, MotorScanPlan(39.0, 0.5, 4, 1))
    with pytest.raises(MotorSafetyError):  # first move exceeds the 2 mm per-move limit
        preflight_motor_scan(motor, MotorScanPlan(10.0, 0.01, 2, 1))
    with pytest.raises(MotorSafetyError):  # approach point below the 0.1 mm minimum
        preflight_motor_scan(motor, MotorScanPlan(0.12, 0.01, 2, 1, approach_mm=0.05))
    assert dispatched == []
    motor.disconnect()
    with pytest.raises(MotorSafetyError):
        preflight_motor_scan(motor, MotorScanPlan(5.0, 0.01, 2, 1))


def test_preflight_refuses_setpoints_within_half_a_count_of_a_limit():
    motor = _motor(MotorLimits(0.1, 40.0, 5.0, 20.0, 39.9), position=39.0, encoder_increment_mm=SU)
    dispatched = []
    original = motor.driver.move_to
    motor.driver.move_to = lambda target: (dispatched.append(target), original(target))
    with pytest.raises(MotorSafetyError, match="step 3"):  # ends exactly at 40.0 mm
        preflight_motor_scan(motor, MotorScanPlan(39.8, 0.1, 3, 1, approach_mm=0))
    preflight_motor_scan(motor, MotorScanPlan(39.7, 0.1, 3, 1, approach_mm=0))  # ends at 39.9
    preflight_motor_scan(motor, MotorScanPlan(39.7, 0.0999, 3, 1, approach_mm=0))
    with pytest.raises(MotorSafetyError, match="step 1"):  # starts exactly at 0.1 mm
        preflight_motor_scan(motor, MotorScanPlan(0.1, 0.1, 2, 1, approach_mm=0), 0)
    with pytest.raises(MotorSafetyError, match="approach point"):
        preflight_motor_scan(motor, MotorScanPlan(0.2, 0.1, 2, 1, approach_mm=0.1))
    assert dispatched == [] and motor.motion_enabled and not motor.stop_requested
    motor.disconnect()


def test_preflight_accepts_just_inside_the_limits():
    motor = _motor(MotorLimits(0.1, 40.0, 5.0, 20.0, 39.9), position=0.2, encoder_increment_mm=SU)
    preflight_motor_scan(motor, MotorScanPlan(0.1001, 0.1, 2, 1, approach_mm=0))
    motor.disconnect()
    motor = _motor(MotorLimits(0.1, 40.0, 5.0, 20.0, 39.9), position=39.5, encoder_increment_mm=SU)
    preflight_motor_scan(motor, MotorScanPlan(39.9999, -0.1, 2, 1, approach_mm=0))
    motor.disconnect()


def test_per_step_metadata_is_saved_and_summarized(tmp_path):
    camera, manager = _camera(tmp_path)
    motor = _motor()
    plan = MotorScanPlan(5.0, -0.01, 3, 6, settle_s=0.0, approach_mm=0.02)
    rows = list(run_motor_camera_scan(manager, motor, plan, experiment_name="Meta",
                                      motor_source="simulated"))
    assert [row[1] for row in rows] == [5.0, 4.99, 4.98]
    assert motor.snapshot().position_mm == pytest.approx(4.98)
    with h5py.File(rows[0][2], "r") as h5f:
        a = h5f.attrs
        assert a["complete"] and a["motor_source"] == "simulated"
        assert a["motor_setpoint_mm"] == 5.0
        assert a["motor_approach_position_mm"] == pytest.approx(5.02)  # approached from above
        assert a["motor_approach_direction"] == -1.0
        assert a["motor_position_before_acquisition_mm"] == pytest.approx(5.0, abs=1e-3)
        assert a["motor_drift_during_acquisition_mm"] == 0 and not a["motor_drift_exceeded"]
        assert a["timing_motor_move_started_perf_ns"] < a["timing_motor_ready_perf_ns"] \
            < a["timing_acquisition_finished_perf_ns"]
        assert h5f["images"].shape[0] == 6
    summary = summarize_motor_scan(row[2] for row in rows)
    assert summary["steps"] == 3 and summary["frames"] == 18 and summary["all_complete"]
    assert summary["average_fps"] > 0 and summary["steps_drift_flagged"] == 0
    assert "Average FPS" in format_summary(summary)
    motor.disconnect()
    camera.close()


def test_actuator_metadata_is_refused_with_continuous_recording(tmp_path):
    camera, manager = _camera(tmp_path)
    with pytest.raises(ValueError, match="gated"):
        next(manager.execute_scan("X", "p", 0, 1, 2, 1, continuous=True, step_attrs=lambda s, v: {}))
    with pytest.raises(ValueError, match="may not replace"):
        manager._acquire_and_save_step("X", 0, "p", 0.0, 1, run_id="r", batch_size=1,
                                       queue_batches=1, abort_check=None,
                                       extra_attrs={"exposure_time_s": 1.0})
    camera.close()


def test_phase1_offline_cases_all_pass(tmp_path):
    report = run_phase1(tmp_path)
    assert [case["case"] for case in report["cases"]] == list(PHASE1_CASES)
    failures = [case for case in report["cases"] if not case["passed"]]
    assert not failures, failures
    assert report["mode"] == "MOCK_ONLY"


def test_lab_profile_is_the_single_safety_source():
    from hhg_control.tc_motor.drivers.smc100 import HARD_TRAVEL_MM
    from hhg_control.tc_motor.lab_settings import LAB_PROFILE_PATH, MOTOR_SETTLE_S, load_lab_profile

    profile = load_lab_profile()
    assert LAB_PROFILE_PATH.is_file()
    assert profile.limits.min_position_mm >= HARD_TRAVEL_MM[0]
    assert profile.limits.max_position_mm <= HARD_TRAVEL_MM[1]
    assert MotorScanPlan(1.0, 0.1, 2, 1).settle_s == MOTOR_SETTLE_S


def test_each_measurement_gets_a_new_named_folder(tmp_path):
    from hhg_control.camera.sequencer.scan_manager import new_measurement_folder

    first = new_measurement_folder(tmp_path, "Delay scan/A")
    second = new_measurement_folder(tmp_path, "Delay scan/A")
    assert first.name == "Delay_scan_A" and second.name == "Delay_scan_A_2"
    assert first.is_dir() and second.is_dir()


def test_benchmark_runs_every_combination_and_restores_camera(tmp_path):
    from hhg_control.camera.drivers.base_camera import TriggerMode
    from hhg_control.scan.benchmark import BenchmarkConfig, best_row, run_benchmark

    camera, manager = _camera(tmp_path)
    motor = _motor()
    config = BenchmarkConfig(start_mm=5.0, step_sizes_mm=(0.0, 0.01), exposures_s=(0.001,),
                             frames_per_step=(2, 4), steps_per_run=2, settle_s=0.0, approach_mm=0.02,
                             trigger_modes=(TriggerMode.AUTO_SEQUENCE, TriggerMode.EXTERNAL_EXPOSURE_START))
    assert len(config.runs) == 8 and config.total_frames == 2 * 2 * (2 + 4) * 2
    assert config.extent_mm() == (pytest.approx(4.98), pytest.approx(5.01))
    seen = []
    result = run_benchmark(manager, motor, config, tmp_path / "bench", on_run_done=lambda i, row: seen.append(i))
    assert result["state"] == "complete" and seen == list(range(8))
    assert [row["status"] for row in result["rows"]] == ["ok"] * 8
    assert {row["trigger"] for row in result["rows"]} == {"free", "triggered"}
    assert all(row["average_fps"] > 0 for row in result["rows"])
    # The mock camera returns each step's frames in one batch, so its recording
    # time is ~0 and efficiency is often NaN (depends on the runner's clock).
    # Check best_row's rule here; test_best_row_* pins it deterministically.
    finite = [r for r in result["rows"] if math.isfinite(r["efficiency_pct"])]
    best = best_row(result["rows"])
    assert best is (max(finite, key=lambda r: r["efficiency_pct"]) if finite else None)
    assert (tmp_path / "bench" / "benchmark_results.csv").is_file()
    assert len(list((tmp_path / "bench").rglob("*.h5"))) == 16
    assert camera.get_exposure_time() == pytest.approx(0.001)
    assert manager.get_trigger_mode() == TriggerMode.AUTO_SEQUENCE
    assert manager.storage_dir == tmp_path
    motor.disconnect()
    camera.close()


def test_best_row_picks_highest_finite_efficiency_among_successful_runs():
    from hhg_control.scan.benchmark import best_row

    rows = [{"status": "ok", "efficiency_pct": 40.0}, {"status": "ok", "efficiency_pct": math.nan},
            {"status": "error: TimeoutError: x", "efficiency_pct": 90.0}, {"status": "ok", "efficiency_pct": 55.0}]
    assert best_row(rows) is rows[3]
    assert best_row([{"status": "ok", "efficiency_pct": math.nan}]) is None
    assert best_row([]) is None


def test_benchmark_stop_keeps_partial_results(tmp_path):
    from hhg_control.scan.benchmark import BenchmarkConfig, run_benchmark

    camera, manager = _camera(tmp_path)
    motor = _motor()
    config = BenchmarkConfig(start_mm=5.0, step_sizes_mm=(0.0, 0.01, 0.02), exposures_s=(0.001,),
                             frames_per_step=(2,), steps_per_run=2, settle_s=0.0, approach_mm=0.0,
                             trigger_modes=(__import__("hhg_control.camera.drivers.base_camera",
                                                       fromlist=["TriggerMode"]).TriggerMode.AUTO_SEQUENCE,))
    stop = {"now": False}
    result = run_benchmark(manager, motor, config, tmp_path / "bench", abort_check=lambda: stop["now"],
                           on_run_done=lambda i, row: stop.update(now=True))
    assert result["state"] == "stopped" and len(result["rows"]) == 1
    assert (tmp_path / "bench" / "benchmark_results.csv").read_text(encoding="utf-8").count("\n") == 2
    motor.disconnect()
    camera.close()
