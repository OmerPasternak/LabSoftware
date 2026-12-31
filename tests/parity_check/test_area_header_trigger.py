"""Different picture sizes, LabVIEW headers and trigger timing in the parity check (synthetic data only)."""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import h5py
import numpy as np
import pytest

from parity_check import software_parity as parity
from parity_check import software_parity_area as area
from parity_check import software_parity_parts as parts
from tests.fakes.triggered_camera import encode_bcd_timestamp

SENSOR_ROWS, SENSOR_COLUMNS = 60, 200
FRAMES = 60
EXTERNAL = "external exposure start & software trigger"
WIDE = (0, 10, 200, 50)  # new software: all columns, 40 rows; (x0, y0, x1, y1), zero-based, end excluded
NARROW = (0, 10, 160, 50)  # LabVIEW: X 1 to 160
LOOSE = dict(parity.DEFAULT_TOLERANCES, harmonic_rel_fluctuation=("rel", 0.6), total_rel_fluctuation=("rel", 0.6),
             harmonic_lag1_autocorrelation=("abs", 1.0), total_lag1_autocorrelation=("abs", 1.0),
             harmonic_yield_adu=("rel", 0.2), total_yield_adu=("rel", 0.2), harmonic_width_y_px=("abs", 0.8),
             harmonic_centroid_y_px=("abs", 0.8), harmonic_light_adu=("rel", 0.2))


def _sensor() -> np.ndarray:
    rng = np.random.default_rng(7)
    pattern = 100.0 + rng.normal(0.0, 2.0, (SENSOR_ROWS, SENSOR_COLUMNS))
    for y, x in ((17, 30), (30, 88), (41, 150)):
        pattern[y, x] += 200.0
    return pattern


def _frames(seed: int, roi, *, light=False, times_us=None, counters=None, noise=2.0) -> np.ndarray:
    """What a program saves when it reads ``roi`` of the sensor; the camera writes counter and time into row 0."""
    count = FRAMES if times_us is None else len(times_us)
    times_us = np.arange(count) * 1000 if times_us is None else times_us
    counters = range(1, count + 1) if counters is None else counters
    rng = np.random.default_rng(seed)
    images = _sensor() + rng.normal(0.0, noise, (count, SENSOR_ROWS, SENSOR_COLUMNS))
    if light:
        y, x = np.arange(SENSOR_ROWS)[:, None], np.arange(SENSOR_COLUMNS)[None, :]
        for peak in (25, 60, 95, 130, 180):  # the last one lies outside LabVIEW's columns
            spot = 400 * np.exp(-((x - peak) ** 2) / (2 * 2.5 ** 2) - ((y - 30) ** 2) / (2 * 4.0 ** 2))
            images += rng.normal(1.0, 0.1, count)[:, None, None] * spot
    x0, y0, x1, y1 = roi
    saved = np.rint(images[:, y0:y1, x0:x1]).astype(np.uint16)
    for image, counter, time in zip(saved, counters, times_us):
        image[0, :14] = encode_bcd_timestamp(int(counter), 800_000_000_000_000 + int(time))
    return saved


