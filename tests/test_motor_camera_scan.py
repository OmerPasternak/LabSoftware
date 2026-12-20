"""Offline tests for stop-and-go TC motor + camera scans and their per-step metadata."""

import json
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
    # One report file per benchmark: no CSV or separate summary.
    assert sorted(p.name for p in (tmp_path / "bench").iterdir() if p.is_file()) == ["benchmark_report.json"]
    assert result["report"] == str(tmp_path / "bench" / "benchmark_report.json")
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
    report = json.loads((tmp_path / "bench" / "benchmark_report.json").read_text(encoding="utf-8"))
    assert report["state"] == "stopped" and len(report["runs"]) == 1 and len(report["steps"]) == 2
    motor.disconnect()
    camera.close()


def test_benchmark_report_has_per_step_timing_breakdown_in_one_matlab_readable_json(tmp_path):
    from hhg_control.camera.drivers.base_camera import TriggerMode
    from hhg_control.scan.benchmark import STAT_KEYS, BenchmarkConfig, run_benchmark

    camera, manager = _camera(tmp_path)
    motor = _motor()
    config = BenchmarkConfig(start_mm=5.0, step_sizes_mm=(0.01,), exposures_s=(0.001,), frames_per_step=(8,),
                             steps_per_run=3, settle_s=0.0, trigger_modes=(TriggerMode.AUTO_SEQUENCE,))
    result = run_benchmark(manager, motor, config, tmp_path / "bench")
    text = (tmp_path / "bench" / "benchmark_report.json").read_text(encoding="utf-8")
    assert "NaN" not in text and "Infinity" not in text  # MATLAB jsondecode: non-finite values are null
    report = json.loads(text)
    assert set(report) >= {"settings", "runs", "run_timing_stats", "steps", "definitions"}
    steps = report["steps"]
    assert [(s["run"], s["step"]) for s in steps] == [(1, 1), (1, 2), (1, 3)]
    assert len({tuple(s) for s in steps}) == 1  # same fields in every row -> MATLAB struct array
    for step in steps:
        for key in ("motor_travel_s", "motor_confirm_s", "camera_setup_s", "hdf5_open_and_setup_s",
                    "record_call_s", "first_frame_wait_s", "post_readback_s", "close_and_handoff_s",
                    "step_total_s", "recording_s", "hdf5_write_MBps", "reader_queue_peak_pct"):
            assert step[key] is not None and step[key] >= 0, key
        assert step["motor_status_polls"] >= 2
        assert step["frames_written"] == 8 and step["complete"]
        # The parts never exceed the whole step.
        assert step["move_confirm_settle_s"] + step["camera_setup_s"] <= step["step_total_s"]
    assert steps[0]["gap_to_next_step_s"] >= 0 and steps[-1]["gap_to_next_step_s"] is None
    # The mock has no vendor recorder: record() parts are null, but present in every row.
    assert all(s["record_arm_s"] is None and s["record_sdk_calls"] == "" for s in steps)
    run = report["runs"][0]
    assert run["roi"] == [1024, 1072, 1536, 1088] and run["frame_bytes"] == 512 * 16 * 2
    assert run["total_GB"] == pytest.approx(3 * 8 * 512 * 16 * 2 / 1e9)
    stats = report["run_timing_stats"][0]
    assert set(stats) == {"run", *STAT_KEYS}
    assert set(stats["motor_travel_s"]) == {"n", "mean", "median", "p95", "max"}
    assert stats["motor_travel_s"]["n"] == 3
    # Nothing new in the raw data files: the timing lives only in the report.
    with h5py.File(next((tmp_path / "bench").rglob("*.h5")), "r") as h5f:
        assert not any("record_call" in key or "status_polls" in key for key in h5f.attrs)
    assert result["preset"] == "benchmark"
    motor.disconnect()
    camera.close()


