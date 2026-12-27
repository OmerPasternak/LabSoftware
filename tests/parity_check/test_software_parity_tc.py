"""Tests for the TC scan part and the window of the LabVIEW vs new-software check (synthetic data only)."""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import h5py
import numpy as np
import pytest

from parity_check import software_parity as parity
from parity_check import software_parity_parts as parts
from parity_check import software_parity_tc as tc
from tests.fakes.triggered_camera import encode_bcd_timestamp

HEIGHT, WIDTH = 12, 160
PEAKS_X = (25, 60, 95, 130)
DEPTHS = (0.30, 0.10, 0.35, 0.15)
PERIOD_UM = 5.8
STEPS, STEP_MM, START_MM = 60, 0.001, 26.7
DARK_LEVEL = 100.0
TAIL = "_TCD0000000000"  # 14 characters after the position, as ShowScanGUI expects


def _when(minute: float) -> datetime:
    return datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc) + timedelta(minutes=minute)


def _images(rng, position_mm: float, count: int, *, period_um=PERIOD_UM, depth=1.0, shift_um=0.0,
            brightness=1.0, light=True) -> np.ndarray:
    """``count`` float images [image, y, x] at one motor position; each harmonic has its own phase."""
    y, x = np.arange(HEIGHT)[:, None], np.arange(WIDTH)[None, :]
    images = np.full((count, HEIGHT, WIDTH), DARK_LEVEL)
    if light:
        for number, (peak, modulation) in enumerate(zip(PEAKS_X, DEPTHS)):
            phase = 2 * np.pi * ((position_mm - START_MM) * 1000 - shift_um) / period_um + number
            shape = np.exp(-((x - peak) ** 2) / (2 * 3.0 ** 2) - ((y - 6) ** 2) / (2 * 2.5 ** 2))
            strength = brightness * 2000 * (1 - 0.15 * number) * (1 + depth * modulation * np.cos(phase))
            images += strength * shape * rng.normal(1.0, 0.02, count)[:, None, None]
    return images + rng.normal(0.0, 2.0, images.shape)


def _labview_scan(folder: Path, minute: float, *, sum_of: int = 20, steps: int = STEPS, names=None, down=False,
                  **signal) -> Path:
    """One summed image per position; the header is .tcs and the position is in the file name."""
    folder.mkdir(parents=True)
    (folder / "scan.tcs").write_text(f"header\n{WIDTH}_{HEIGHT}\n")
    rng = np.random.default_rng(int(minute))
    for step in range(steps):
        position = START_MM + step * STEP_MM
        image = np.rint(_images(rng, position, 4, **signal).mean(axis=0) * sum_of)
        name = names(step, position) if names else f"scan_{position:.3f}{TAIL}"
        path = folder / f"{name}.bin"
        image.astype(">u4").tofile(path)
        order = steps - step if down else step
        stamp = _when(minute).timestamp() + order
        os.utime(path, (stamp, stamp))
    return folder


def _new_scan(folder: Path, minute: float, *, frames: int = 4, steps: int = STEPS, step_mm: float = STEP_MM,
              step_attributes=None, lose_frame_at: int | None = None, **signal) -> Path:
    """One .h5 file per position, with the motor attributes the scan software writes."""
    folder.mkdir(parents=True)
    rng = np.random.default_rng(1000 + int(minute))
    for step in range(steps):
        position = START_MM + step * step_mm
        images = np.rint(_images(rng, position, frames, **signal)).astype(np.uint16)
        for index in range(frames):  # the camera is started again at every position: the counter restarts
            counter = index + 1 + (step == lose_frame_at and index >= 2)
            images[index, 0, :14] = encode_bcd_timestamp(counter, 10 ** 14 + step * 10 ** 6 + counter * 1000)
        with h5py.File(folder / f"file_{step:04d}.h5", "w") as h5:
            h5.create_dataset("images", data=images)
            h5.attrs.update(schema_version="2.0", complete=True, frames_written=frames, num_frames=frames,
                            run_id=folder.name, scan_step_index=step, scan_parameter_value=position,
                            exposure_time_s=0.001, motor_setpoint_mm=position,
                            motor_position_before_acquisition_mm=position + 0.0002, motor_drift_exceeded=False,
                            acquisition_timestamp_utc_iso8601=_when(minute).isoformat())
            h5.attrs.update((step_attributes or {}).get(step, {}))
            h5.create_dataset("frame_metadata/json", data=[json.dumps({"frame_id": i}) for i in range(frames)],
                              dtype=h5py.string_dtype("utf-8"))
    return folder