def _labview(folder: Path, frames: np.ndarray, header: str = "scan.txt", text: str | None = None) -> Path:
    """Write the header and one .bin per image; return the header's path, as the user picks it."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / header
    path.write_text(text or f"some words\n{frames.shape[2]}_{frames.shape[1]}\n", encoding="latin-1")
    for index, image in enumerate(frames):
        image.astype(">u4").tofile(folder / f"{path.stem}_{index}.bin")
    return path


def _new(folder: Path, frames: np.ndarray, roi, trigger: str = "auto sequence") -> Path:
    folder.mkdir(parents=True)
    with h5py.File(folder / "step_0000.h5", "w") as h5:
        h5.create_dataset("images", data=frames)
        h5.attrs.update(schema_version="2.0", complete=True, frames_written=len(frames), run_id=folder.name,
                        scan_step_index=0, exposure_time_s=0.0005, roi_bounds=list(roi), trigger_mode=trigger)
    return folder


def _compare(part: str, labview, new, darks=(), **options) -> dict:
    def found(paths, software):
        return [recording for path in paths for recording in parts.find_recordings(path, software)]

    options = {"make_figures": False, "tolerances": dict(LOOSE), **options}
    return parts.run_part(part, found([labview], parity.LABVIEW) + found([new], parity.NEW),
                          found(darks[:1], parity.LABVIEW) + found(darks[1:], parity.NEW),
                          options=parity.ParityOptions(**options), log=lambda *_: None)


def _check(results: dict, name: str) -> dict:
    return next(check for check in results["checks"] if check["check"] == name)


def _failing(results: dict) -> list[dict]:
    return [check for check in results["checks"] if check["verdict"] not in (parity.PASS, parity.INFO)]


# --- different picture sizes ----------------------------------------------------

def test_a_narrower_labview_picture_is_compared_with_the_same_camera_pixels(tmp_path):
    labview, new = _frames(1, NARROW), _frames(2, WIDE)
    results = _compare("dark", _labview(tmp_path / "l", labview), _new(tmp_path / "n", new, WIDE), make_figures=True)
    assert results["overall"] == parity.PASS, _failing(results)
    size = _check(results, "Image size")
    assert size["verdict"] == parity.INFO and "X 1 to 160, Y 11 to 50" in size["detail"]
    assert _check(results, "Same camera pixels")["verdict"] == parity.PASS  # by the pixel pattern, not by assumption
    output = Path(results["output_dir"])
    with h5py.File(output / "raw_look.h5", "r") as h5:
        assert h5["block_02_new_dark/first_image"].shape == (40, 200)  # as saved
        np.testing.assert_allclose(h5["block_02_new_dark/average_image"][:], new[:, :, :160].mean(axis=0))
        np.testing.assert_allclose(h5["block_01_labview_dark/average_image"][:], labview.mean(axis=0))
    report = (output / "report.md").read_text(encoding="utf-8")
    assert "160 x 40 px" in report and "200 x 40 px" in report and "only the pixels both have" in report


def test_labview_and_new_order_of_magnitude_of_the_lab_pictures(tmp_path):
    """LabVIEW X 1-2500 against the new software's 2560 columns, at the real width."""
    rng = np.random.default_rng(3)
    sensor = 100 + rng.normal(0, 2, (126, 2560))
    lab = np.rint(sensor[:, :2500] + rng.normal(0, 2, (12, 126, 2500))).astype(np.uint16)
    new = np.rint(sensor + rng.normal(0, 2, (12, 126, 2560))).astype(np.uint16)
    results = _compare("dark", _labview(tmp_path / "l", lab), _new(tmp_path / "n", new, (0, 1017, 2560, 1143)))
    assert "X 1 to 2500, Y 1018 to 1143" in _check(results, "Same camera pixels")["detail"]
    assert _check(results, "Same camera pixels")["verdict"] == parity.PASS
    assert _check(results, "Dark map, pixel by pixel")["verdict"] == parity.PASS


def test_the_place_is_found_when_the_assumption_is_wrong(tmp_path):
    roi = (4, 13, 164, 46)  # LabVIEW starts at X 5 and has 33 rows that are not centred on the new software's 40
    results = _compare("dark", _labview(tmp_path / "l", _frames(1, roi)),
                       _new(tmp_path / "n", _frames(2, WIDE), WIDE))
    place = _check(results, "Same camera pixels")
    assert place["verdict"] == parity.INFO and "X 5 to 164, Y 14 to 46" in place["detail"]
    assert results["overall"] == parity.PASS, _failing(results)
    # The timestamp row of LabVIEW falls inside the new picture; the pixel to check by hand is given for each file.
    report = (Path(results["output_dir"]) / "report.md").read_text(encoding="utf-8")
    images = np.fromfile(tmp_path / "l" / "scan_0.bin", dtype=">u4").reshape(33, 160)
    with h5py.File(tmp_path / "n" / "step_0000.h5", "r") as h5:
        saved = h5["images"][0]
    assert f"{images[16, 80]} at (81, 17)" in report and f"{saved[19, 84]} at (85, 20)" in report


def test_same_size_but_other_rows_is_a_wrong_roi(tmp_path):
    shifted = (0, 11, 200, 51)
    results = _compare("dark", _labview(tmp_path / "l", _frames(1, shifted)),
                       _new(tmp_path / "n", _frames(2, WIDE), WIDE))
    place = _check(results, "Same camera pixels")
    assert place["verdict"] == parity.FAIL and "Y 12 to 51" in place["detail"] and "Y 11 to 50" in place["detail"]
    assert results["overall"] == parity.DIFFERENT
    assert _check(results, "Hot pixels at the same places")["verdict"] == parity.PASS  # the rest compares fittingly


def test_a_real_dark_difference_is_still_found_in_the_common_pixels(tmp_path):
    results = _compare("dark", _labview(tmp_path / "l", _frames(1, NARROW)),
                       _new(tmp_path / "n", _frames(2, WIDE) + np.uint16(3), WIDE))
    assert _check(results, "Metric dark_mean_adu")["verdict"] == parity.DIFFERENT
    assert results["overall"] == parity.DIFFERENT
    mirrored = _frames(2, WIDE)
    mirrored[:, 1:, :160] = mirrored[:, 1:, :160][:, :, ::-1].copy()
    results = _compare("dark", tmp_path / "l" / "scan.txt", _new(tmp_path / "m", mirrored, WIDE))
    assert _check(results, "Same camera pixels")["verdict"] == parity.NOT_CHECKED
    assert _check(results, "Orientation (dark fixed pattern)")["verdict"] == parity.FAIL