def test_step_timing_splits_record_into_the_vendor_calls():
    from hhg_control.scan.motor_scan import step_timing

    calls = [("sdk", "arm_camera", 0.18), ("rec", "stop_record", 0.002), ("rec", "delete", 0.01),
             ("sdk", "get_roi", 0.001), ("rec", "create", 0.004), ("rec", "init", 0.15),
             ("rec", "start_record", 0.02)]
    camera_timing = {"record_called_ns": 1_000_000_000, "record_returned_ns": 1_400_000_000,
                     "first_frame_ns": 1_400_500_000, "record_sdk_calls": calls, "fifo_bytes": 268_435_456}
    timing = step_timing({}, camera_timing, {}, {})
    assert timing["record_call_s"] == pytest.approx(0.4)
    assert timing["record_arm_s"] == pytest.approx(0.18)
    assert timing["record_old_recorder_s"] == pytest.approx(0.012)
    assert timing["record_create_s"] == pytest.approx(0.004)
    assert timing["record_init_s"] == pytest.approx(0.15)
    assert timing["record_start_s"] == pytest.approx(0.02)
    assert timing["record_other_sdk_s"] == pytest.approx(0.001)
    assert timing["record_unlogged_s"] == pytest.approx(0.4 - 0.367)
    assert timing["record_sdk_call_count"] == 7
    assert timing["record_sdk_calls"].startswith("sdk.arm_camera 0.180; rec.stop_record 0.002")
    assert timing["record_fifo_bytes"] == 268_435_456
    # Not measured (mock camera): same keys, NaN / empty.
    empty = step_timing({}, {}, {}, {})
    assert set(empty) == set(timing)
    assert math.isnan(empty["record_arm_s"]) and empty["record_sdk_calls"] == ""
    assert empty["record_fifo_bytes"] == -1


def test_long_scan_preset_estimate_and_disk_check(tmp_path, monkeypatch):
    from hhg_control.camera.drivers.base_camera import TriggerMode
    import hhg_control.scan.benchmark as benchmark

    config = benchmark.long_scan_config(5.0, 0.01, 0.002, approach_mm=0.05)
    assert config.preset == "long_scan" and config.report_name == "long_scan_report.json"
    assert config.steps_per_run == 40 and [r["frames"] for r in config.runs] == [5000]
    assert config.trigger_modes == (TriggerMode.AUTO_SEQUENCE,)
    assert config.extent_mm() == (pytest.approx(4.95), pytest.approx(5.39))
    roi = (0, 0, 2560, 2160)
    estimate = benchmark.estimate_benchmark(config, roi)
    assert estimate["total_frames"] == 200_000
    assert estimate["total_GB"] == pytest.approx(200_000 * 2560 * 2160 * 2 / 1e9)  # ~2.2 TB at full sensor
    assert estimate["duration_is_lower_bound"]
    assert estimate["duration_s"] == pytest.approx(200_000 * 0.002 + 40 * benchmark.ESTIMATE_OVERHEAD_PER_STEP_S)
    measured = benchmark.estimate_benchmark(config, roi, recording_fps=100.0)
    assert not measured["duration_is_lower_bound"] and measured["duration_s"] > estimate["duration_s"]
    monkeypatch.setattr(benchmark.shutil, "disk_usage", lambda _p: type("U", (), {"free": 1200})())
    assert benchmark.free_space_check(tmp_path, 1000) == (True, 1200)
    assert benchmark.free_space_check(tmp_path, 1001) == (False, 1200)


def test_long_scan_runs_one_run_and_writes_its_own_report(tmp_path, monkeypatch):
    import hhg_control.scan.benchmark as benchmark

    monkeypatch.setattr(benchmark, "LONG_SCAN_STEPS", 3)
    monkeypatch.setattr(benchmark, "LONG_SCAN_FRAMES", 4)
    camera, manager = _camera(tmp_path)
    motor = _motor()
    config = benchmark.long_scan_config(5.0, 0.01, 0.001, settle_s=0.0, approach_mm=0.02)
    result = benchmark.run_benchmark(manager, motor, config, tmp_path / "long")
    assert result["state"] == "complete" and len(result["steps"]) == 3
    assert (tmp_path / "long" / "long_scan_report.json").is_file()
    text = benchmark.format_long_scan(result)
    assert "effective" in text and "travel" in text and "record()" in text
    motor.disconnect()
    camera.close()