def _run(tmp_path: Path, labview: list[Path], new: list[Path], darks=(), **options) -> dict:
    recordings = [r for path in labview for r in parts.find_recordings(path, parity.LABVIEW)]
    recordings += [r for path in new for r in parts.find_recordings(path, parity.NEW)]
    options.setdefault("make_figures", False)
    return parts.run_part("tc-scan", recordings, darks, options=parity.ParityOptions(**options), log=lambda *_: None)


def _verdicts(results: dict) -> dict[str, str]:
    return {check["check"]: check["verdict"] for check in results["checks"]}


# --- whole scans ----------------------------------------------------------------

def test_matching_scans_pass_with_summed_labview_images(tmp_path):
    labview = [_labview_scan(tmp_path / "p", 0), _labview_scan(tmp_path / "r", 20)]
    results = _run(tmp_path, labview, [_new_scan(tmp_path / "q", 10)], make_figures=True)
    assert results["overall"] == parity.PASS, results["checks"]
    periods = [row for row in results["metrics"] if row["metric"] == "tc_period_um"]
    assert len(periods) == len(PEAKS_X)
    assert all(row["new_mean"] == pytest.approx(PERIOD_UM, rel=0.02) for row in periods)
    output = Path(results["output_dir"])
    assert output.name.startswith("parity_report_tc_scan_") and output.parent == tmp_path
    page = (output / "report.html").read_text(encoding="utf-8")
    for name in ("raw_tc_maps.png", "raw_tc_graphs.png", "raw_tc_images.png", "tc_oscillation_fits.png"):
        assert name in page and (output / "figures" / name).is_file()
    with h5py.File(output / "raw_look.h5", "r") as h5:
        assert sorted(h5) == ["scan_01_labview", "scan_02_new", "scan_03_labview"]
        np.testing.assert_allclose(h5["scan_01_labview/motor_position_mm"][:], START_MM + STEP_MM * np.arange(STEPS))
        first = np.fromfile(tmp_path / "p" / f"scan_{START_MM:.3f}{TAIL}.bin", dtype=">u4").reshape(HEIGHT, WIDTH)
        np.testing.assert_array_equal(h5["scan_01_labview/first_image"][:], first)
        np.testing.assert_allclose(h5["scan_01_labview/counts_by_column"][0], first[1:].sum(axis=0))
    stored = json.loads((output / "results.json").read_text(encoding="utf-8"))
    assert stored["overall"] == parity.PASS


def test_depth_does_not_depend_on_labview_summing_once_darks_are_subtracted(tmp_path):
    rng = np.random.default_rng(5)
    dark_lv = tmp_path / "x"  # a summed LabVIEW dark, without any motor position
    dark_lv.mkdir()
    (dark_lv / "any.txt").write_text(f"{WIDTH}_{HEIGHT}\n")
    np.rint(_images(rng, 0, 4, light=False).mean(axis=0) * 20).astype(">u4").tofile(dark_lv / "one.bin")
    dark_new = _new_scan(tmp_path / "y", 3, steps=2, light=False)
    darks = parts.find_recordings(dark_lv, parity.LABVIEW) + parts.find_recordings(dark_new, parity.NEW)
    results = _run(tmp_path, [_labview_scan(tmp_path / "p", 0)], [_new_scan(tmp_path / "q", 10)], darks)
    assert results["dark_subtracted"] is True
    depths = {row["label"]: row for row in results["metrics"] if row["metric"] == "tc_depth"}
    for row, true in zip(depths.values(), DEPTHS):
        assert row["labview_mean"] == pytest.approx(true, abs=0.02)
        assert row["new_mean"] == pytest.approx(true, abs=0.02)