def test_hhg_and_its_darks_use_the_same_pixels(tmp_path):
    darks = [_labview(tmp_path / "dl", _frames(1, NARROW)), _new(tmp_path / "dn", _frames(2, WIDE), WIDE)]
    light = (_labview(tmp_path / "l", _frames(3, NARROW, light=True)),
             _new(tmp_path / "n", _frames(4, WIDE, light=True), WIDE))
    windows = tmp_path / "windows.json"  # reviewed on the new software's full picture; H9 is not in LabVIEW's
    windows.write_text(json.dumps({"schema_version": "1.0", "image_shape_yx": [40, 200], "harmonics": [
        {"label": "H5", "x_start": 50, "x_stop": 71}, {"label": "H9", "x_start": 170, "x_stop": 191}]}))
    for path, count in ((None, 4), (windows, 1)):
        results = _compare("hhg", *light, darks, harmonics_path=path)
        assert results["overall"] in (parity.PASS, parity.INCONCLUSIVE), _failing(results)
        assert _check(results, "Same camera pixels")["verdict"] == parity.PASS
        assert _check(results, "Darks fit the HHG recordings")["verdict"] == parity.PASS
        assert _check(results, "Orientation and position (HHG spectra)")["verdict"] == parity.PASS
        assert results["hhg"]["dark_subtracted"] and len(results["hhg"]["windows"]) == count
    without = _compare("hhg", *light)  # the pixel pattern also shows in the light recordings
    assert _check(without, "Same camera pixels")["verdict"] == parity.PASS


def test_the_place_is_found_without_darks_and_said_to_be_unchecked_without_a_pattern(tmp_path, monkeypatch):
    # 40 rows of LabVIEW against 38 rows that are not centred on them, as with Y 1018 to 1144 in the new software.
    fewer = (0, 12, 200, 50)
    recordings = (_labview(tmp_path / "l", _frames(3, NARROW, light=True)),
                  _new(tmp_path / "n", _frames(4, fewer, light=True), fewer))
    place = _check(_compare("hhg", *recordings), "Same camera pixels")
    assert place["verdict"] == parity.INFO and "Y 11 to 50" in place["detail"]
    monkeypatch.setattr(area, "find_offset", lambda *_, **__: None)
    place = _check(_compare("hhg", *recordings), "Same camera pixels")
    assert place["verdict"] == parity.NOT_CHECKED and "A dark from each program" in place["detail"]


@pytest.mark.parametrize("rows_down", [2, 10])
def test_a_roi_changed_between_two_labview_recordings_is_found(tmp_path, rows_down):
    moved = (0, 10 + rows_down, 200, 50 + rows_down)  # the same size as WIDE, further down
    first = _labview(tmp_path / "l1", _frames(1, WIDE, light=True))
    second = _labview(tmp_path / "l2", _frames(5, moved, light=True))
    new = _new(tmp_path / "n", _frames(2, WIDE, light=True), WIDE)
    blocks = [parity.Block(1, parity.LABVIEW, parity.HHG, first), parity.Block(2, parity.NEW, parity.HHG, new),
              parity.Block(3, parity.LABVIEW, parity.HHG, second)]
    matched = area.match_areas(blocks, parity.ParityOptions(), blocks)
    place = next(c for c in matched.checks if c["check"] == "Same camera pixels")
    assert place["verdict"] == parity.FAIL and "#3 LabVIEW hhg shows other camera pixels" in place["detail"]
    # Every recording is still cut to the same camera pixels.
    rows = 40 - rows_down
    assert [block.crop for block in matched.blocks] == [(rows_down, 40, 0, 200), (rows_down, 40, 0, 200), (0, rows, 0, 200)]
    assert matched.places[1] == "X 1 to 200, Y 11 to 50"
    assert matched.places[3] == f"X 1 to 200, Y {11 + rows_down} to {50 + rows_down}"
    place = next(c for c in area.match_areas(blocks[:2], parity.ParityOptions(), blocks[:2]).checks
                 if c["check"] == "Same camera pixels")
    assert place["verdict"] == parity.PASS


def test_the_user_is_asked_when_the_files_do_not_show_the_place(tmp_path, monkeypatch):
    monkeypatch.setattr(area, "find_offset", lambda *_, **__: None)  # no recognizable pixel pattern
    fewer = (0, 12, 200, 50)  # 38 rows: LabVIEW's 40 could lie at several places
    blocks = [parity.Block(1, parity.LABVIEW, parity.DARK, _labview(tmp_path / "l", _frames(1, WIDE))),
              parity.Block(2, parity.NEW, parity.DARK, _new(tmp_path / "n", _frames(2, fewer), fewer))]

    def match(**options):
        matched = area.match_areas(blocks, parity.ParityOptions(**options), blocks)
        return matched, next(c for c in matched.checks if c["check"] == "Same camera pixels")

    with pytest.raises(area.LabviewStartNeeded) as question:
        match(ask_labview_start=True)
    assert (question.value.width, question.value.height, question.value.guess) == (200, 40, (1, 12))
    matched, place = match(ask_labview_start=True, labview_starts={(200, 40): (1, 11)})
    assert place["verdict"] == parity.INFO and "Y 11 to 50" in place["detail"] and "as you entered it" in place["detail"]
    assert [block.crop for block in matched.blocks] == [(2, 40, 0, 200), None]
    for options in ({"ask_labview_start": True, "labview_starts": {(200, 40): None}}, {}):  # "not sure"; no window
        assert match(**options)[1]["verdict"] == parity.NOT_CHECKED
    # The overall verdict says so too, so a PASS never looks as if the pixels had been confirmed.
    results = _compare("dark", tmp_path / "l", tmp_path / "n")
    assert results["scope"] == "camera pixels not confirmed"
    assert "(camera pixels not confirmed)" in (Path(results["output_dir"]) / "report.md").read_text(encoding="utf-8")


def test_a_dark_from_other_camera_pixels_is_not_subtracted(tmp_path):
    moved = (0, 13, 200, 53)  # LabVIEW's dark: the same size as its light recording, three rows further down
    light = (_labview(tmp_path / "l", _frames(3, WIDE, light=True)), _new(tmp_path / "n", _frames(4, WIDE, light=True), WIDE))
    darks = [_labview(tmp_path / "dl", _frames(1, moved)), _new(tmp_path / "dn", _frames(2, WIDE), WIDE)]
    results = _compare("hhg", *light, darks)
    fit = _check(results, "Darks fit the HHG recordings")
    assert fit["verdict"] == parity.FAIL and "does not hold all the camera pixels" in fit["detail"]
    assert results["hhg"]["dark_subtracted"] is False
    assert _check(results, "Same camera pixels")["verdict"] == parity.FAIL


def test_time_text_in_a_dark_is_never_subtracted_from_the_light(tmp_path):
    dark = _frames(1, WIDE)
    dark[:, :8, 16:100] = np.where(np.random.default_rng(1).random((len(dark), 8, 84)) < 0.3, 65535, 0)
    light = (_labview(tmp_path / "l", _frames(3, WIDE, light=True)), _new(tmp_path / "n", _frames(4, WIDE, light=True), WIDE))
    results = _compare("hhg", *light, [_labview(tmp_path / "dl", dark), _new(tmp_path / "dn", _frames(2, WIDE), WIDE)])
    assert results["hhg"]["dark_subtracted"] is True and results["overall"] in (parity.PASS, parity.INCONCLUSIVE)
    report = (Path(results["output_dir"]) / "report.md").read_text(encoding="utf-8")
    assert "left out for both programs: Y 11 to 18." in report


def test_stop_and_close_while_the_place_is_unknown(qtbot, monkeypatch, tmp_path):
    from parity_check import window as window_module

    def undecided(*_args, **_kwargs):
        window.task.requestInterruption()  # the user presses Stop while the place is being searched
        raise area.LabviewStartNeeded(parity.Block(1, parity.LABVIEW, parity.DARK, tmp_path), 200, 40, (1, 11))

    monkeypatch.setattr(window_module, "run_part", undecided)
    window = window_module.ParityWindow()
    qtbot.addWidget(window)
    window.ask_start = lambda question: pytest.fail("asked although stopped")
    window.start("dark")
    qtbot.waitUntil(lambda: window.task is None, timeout=10_000)
    assert "Stopped." in window.txt_log.toPlainText() and window.boxes["dark"].lbl_verdict.text() == "no result"
    window.close()
    window.question = area.LabviewStartNeeded(parity.Block(1, parity.LABVIEW, parity.DARK, tmp_path), 200, 40, (1, 11))
    window.task_ended("dark", {})  # a question that arrives after the window was closed