def test_wrong_motor_step_shows_in_the_positions_and_the_period(tmp_path):
    # The new software believes it moved 1 um per step but moved 1.1 um.
    results = _run(tmp_path, [_labview_scan(tmp_path / "p", 0)],
                   [_new_scan(tmp_path / "q", 10, period_um=PERIOD_UM / 1.1)])
    assert _verdicts(results)["Oscillation period"] == parity.DIFFERENT  # no repeat needed: drift cannot do this
    assert _verdicts(results)["Motor positions"] == parity.PASS
    commanded = _run(tmp_path, [tmp_path / "p"], [_new_scan(tmp_path / "s", 20, step_mm=0.0011)])
    assert _verdicts(commanded)["Motor positions"] == parity.FAIL and commanded["overall"] == parity.DIFFERENT


def test_weaker_or_shifted_oscillation_needs_a_repeat_to_blame_the_software(tmp_path):
    first, last = _labview_scan(tmp_path / "p", 0), _labview_scan(tmp_path / "r", 20)
    new = _new_scan(tmp_path / "q", 10, depth=0.3, shift_um=1.5)
    once = _run(tmp_path, [first], [new])
    assert _verdicts(once)["Oscillation depth"] == _verdicts(once)["Shift along the motor axis"] == parity.INCONCLUSIVE
    again = _run(tmp_path, [first, last], [new])
    assert _verdicts(again)["Oscillation depth"] == _verdicts(again)["Shift along the motor axis"] == parity.DIFFERENT
    shifts = [row["delta"] for row in again["metrics"] if row["metric"] == "tc_shift_um"]
    assert shifts == pytest.approx([1.5] * len(shifts), abs=0.3)


def test_a_harmonic_that_is_flat_in_one_program_does_not_drop_out(tmp_path, monkeypatch):
    labview = [_labview_scan(tmp_path / "p", 0), _labview_scan(tmp_path / "r", 20)]
    monkeypatch.setitem(globals(), "DEPTHS", (0.0, *DEPTHS[1:]))  # the first harmonic stops oscillating
    results = _run(tmp_path, labview, [_new_scan(tmp_path / "q", 10)])
    assert _verdicts(results)["Oscillation"] == parity.PASS  # the other three still do
    assert _verdicts(results)["Oscillation depth"] == parity.DIFFERENT and results["overall"] == parity.DIFFERENT
    depth = {row["label"]: row for row in results["metrics"] if row["metric"] == "tc_depth"}
    assert len(depth) == len(PEAKS_X)
    assert depth["P01"]["verdict"] == parity.DIFFERENT and depth["P01"]["new_mean"] < 0.02


def test_a_scan_that_stopped_early_is_reported_and_not_a_crash(tmp_path):
    full = _labview_scan(tmp_path / "p", 0)
    for steps in (3, 4, 30):
        short = _new_scan(tmp_path / f"q{steps}", 10, steps=steps)
        results = _run(tmp_path, [full], [short])
        assert _verdicts(results)["Motor positions"] == parity.FAIL and results["overall"] == parity.DIFFERENT, steps
    unnamed = _labview_scan(tmp_path / "s", 0, names=lambda step, position: f"scan_{step}")
    by_step = _run(tmp_path, [unnamed], [short])
    assert _verdicts(by_step)["Motor positions"] == parity.FAIL
    shared = tmp_path / "shared"  # two runs in one folder; the interrupted file belongs to the first
    _new_scan(shared, 10, steps=12)
    for path in list(shared.glob("*.h5")):
        path.rename(shared / path.name.replace("file_", "tc_run1_step_"))
    with h5py.File(shared / "other.h5", "w") as h5:
        h5.create_dataset("images", data=np.zeros((1, HEIGHT, WIDTH), np.uint16))
        h5.attrs["run_id"] = "another"
    (shared / "tc_run1_step_0012.h5.partial").write_bytes(b"")
    cut = _run(tmp_path, [], [shared / "tc_run1_step_0000.h5"])
    assert _verdicts(cut)["Files and image order (New software)"] == parity.FAIL