def test_the_window_asks_and_goes_on_with_the_answer(qtbot, monkeypatch, tmp_path):
    from parity_check import window as window_module

    monkeypatch.setattr(area, "find_offset", lambda *_, **__: None)
    monkeypatch.setattr(window_module.ParityWindow, "show_report", lambda self, path: None)
    window = window_module.ParityWindow()
    qtbot.addWidget(window)
    box = window.boxes["dark"]
    fewer = (0, 12, 200, 50)
    box.lists[parity.LABVIEW].add_paths([str(_labview(tmp_path / "l", _frames(1, WIDE)))])
    box.lists[parity.NEW].add_paths([str(_new(tmp_path / "n", _frames(2, fewer), fewer))])
    asked = []

    def cancel(question):
        asked.append(question)

    window.ask_start = cancel
    box.btn_compare.click()
    qtbot.waitUntil(lambda: window.task is None and bool(asked), timeout=60_000)
    assert box.lbl_verdict.text() == "no result" and "ROI start is needed" in window.txt_log.toPlainText()

    def answer(question):
        asked.append(question)
        dialog = window_module.StartDialog(question, window)
        assert "scan.txt" in question.path.name and [spin.value() for spin in dialog.spins] == [1, 12]
        dialog.spins[1].setValue(11)
        dialog.btn_use.click()
        return dialog

    window.ask_start = answer
    box.btn_compare.click()
    qtbot.waitUntil(lambda: window.task is None and box.report is not None, timeout=60_000)
    assert len(asked) == 2  # once per comparison
    report = (box.report.parent / "report.md").read_text(encoding="utf-8")
    assert "as you entered it" in report and "X 1 to 200, Y 11 to 50" in report
    unsure = window_module.StartDialog(asked[0], window)
    unsure.btn_unsure.click()
    assert unsure.answer is None and unsure.result() == window_module.QDialog.DialogCode.Accepted


def test_the_light_alone_does_not_give_a_place():
    """Harmonics at the same place, but pixels that have nothing in common or are mirrored."""
    mine = _frames(1, WIDE, light=True).mean(axis=0)
    assert area.find_offset(mine, _frames(2, WIDE, light=True).mean(axis=0), (0, 0), light=True) == (0, 0)
    light = _frames(3, WIDE, light=True).mean(axis=0) - _sensor()[10:50]
    stranger = light + 100 + np.random.default_rng(99).normal(0, 2, light.shape)
    assert area.find_offset(mine, stranger, (0, 0), light=True) is None
    assert area.find_offset(mine, mine[:, ::-1], (0, 0), light=True) is None


def test_tc_scans_with_different_widths(tmp_path, monkeypatch):
    def scan_images(seed, step, roi):
        # Only the light changes with the motor position, not the camera's dark level under it.
        steady = _frames(1, roi, light=True)[0].astype(float) - _frames(1, roi)[0]
        dark = _frames(seed + step, roi, times_us=np.arange(2) * 1000)
        return np.rint(dark + steady * (1 + 0.2 * np.cos(2 * np.pi * step / 5.8))).astype(np.uint16)

    folder = tmp_path / "l"
    folder.mkdir()
    (folder / "tc.tcs").write_text("160_40\n")
    (tmp_path / "n").mkdir()
    for step in range(24):
        position = 26.7 + 0.001 * step
        scan_images(100, step, NARROW)[0].astype(">u4").tofile(folder / f"tc_{position:.3f}_TCD0000000000.bin")
        with h5py.File(tmp_path / "n" / f"s_{step:04d}.h5", "w") as h5:
            h5.create_dataset("images", data=scan_images(500, step, WIDE))
            h5.attrs.update(run_id="r", scan_step_index=step, motor_setpoint_mm=position, roi_bounds=list(WIDE))
    results = _compare("tc-scan", folder / "tc.tcs", tmp_path / "n")
    assert _check(results, "Image size")["verdict"] == parity.INFO
    assert _check(results, "LabVIEW header and image files")["detail"].startswith("tc.tcs: 160 x 40 px, 24 image")
    assert _check(results, "Orientation and position in x")["verdict"] == parity.PASS
    assert _check(results, "Motor positions")["verdict"] == parity.PASS
    assert _check(results, "Oscillation period")["verdict"] != parity.DIFFERENT
    with h5py.File(Path(results["output_dir"]) / "raw_look.h5", "r") as h5:
        assert {h5[name]["counts_by_column"].shape for name in h5} == {(24, 160)}
    monkeypatch.setattr(area, "find_offset", lambda *_, **__: None)  # no recognizable pixel pattern
    unsure = _compare("tc-scan", folder / "tc.tcs", tmp_path / "n")
    heading = (Path(unsure["output_dir"]) / "report.md").read_text(encoding="utf-8").splitlines()[2]
    assert heading.endswith("** (camera pixels not confirmed)")


def test_find_offset_needs_a_clear_pattern():
    sensor = _sensor()
    assert area.find_offset(sensor[10:50, 4:164], sensor[8:58], (0, 0)) == (2, 4)
    noise = np.random.default_rng(1).normal(100, 2, (40, 160))
    assert area.find_offset(noise, sensor, (0, 0)) is None
    assert area.find_offset(np.full((40, 160), 100.0), sensor, (0, 0)) is None  # no pattern at all
    columns = np.tile(np.random.default_rng(2).normal(100, 5, 200), (40, 1))  # columns alone do not tell the row
    assert area.find_offset(columns, columns, (0, 0)) is None


def test_pictures_without_common_pixels_are_refused(tmp_path):
    with pytest.raises(ValueError, match="no camera pixels in common"):
        _compare("hhg", _labview(tmp_path / "l", _frames(1, (0, 10, 60, 50))),
                 _new(tmp_path / "n", _frames(2, (100, 10, 200, 50)), (100, 10, 200, 50)))


# --- LabVIEW headers --------------------------------------------------------------

def test_the_header_leads_to_its_bins(tmp_path):
    header = _labview(tmp_path, _frames(1, NARROW)[:5])
    _labview(tmp_path, _frames(2, (0, 10, 120, 50))[:3], header="other.txt")
    (recording,) = parts.find_recordings(header, parity.LABVIEW)
    assert recording.header == header and [path.name for path in recording.files] == [f"scan_{i}.bin" for i in range(5)]
    assert recording.image_size == (160, 40) and recording.images == 5
    assert "scan.txt: 5 .bin, 160 x 40 px" in recording.describe()
    block = parts.make_blocks([recording], [], parity.DARK)[0]
    summary = parity.summarize_block(block, parity.ParityOptions())
    np.testing.assert_allclose(summary.mean_image, _frames(1, NARROW)[:5].mean(axis=0))
    check = parity.labview_files_check([summary])
    assert check["verdict"] == parity.PASS and check["detail"].startswith("scan.txt: 160 x 40 px, 5 image file(s)")
    (tmp_path / "lonely.txt").write_text("160_40\n")
    with pytest.raises(FileNotFoundError, match='must start with "lonely"'):
        parts.find_recordings(tmp_path / "lonely.txt", parity.LABVIEW)


def test_bins_that_do_not_fit_the_header_are_refused_at_once(tmp_path):
    header = _labview(tmp_path, _frames(1, NARROW)[:3])
    with open(tmp_path / "scan_1.bin", "ab") as handle:
        handle.write(b"\0\0\0\0")
    with pytest.raises(ValueError, match=r"scan_1\.bin does not fit scan\.txt: 160 x 40 pixels"):
        parts.find_recordings(header, parity.LABVIEW)


def test_header_with_several_number_lines_uses_the_one_that_fits_the_bins(tmp_path):
    header = _labview(tmp_path, _frames(1, NARROW)[:2], text="23_12_2026\n1_160_40\n5_7\n")
    assert parts.find_recordings(header, parity.LABVIEW)[0].image_size == (160, 40)
    with pytest.raises(ValueError, match="found 3"):
        parity.parse_labview_shape(header)  # without a file to compare with, it stays an error


@pytest.mark.parametrize("text", ["size\t160\t40\n", "160.000000_40.000000\n", "Width x Height: 160 x 40, 0.4 ms\n",
                                  "0.4_160_40_\n"])
def test_header_formats_that_state_the_size_differently(tmp_path, text):
    header = _labview(tmp_path, _frames(1, NARROW)[:2], text="23.12.2026 14:02\n" + text)
    assert parts.find_recordings(header, parity.LABVIEW)[0].image_size == (160, 40)


def test_txt_and_tcs_header_of_the_same_scan(tmp_path):
    header = _labview(tmp_path, _frames(1, NARROW)[:2])
    (tmp_path / "scan.tcs").write_text("160_40\n")
    for path in (header, tmp_path / "scan.tcs"):
        (recording,) = parts.find_recordings(path, parity.LABVIEW)
        assert recording.header == path and len(recording.files) == 2


# --- trigger ------------------------------------------------------------------------

def _triggered(tmp_path: Path, labview: dict, new: dict, mode: str = EXTERNAL, **options) -> dict:
    return _compare("trigger", _labview(tmp_path / "l", _frames(1, NARROW, **labview)),
                    _new(tmp_path / "n", _frames(2, WIDE, **new), WIDE, mode), **options)


def _times(periods, seed: int, jitter_us: float = 1.0) -> np.ndarray:
    """Image times in µs for the given gaps in trigger periods of a 1 kHz trigger."""
    times = np.concatenate([[0], np.cumsum(periods)]) * 1000.0
    return np.rint(times + np.random.default_rng(seed).normal(0, jitter_us, len(times))).astype(np.int64) + 100