def test_darks_with_other_settings_are_reported(tmp_path):
    dark_lv = _labview_scan(tmp_path / "x", 1, steps=2, light=False)
    dark_new = _new_scan(tmp_path / "y", 3, steps=2, light=False, step_attributes={
        step: {"exposure_time_s": 0.004} for step in range(2)})
    darks = parts.find_recordings(dark_lv, parity.LABVIEW) + parts.find_recordings(dark_new, parity.NEW)
    results = _run(tmp_path, [_labview_scan(tmp_path / "p", 0)], [_new_scan(tmp_path / "q", 10)], darks)
    assert _verdicts(results)["Darks fit the scans"] == parity.FAIL and results["overall"] == parity.DIFFERENT


def test_problems_inside_the_new_scan_are_found(tmp_path):
    new = _new_scan(tmp_path / "q", 10, lose_frame_at=7, step_attributes={
        3: {"motor_drift_exceeded": True}, 5: {"motor_position_before_acquisition_mm": START_MM}})
    results = _run(tmp_path, [_labview_scan(tmp_path / "p", 0)], [new])
    detail = {check["check"]: check["detail"] for check in results["checks"]}
    assert _verdicts(results)["Files and image order (New software)"] == parity.FAIL
    assert "step(s) 4" in detail["Files and image order (New software)"]
    assert "step 8: 1 missing" in detail["Files and image order (New software)"]
    assert _verdicts(results)["Motor reached its positions (new software)"] == parity.FAIL


def test_reversed_scan_direction_is_found(tmp_path):
    results = _run(tmp_path, [_labview_scan(tmp_path / "p", 0, down=True)], [_new_scan(tmp_path / "q", 10)])
    assert _verdicts(results)["Scan direction"] == parity.FAIL


def test_one_program_alone_gives_the_raw_look(tmp_path):
    results = _run(tmp_path, [], [_new_scan(tmp_path / "q", 10)])
    assert results["overall"] == parity.NOT_COMPARED and not results["metrics"]
    assert "## Raw look" in (Path(results["output_dir"]) / "report.md").read_text(encoding="utf-8")


def test_scans_without_positions_in_the_names_are_compared_by_step(tmp_path):
    labview = _labview_scan(tmp_path / "p", 0, names=lambda step, position: f"scan_{step}")
    results = _run(tmp_path, [labview], [_new_scan(tmp_path / "q", 10)])
    assert _verdicts(results)["Motor positions"] == parity.NOT_CHECKED
    period = next(row for row in results["metrics"] if row["metric"] == "tc_period_um")
    assert period["unit"] == "steps" and period["labview_mean"] == pytest.approx(PERIOD_UM, rel=0.03)


# --- pieces ---------------------------------------------------------------------

def test_positions_from_labview_names():
    wanted = [26.7, 26.701, 26.702]
    for names, stem in (([f"scan_{p}{TAIL}" for p in ("26.7", "26.701", "26.702")], "scan"),
                        ([f"scan_{p}_123456789" for p in ("26.700", "26.701", "26.702")], "scan"),  # 10 characters
                        ([f"run7_{i}_x{p:.3f}mm_{900 + 7 * i * i}" for i, p in enumerate(wanted)], ""),
                        ([f"{p:.3f}" for p in wanted], "")):
        found, _ = tc.positions_from_names(names, stem)
        assert found == pytest.approx(wanted), names
    assert tc.positions_from_names(["scan_0", "scan_1", "scan_2"], "scan")[0] is None  # a counter is no position
    assert tc.positions_from_names(["a_26.7", "b_26.7"], "")[0] is None