FOLLOWS_LABVIEW, FOLLOWS_NEW = "Follows the trigger (LabVIEW)", "Follows the trigger (New software)"


def test_an_image_on_every_trigger_in_both_programs_passes(tmp_path):
    ones = np.ones(FRAMES - 1)
    results = _triggered(tmp_path, {"times_us": _times(ones, 1)}, {"times_us": _times(ones, 2)}, make_figures=True)
    assert results["overall"] == parity.PASS and results["scope"] == "", _failing(results)
    for name in (FOLLOWS_LABVIEW, FOLLOWS_NEW, "Trigger jitter",
                 "Recorded with external trigger (New software)", "Dark map, pixel by pixel"):
        assert _check(results, name)["verdict"] == parity.PASS
    assert "no trigger skipped" in _check(results, FOLLOWS_NEW)["detail"]
    output = Path(results["output_dir"])
    assert output.name.startswith("parity_report_trigger_")
    page = (output / "report.html").read_text(encoding="utf-8")
    assert "raw_graphs_trigger.png" in page and page.index("Trigger timing") < page.index("Raw look")
    assert (output / "figures" / "raw_graphs_trigger.png").is_file()


def test_skipped_triggers_are_counted_but_lost_images_still_fail(tmp_path):
    gaps = np.ones(FRAMES - 1)
    gaps[20], gaps[40] = 2, 4  # 1 + 3 triggers without an image
    results = _triggered(tmp_path, {}, {"times_us": _times(gaps, 2)})
    skipped = _check(results, FOLLOWS_NEW)
    assert skipped["verdict"] == parity.PASS and results["overall"] == parity.PASS, _failing(results)
    assert "4 trigger(s) without an image" in skipped["detail"] and "2 gap(s) longer than usual" in skipped["detail"]
    assert _check(results, FOLLOWS_LABVIEW)["verdict"] == parity.PASS
    assert _check(results, "Frame count and order (New software)")["verdict"] == parity.PASS  # the counter sees nothing
    counters = np.cumsum(np.concatenate([[1], gaps])).astype(int)  # here the images were taken, but not saved
    lost = _triggered(tmp_path / "lost", {}, {"times_us": _times(gaps, 2), "counters": counters})
    assert "no trigger skipped" in _check(lost, FOLLOWS_NEW)["detail"]
    assert _check(lost, "Frame count and order (New software)")["verdict"] == parity.FAIL
    assert lost["overall"] == parity.DIFFERENT


def test_a_camera_slower_than_the_trigger_passes(tmp_path):
    """The lab case: 333 images/s at 1 kHz in the new software, LabVIEW far slower and uneven."""
    thirds = 3 * np.ones(FRAMES - 1)
    uneven = np.random.default_rng(5).integers(80, 140, FRAMES - 1)
    results = _triggered(tmp_path, {"times_us": _times(uneven, 1)}, {"times_us": _times(thirds, 2)})
    assert results["overall"] == parity.PASS and results["scope"] == "", _failing(results)
    detail = _check(results, FOLLOWS_NEW)["detail"]
    assert "one image every 3 trigger(s), 333 images per second" in detail and "118 trigger(s) without" in detail
    assert _check(results, FOLLOWS_LABVIEW)["verdict"] == parity.PASS
    report = (Path(results["output_dir"]) / "report.md").read_text(encoding="utf-8")
    assert f"| Triggers without an image | {int(uneven.sum()) - (FRAMES - 1)} | 118 |" in report


def test_slow_images_that_do_not_follow_the_trigger_are_still_caught(tmp_path):
    uneven = np.random.default_rng(5).uniform(8, 30, FRAMES - 1)  # any time, not whole periods
    results = _triggered(tmp_path / "own", {}, {"times_us": _times(uneven, 2)})
    assert _check(results, FOLLOWS_NEW)["verdict"] == parity.FAIL and results["overall"] == parity.DIFFERENT
    own_rate = _triggered(tmp_path / "rate", {}, {"times_us": np.arange(FRAMES) * 2160})  # free-running, 126 rows
    assert _check(own_rate, FOLLOWS_NEW)["verdict"] == parity.FAIL
    between = np.where(np.arange(FRAMES - 1) % 4 == 3, 3.5, 3.0)  # typically 3 periods, but every 4th in between
    scattered = _triggered(tmp_path / "between", {}, {"times_us": _times(between, 2)})
    assert _check(scattered, FOLLOWS_NEW)["verdict"] == parity.FAIL


@pytest.mark.parametrize("image_time_us, dropped", [(10_020, ()), (10_020, (20, 41)), (100_000, ())])
def test_slow_and_even_images_do_not_prove_a_trigger(tmp_path, image_time_us, dropped):
    """A free-running camera at 10 ms exposure takes about 10 trigger periods per image."""
    times = np.delete(np.arange(FRAMES + len(dropped)) * image_time_us, dropped)
    results = _triggered(tmp_path, {"times_us": times}, {})
    assert _check(results, FOLLOWS_LABVIEW)["verdict"] == parity.NOT_CHECKED
    assert results["overall"] == parity.PASS and results["scope"] == "trigger timing not checked for LabVIEW"


def test_free_running_double_images_and_jitter(tmp_path):
    free = np.arange(FRAMES) * 1130
    results = _triggered(tmp_path / "free", {}, {"times_us": free}, mode="auto sequence")
    assert _check(results, "Recorded with external trigger (New software)")["verdict"] == parity.FAIL
    assert "ran on its own" in _check(results, FOLLOWS_NEW)["detail"]
    times = _times(np.ones(299), 1)
    times[30] = times[29] + 100  # an image right after the one before, on no trigger of its own
    double = _triggered(tmp_path / "double", {}, {"times_us": times})
    assert _check(double, FOLLOWS_NEW)["verdict"] == parity.FAIL
    assert "1 image(s) came less than half a trigger period" in _check(double, FOLLOWS_NEW)["detail"]
    ones = np.ones(FRAMES - 1)
    unsteady = _triggered(tmp_path / "jitter", {"times_us": _times(ones, 1)}, {"times_us": _times(ones, 2, 30.0)})
    assert _check(unsteady, "Trigger jitter")["verdict"] == parity.DIFFERENT
    assert _check(unsteady, FOLLOWS_NEW)["verdict"] == parity.PASS
    slower = _triggered(tmp_path / "rate", {"times_us": 10 * _times(ones, 1)}, {"times_us": 10 * _times(ones, 2)},
                        trigger_rate_hz=100.0)
    assert _check(slower, FOLLOWS_NEW)["verdict"] == parity.PASS


def test_labview_without_camera_time_is_said_openly(tmp_path):
    frames = _frames(1, NARROW)
    frames[:, 0, :14] = 100
    results = _compare("trigger", _labview(tmp_path / "l", frames), _new(tmp_path / "n", _frames(2, WIDE), WIDE, EXTERNAL))
    assert _check(results, FOLLOWS_LABVIEW)["verdict"] == parity.NOT_CHECKED
    assert results["overall"] == parity.PASS and results["scope"] == "trigger timing not checked for LabVIEW"


def test_the_other_parts_do_not_judge_the_trigger(tmp_path):
    results = _compare("dark", _labview(tmp_path / "l", _frames(1, NARROW)),
                       _new(tmp_path / "n", _frames(2, WIDE, times_us=np.arange(FRAMES) * 1700), WIDE),
                       trigger_rate_hz=1000.0)
    assert not any("rigger" in check["check"] for check in results["checks"])


def test_window_trigger_box_and_header_button(qtbot, monkeypatch, tmp_path):
    from PyQt6.QtCore import Qt
    from parity_check.window import ParityWindow

    monkeypatch.setattr(ParityWindow, "show_report", lambda self, path: None)
    window = ParityWindow()
    qtbot.addWidget(window)
    box = window.boxes["trigger"]
    assert box.spn_rate.value() == 1000.0 and window.options().trigger_rate_hz == 1000.0
    box.spn_rate.setValue(500.0)
    assert window.options().trigger_rate_hz == 500.0
    box.spn_rate.setValue(1000.0)
    frames = _frames(1, NARROW)
    frames[:, 0, :14] = 100  # LabVIEW without the camera's timestamp
    header = _labview(tmp_path / "l", frames)
    labview = box.lists[parity.LABVIEW]
    labview.ask_files = lambda: [str(header)]
    assert labview.btn_file.text() == "Add header…" and box.lists[parity.NEW].btn_file.text() == "Add file…"
    qtbot.mouseClick(labview.btn_file, Qt.MouseButton.LeftButton)
    assert "scan.txt: 60 .bin, 160 x 40 px" in labview.list.item(0).text()
    box.lists[parity.NEW].add_paths([str(_new(tmp_path / "n", _frames(2, WIDE), WIDE, EXTERNAL))])
    qtbot.mouseClick(box.btn_compare, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.task is None, timeout=60_000)
    assert box.lbl_verdict.text() == "PASS (trigger timing not checked for LabVIEW)", window.txt_log.toPlainText()
    broken = _labview(tmp_path / "b", _frames(1, NARROW)[:2], text="100_40\n")
    labview.add_paths([str(broken)])
    assert labview.list.count() == 1 and "does not fit scan.txt" in window.txt_log.toPlainText()