def test_fit_recovers_period_depth_and_crest():
    x = 26700 + np.arange(80.0)
    rng = np.random.default_rng(2)
    y = 500 * (1 + 0.2 * np.cos(2 * np.pi * (x - 26741.3) / 5.8)) + 0.4 * (x - x.mean()) + rng.normal(0, 5, len(x))
    frequency = tc.dominant_frequency(x, y[:, None])
    fit = tc.fit_oscillation(x, y, frequency, x.mean())
    assert abs(fit["period"] - 5.8) < 4 * fit["period_se"] < 0.05
    assert abs(fit["depth"] - 0.2) < 4 * fit["depth_se"] < 0.02
    distance = (fit["crest"] - 26741.3 + 2.9) % 5.8 - 2.9
    assert abs(distance) < 4 * fit["crest_se"] < 0.1
    noise = rng.normal(500, 5, len(x))
    flat = tc.fit_oscillation(x, noise, tc.dominant_frequency(x, noise[:, None]), x.mean())
    assert flat is None or flat["significance"] < tc.SIGNIFICANCE
    assert tc.dominant_frequency(x[:5], y[:5, None]) is None


def test_scan_written_by_the_real_scan_code_is_read(tmp_path):
    """The project's own motor scan writer, with the simulated camera and motor."""
    from hhg_control.scan.motor_scan import MotorScanPlan, run_motor_camera_scan
    from tests.test_motor_camera_scan import _camera, _motor

    camera, manager = _camera(tmp_path)
    motor = _motor()
    try:
        list(run_motor_camera_scan(manager, motor, MotorScanPlan(5.0, -0.01, 4, 3, settle_s=0.0, approach_mm=0.02),
                                   experiment_name="tc", motor_source="simulated"))
    finally:
        motor.disconnect()
        camera.close()
    (recording,) = parts.find_recordings(tmp_path, parity.NEW)
    assert len(recording.files) == 4 and recording.images == recording.expected_images == 12
    scan = tc.summarize_scan(parts.make_blocks([recording], [], parity.HHG)[0], parity.ParityOptions())
    np.testing.assert_allclose(scan.positions_mm, [4.97, 4.98, 4.99, 5.0])  # sorted, although scanned downwards
    assert scan.direction == -1 and scan.images_per_step == [3] * 4 and scan.problems == []
    np.testing.assert_allclose(scan.readback_mm, scan.positions_mm, atol=0.001)
    with h5py.File(scan.files[0], "r") as h5:
        assert h5.attrs["motor_setpoint_mm"] == pytest.approx(4.97)
        np.testing.assert_array_equal(scan.first_frame, h5["images"][0])  # the lowest position, recorded last
        np.testing.assert_allclose(scan.spectra[0], h5["images"][:, 1:].mean(axis=0).sum(axis=0))
    # The same files as a TC dark: camera restarts between the steps are not missing frames.
    dark = parity.summarize_block(parts.make_blocks([recording], [], parity.DARK)[0], parity.ParityOptions())
    assert dark.integrity["count_matches_expected"] is True and not dark.integrity.get("missing_frames")


# --- window ---------------------------------------------------------------------

@pytest.fixture
def window(qtbot, monkeypatch):
    from parity_check.window import ParityWindow

    shown: list[Path] = []
    monkeypatch.setattr(ParityWindow, "show_report", lambda self, path: shown.append(path))
    window = ParityWindow()
    window.shown = shown
    # These made-up pictures have no pixel pattern, so the window asks for LabVIEW's ROI start: "Not sure".
    window.ask_start = lambda question: SimpleNamespace(answer=None)
    qtbot.addWidget(window)
    return window


def test_window_runs_each_part_with_what_its_box_lists(window, qtbot, tmp_path):
    from PyQt6.QtCore import Qt
    from parity_check import window as module

    dark_lv = tmp_path / "x"
    dark_lv.mkdir()
    (dark_lv / "h.txt").write_text(f"{WIDTH}_{HEIGHT}\n")
    rng = np.random.default_rng(1)
    for index in range(4):
        np.rint(_images(rng, 0, 1, light=False)[0]).astype(">u4").tofile(dark_lv / f"i{index}.bin")
    dark_new = _new_scan(tmp_path / "y", 3, steps=1, light=False)
    box, scan_box = window.boxes["tc-dark"], window.boxes["tc-scan"]
    assert not box.btn_compare.isEnabled() and not scan_box.chk_darks.isEnabled()
    box.lists[parity.LABVIEW].ask_folder = lambda: str(dark_lv)
    qtbot.mouseClick(box.lists[parity.LABVIEW].btn_folder, Qt.MouseButton.LeftButton)
    assert box.btn_compare.text() == "Show raw look"
    box.lists[parity.NEW].ask_files = lambda: [str(dark_new / "file_0000.h5")]
    qtbot.mouseClick(box.lists[parity.NEW].btn_file, Qt.MouseButton.LeftButton)
    qtbot.mouseClick(box.lists[parity.NEW].btn_file, Qt.MouseButton.LeftButton)  # the same again: ignored
    assert [w.list.count() for w in box.lists.values()] == [1, 1]
    assert box.btn_compare.text() == "Compare" and scan_box.chk_darks.isEnabled()
    qtbot.mouseClick(box.btn_compare, Qt.MouseButton.LeftButton)
    assert not box.btn_compare.isEnabled() and window.btn_stop.isEnabled()
    qtbot.waitUntil(lambda: window.task is None, timeout=60_000)
    assert box.report is not None and window.shown == [box.report], window.txt_log.toPlainText()
    assert box.report.is_file() and box.report.parent.name.startswith("parity_report_tc_dark_")
    assert box.btn_compare.isEnabled() and not window.btn_stop.isEnabled()

    started = []
    monkey = lambda self: started.append((self.part, len(self.recordings), len(self.darks)))  # noqa: E731
    original, module.CompareTask.run = module.CompareTask.run, monkey
    try:
        scan_box.lists[parity.NEW].add_paths([str(dark_new)])
        for checked in (True, False):
            scan_box.chk_darks.setChecked(checked)
            window.start("tc-scan")
            qtbot.waitUntil(lambda: window.task is None, timeout=10_000)
    finally:
        module.CompareTask.run = original
    assert started == [("tc-scan", 1, 2), ("tc-scan", 1, 0)]


def test_window_reports_errors_and_can_stop(window, qtbot, monkeypatch, tmp_path):
    from parity_check import window as module

    box = window.boxes["dark"]
    (tmp_path / "empty").mkdir()
    box.lists[parity.NEW].add_paths([str(tmp_path / "empty")])
    assert "No completed .h5 files" in window.txt_log.toPlainText() and not box.recordings()
    box.lists[parity.NEW].add_paths([str(_new_scan(tmp_path / "y", 3, steps=1, light=False))])

    def endless(*_args, log, **_kwargs):
        while True:
            log("tick")
            module.QThread.msleep(5)

    monkeypatch.setattr(module, "run_part", endless)
    window.start("dark")
    qtbot.waitUntil(lambda: "tick" in window.txt_log.toPlainText(), timeout=10_000)
    window.stop()
    qtbot.waitUntil(lambda: window.task is None, timeout=10_000)
    assert box.lbl_verdict.text() == "no result" and box.btn_compare.isEnabled()
    monkeypatch.setattr(module, "run_part", lambda *_a, **_k: (_ for _ in ()).throw(ValueError("bad file")))
    window.start("dark")
    qtbot.waitUntil(lambda: window.task is None, timeout=10_000)
    assert "bad file" in window.txt_log.toPlainText()
    box.lists[parity.NEW].remove()
    assert not box.recordings() and not box.btn_compare.isEnabled()


def test_labview_image_setting_reaches_the_comparison(window):
    assert window.options().labview_image == parity.LabviewImageKind("single", 1)
    window.cmb_image.setCurrentIndex(1)
    window.spn_images.setValue(20)
    assert window.options().labview_image == parity.LabviewImageKind("sum", 20)
