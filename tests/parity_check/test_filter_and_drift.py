"""A noise filter in the camera is named, and dark drift alone never fails a check (synthetic data only).

The sizes follow the lab's recordings of 2026-12-30 and 31: about 130 odd pixels
per 100000, an average dark that changes by 0.1 to 0.4 ADU from one recording to
the next, and harmonics of a few ADU per pixel. Every "drift passes" test has a
real difference of similar size next to it that still has to be found.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from dataclasses import replace
from pathlib import Path

import h5py
import numpy as np
import pytest

from parity_check import read_camera_settings as reader
from parity_check import software_parity as parity
from parity_check import software_parity_filter as noise_filter
from parity_check import software_parity_noise as noise
from parity_check import software_parity_parts as parts
from tests.fakes.triggered_camera import encode_bcd_timestamp
from tests.parity_check import test_software_parity_tc as scans
from tests.parity_check.test_area_header_trigger import _check, _compare, _failing, _labview, _new
from tests.parity_check.test_raw_against_noise import CORNER, HEIGHT, IMAGES, WIDTH, _light, _recording

ON_LABVIEW, ON_NEW = "Noise filter off (LabVIEW)", "Noise filter off (New software)"
ROI = (0, 1016, 400, 1144)  # 128 rows x 400 columns, enough pixels to tell


def _odd_pixels(shape: tuple[int, int], seed: int = 4) -> np.ndarray:
    """What the camera's hot (1.1 per 1000) and cold (0.2 per 1000) pixels add, as in the lab's darks."""
    rng = np.random.default_rng(seed)
    odd, share = np.zeros(shape), rng.random(shape)
    odd[share < 0.0013] = rng.uniform(22, 70, np.count_nonzero(share < 0.0013))
    odd[share < 0.0002] = -rng.uniform(22, 30, np.count_nonzero(share < 0.0002))
    return odd


# --- the noise filter: whole reports --------------------------------------------------

def _pictures(seed: int, *, filtered: bool = False, light: float = 0.0, count: int = 24) -> np.ndarray:
    """What a program saves. A filter replaces every odd pixel by its neighbours' average, in every image."""
    rng, (x0, y0, x1, y1) = np.random.default_rng(seed), ROI
    shape = (y1 - y0, x1 - x0)
    odd = _odd_pixels(shape)
    images = 296 + np.random.default_rng(7).normal(0, 1.5, shape) + odd + rng.normal(0, 4.2, (count, *shape))
    if light:
        y, x = np.arange(shape[0])[:, None], np.arange(shape[1])[None, :]
        for peak in (90, 200, 310):
            images += light * np.exp(-((x - peak) ** 2) / (2 * 9.0 ** 2) - ((y - 64) ** 2) / (2 * 30.0 ** 2))
    if filtered:
        rows, columns = np.nonzero(odd)
        beside = [images[:, np.clip(rows + dy, 0, shape[0] - 1), np.clip(columns + dx, 0, shape[1] - 1)]
                  for dy, dx in ((0, 1), (0, -1), (1, 0), (-1, 0))]
        images[:, rows, columns] = np.mean(beside, axis=0)
    saved = np.rint(images).astype(np.uint16)
    for index, image in enumerate(saved):
        image[0, :14] = encode_bcd_timestamp(index + 1, 800_000_000_000_000 + index * 3000)
    return saved


def _new_files(folder: Path, frames: np.ndarray, setting: str | None = "off") -> Path:
    _new(folder, frames, ROI)
    if setting is not None:
        with h5py.File(folder / "step_0000.h5", "r+") as h5:
            h5.attrs["camera_noise_filter"] = setting
    return folder


def test_a_noise_filter_in_labview_is_named_at_the_top_of_the_report(tmp_path):
    new = _new_files(tmp_path / "n", _pictures(2))
    results = _compare("dark", _labview(tmp_path / "l", _pictures(1, filtered=True)), new)
    found = _check(results, ON_LABVIEW)
    assert found["verdict"] == parity.FAIL and "LabVIEW dark: only 0 of 51200 pixels" in found["detail"]
    assert results["overall"] == parity.DIFFERENT and _check(results, ON_NEW)["verdict"] == parity.PASS
    report = (Path(results["output_dir"]) / "report.md").read_text(encoding="utf-8")
    top = report[:report.index("## Motor position")]
    assert "noise filter was on" in top and "press GO" in top  # what happened, and what to do about it
    usual = _compare("dark", _labview(tmp_path / "u", _pictures(3)), new)
    assert _check(usual, ON_LABVIEW)["verdict"] == parity.PASS and usual["overall"] == parity.PASS, _failing(usual)
    assert "noise filter was on" not in (Path(usual["output_dir"]) / "report.md").read_text(encoding="utf-8")


def test_the_filter_is_found_in_hhg_and_in_the_dark_that_is_subtracted(tmp_path):
    new = _new_files(tmp_path / "n", _pictures(2, light=40))
    plain, changed = (_labview(tmp_path / name, _pictures(seed, light=40, filtered=on))
                      for name, seed, on in (("h", 1, False), ("f", 5, True)))
    new_dark = _new_files(tmp_path / "dn", _pictures(4))
    dark, changed_dark = (_labview(tmp_path / name, _pictures(seed, filtered=on))
                          for name, seed, on in (("d", 3, False), ("df", 6, True)))
    assert _check(_compare("hhg", plain, new, [dark, new_dark]), ON_LABVIEW)["verdict"] == parity.PASS
    lit = _check(_compare("hhg", changed, new, [dark, new_dark]), ON_LABVIEW)
    assert lit["verdict"] == parity.FAIL and "hhg" in lit["detail"] and "LabVIEW dark" not in lit["detail"]
    subtracted = _check(_compare("hhg", plain, new, [changed_dark, new_dark]), ON_LABVIEW)
    assert subtracted["verdict"] == parity.FAIL and "LabVIEW dark" in subtracted["detail"]


def test_labview_alone_is_checked_too(tmp_path):
    for name, on, verdict in (("f", True, parity.FAIL), ("u", False, parity.PASS)):
        found = parts.find_recordings(_labview(tmp_path / name, _pictures(1, filtered=on)), parity.LABVIEW)
        results = parts.run_part("dark", found, options=parity.ParityOptions(make_figures=False), log=lambda *_: None)
        assert _check(results, ON_LABVIEW)["verdict"] == verdict


@pytest.mark.parametrize("setting, verdict", [("off", parity.PASS), ("not supported", parity.PASS), ("on", parity.FAIL),
                                              ("on & hot pixel correction", parity.FAIL), ("unknown", parity.NOT_CHECKED),
                                              (None, parity.NOT_CHECKED)])
def test_the_new_software_s_own_setting_counts(tmp_path, setting, verdict):
    results = _compare("dark", _labview(tmp_path / "l", _pictures(1)), _new_files(tmp_path / "n", _pictures(2), setting))
    assert _check(results, ON_NEW)["verdict"] == verdict
    assert _check(results, ON_LABVIEW)["verdict"] == parity.PASS


def test_the_filter_is_found_in_a_tc_scan_of_summed_images(tmp_path, monkeypatch):
    monkeypatch.setattr(noise_filter, "MIN_PIXELS", 1000)  # the made-up scans are small
    plain, odd = scans._images, 3 * _odd_pixels((scans.HEIGHT, scans.WIDTH), seed=2)
    odd[5, 40], odd[8, 80], odd[3, 110] = 60, 90, 75
    monkeypatch.setattr(scans, "_images", lambda *a, filtered=False, **k: plain(*a, **k) + (0 if filtered else odd))
    faint = {"brightness": 0.02}  # these harmonics are 3 pixels wide: bright ones would have odd pixels of their own
    new = scans._new_scan(tmp_path / "q", 10, **faint)
    for name, on, verdict in (("p", True, parity.FAIL), ("r", False, parity.PASS)):  # LabVIEW: sums of 20 images
        results = scans._run(tmp_path, [scans._labview_scan(tmp_path / name, 0, filtered=on, **faint)], [new])
        assert _check(results, ON_LABVIEW)["verdict"] == verdict
        report = (Path(results["output_dir"]) / "report.md").read_text(encoding="utf-8")
        assert ("noise filter was on" in report[:report.index("## Raw look")]) is on


# --- the noise filter: when it cannot be told -------------------------------------------

def _summary(software: str, order: int, extra, **settings) -> parity.BlockSummary:
    found = _recording(software, order, extra=extra, kind=parity.DARK)
    return replace(found, settings={**found.settings, **settings})


def _filter_verdicts(*summaries: parity.BlockSummary) -> dict[str, str]:
    checks, _ = noise_filter.filter_checks(summaries)
    return {check["check"]: check["verdict"] for check in checks}


def test_a_camera_without_odd_pixels_or_a_picture_too_small_is_not_blamed():
    odd = _odd_pixels((HEIGHT, WIDTH))
    clean = [_summary(parity.LABVIEW, 1, 0.0), _summary(parity.NEW, 2, 0.0, camera_noise_filter="off")]
    assert _filter_verdicts(*clean) == {ON_LABVIEW: parity.NOT_CHECKED, ON_NEW: parity.PASS}
    small = [replace(s, mean_image=s.mean_image[:20], first_image=s.first_image[:20]) for s in clean]
    assert _filter_verdicts(*small)[ON_LABVIEW] == parity.NOT_CHECKED
    seen = [clean[0], _summary(parity.NEW, 2, odd, camera_noise_filter="off")]
    assert _filter_verdicts(*seen)[ON_LABVIEW] == parity.FAIL  # the same LabVIEW picture, now that the camera has some


def test_strong_light_is_not_taken_for_a_filter():
    """Bright pictures scatter more from pixel to pixel; the odd pixels stay as high as they are."""
    odd = _odd_pixels((HEIGHT, WIDTH))
    rough = np.random.default_rng(9).normal(0, 5.0, (HEIGHT, WIDTH))
    new = _summary(parity.NEW, 2, odd + 400 + rough, camera_noise_filter="off")
    assert _filter_verdicts(_summary(parity.LABVIEW, 1, odd), new)[ON_LABVIEW] == parity.PASS
    assert _filter_verdicts(_summary(parity.LABVIEW, 1, odd + 400 + rough), new)[ON_LABVIEW] == parity.PASS
    glaring = _summary(parity.LABVIEW, 1, 400 + 4 * rough)  # nothing can be seen here
    assert _filter_verdicts(glaring, new)[ON_LABVIEW] == parity.NOT_CHECKED


# --- dark drift: the dark map --------------------------------------------------------------

def _drift(size: float) -> np.ndarray:
    """How the lab's dark changes between recordings: a new level, more at the outer rows, a little along x."""
    rows = np.abs(np.arange(HEIGHT) + CORNER[0] - (noise.SENSOR_ROWS - 1) / 2) / 64
    along = np.cos(np.linspace(0, 2 * np.pi, WIDTH))
    shape = 0.6 + 0.8 * rows[:, None] + 0.15 * along[None, :]
    return size * shape / np.sqrt(np.mean(shape ** 2))


def _dark_report(new_extra, labview_extra=0.0) -> dict:
    darks = [_recording(parity.LABVIEW, 1, extra=labview_extra, kind=parity.DARK),
             _recording(parity.NEW, 2, extra=new_extra, kind=parity.DARK)]
    return parity.compare_blocks(darks, parity.ParityOptions(focus=parity.DARK), None,
                                 {parity.DARK: noise.compare_noise(darks, parity.DARK, CORNER)})


def test_dark_drift_does_not_fail_the_dark_map():
    found = _dark_report(_drift(0.45))
    dark_map = _check(found, "Dark map, pixel by pixel")
    assert found["dark"]["map_rms"]["ratio"] > 1.5  # far more than the noise of 1000 images: only drift explains it
    assert dark_map["verdict"] == parity.PASS and "drift" in dark_map["detail"]
    assert found["dark"]["map_rms"]["beyond_noise_adu"] == pytest.approx(0.45, abs=0.03)
    assert found["overall"] == parity.PASS, _failing(found)


def _sensor() -> np.ndarray:
    """The fixed pixel pattern that ``_recording`` gives both programs."""
    return np.random.default_rng(7).normal(0, 1.5, (HEIGHT, WIDTH))


@pytest.mark.parametrize("what, labview, new", [
    ("a level beyond the limit", 0.0, 0.7),
    ("a noise filter", 0.0, _odd_pixels((HEIGHT, WIDTH))),
    ("pixels one column off", 0.0, np.roll(_sensor(), 1, axis=1) - _sensor()),
    ("a correction of every pixel", 0.0, -0.6 * _sensor()),
    ("rounding to steps of 4", 0.0, np.random.default_rng(5).uniform(-2, 2, (HEIGHT, WIDTH))),
])
def test_real_changes_of_the_pixels_still_fail_the_dark_map(what, labview, new):
    found = _dark_report(new, labview)
    assert _check(found, "Dark map, pixel by pixel")["verdict"] == parity.DIFFERENT, what
    assert found["overall"] == parity.DIFFERENT


# --- dark drift: the harmonics ----------------------------------------------------------------

def _patches(size: float, seed: int = 21) -> np.ndarray:
    """What the camera's pixels changed by since the dark was recorded: patches of 8 x 8 pixels (ADU, RMS).

    0.1 does to a harmonic what is left between the two darks of 2026-12-30 and 31: 2 % of 5000 counts, 0.6 px in y.
    """
    patches = np.random.default_rng(seed).normal(0, size, (HEIGHT // 8, WIDTH // 8 + 1))
    return np.kron(patches, np.ones((8, 8)))[:, :WIDTH]


def _hhg_report(new_light=None, *, drift: float = 0.0, flicker: float = 0.0, patches: float = 0.0,
                strength: float = 1.0) -> dict:
    """LabVIEW, new, LabVIEW again, and a dark from each. ``drift`` and ``patches``: since the new software's dark
    (ADU, RMS); ``flicker``: the level of its whole pictures changes from image to image (ADU)."""
    plan = [(parity.LABVIEW, parity.DARK, 0.0, 0.0), (parity.LABVIEW, parity.HHG, _light(), 0.0),
            (parity.NEW, parity.HHG, _light() if new_light is None else new_light, _drift(1.0) * drift + _patches(patches)),
            (parity.LABVIEW, parity.HHG, _light(), -_drift(1.0) * drift / 3), (parity.NEW, parity.DARK, 0.0, 0.0)]
    made = []
    for order, (software, kind, light, change) in enumerate(plan, start=1):
        found = replace(_recording(software, order, strength * light, change, kind=kind), rows=(0, HEIGHT))
        if flicker and (software, kind) == (parity.NEW, parity.HHG):
            level = np.random.default_rng(1).normal(0, flicker * HEIGHT, (IMAGES, 1))
            found = replace(found, spectra=found.spectra + level)
        made.append(found)
    return _compared(made)


def _compared(made: list[parity.BlockSummary]) -> dict:
    """The HHG checks. 1000 images fix the correlation of consecutive ones only roughly, so it gets a loose limit."""
    loose = dict(parity.DEFAULT_TOLERANCES, harmonic_lag1_autocorrelation=("abs", 1.0),
                 total_lag1_autocorrelation=("abs", 1.0))
    return parity.compare_blocks(made, parity.ParityOptions(focus=parity.HHG, tolerances=loose), None,
                                 {parity.HHG: noise.compare_noise(made, parity.HHG, CORNER)})


def _harmonics(results: dict) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for row in results["metrics"]:
        found.setdefault(row["metric"], set()).add(row["verdict"])
    return found


def test_a_dark_that_drifted_since_does_not_change_the_harmonics():
    for change in ({"drift": 0.36}, {"drift": -0.36}, {"flicker": 0.4}):  # as measured on 2026-12-30 and 31
        found = _hhg_report(**change)
        assert found["hhg"]["dark_subtracted"] and len(found["hhg"]["windows"]) == 3
        failing = {name: verdicts for name, verdicts in _harmonics(found).items() if verdicts != {parity.PASS}}
        assert not failing, change
        assert found["overall"] == parity.PASS, _failing(found)


@pytest.mark.parametrize("metric, change", [("harmonic_yield_adu", {"scale": 0.9}), ("total_yield_adu", {"scale": 1.1}),
                                            ("harmonic_centroid_x_px", {"shift": 1.0})])
def test_real_changes_of_the_harmonics_are_still_found_in_spite_of_the_drift(metric, change):
    found = _hhg_report(_light(**change), drift=0.36)
    assert _harmonics(found)[metric] == {parity.DIFFERENT} and found["overall"] == parity.DIFFERENT
    if "scale" in change:
        for row in found["metrics"]:
            if row["metric"] == metric:  # and by the right amount, although the dark drifted
                assert row["new_mean"] / row["labview_mean"] == pytest.approx(change["scale"], abs=0.02)


def test_a_harmonic_too_faint_for_the_limits_is_not_called_different(monkeypatch):
    """What the camera's pixels change by after the dark moves a harmonic of 5000 counts by more than the limits."""
    faint = {"strength": 0.25, "patches": 0.1}
    found = _hhg_report(**faint)
    verdicts = _harmonics(found)
    assert parity.DIFFERENT not in set().union(*verdicts.values()), verdicts
    assert parity.NOT_CHECKED in verdicts["harmonic_centroid_y_px"]
    assert "too faint" in _check(found, "Metric harmonic_centroid_y_px")["detail"]
    assert found["overall"] != parity.DIFFERENT, _failing(found)
    for metric, light in (("harmonic_yield_adu", _light(scale=0.7)), ("harmonic_centroid_x_px", _light(shift=4.0))):
        assert parity.DIFFERENT in _harmonics(_hhg_report(light, **faint))[metric]  # what is really there is found
    bright = _harmonics(_hhg_report(strength=4.0, patches=0.1))
    assert all(verdict == {parity.PASS} for verdict in bright.values()), bright
    monkeypatch.setattr(parity, "leftover_of_the_dark", lambda old, new, windows: [{} for _ in windows])
    assert parity.DIFFERENT in set().union(*_harmonics(_hhg_report(**faint)).values())  # the false alarm it prevents


def test_what_the_camera_alone_can_change_is_measured_beside_the_light():
    light, windows = _light(0.25), [(170, 230), (420, 480), (670, 730)]
    same = parity.leftover_of_the_dark(light, light, windows)
    assert len(same) == 3 and all(set(one.values()) == {0.0} for one in same)
    inside = []
    for seed in range(40):
        changed = light + _patches(0.1, seed)
        for (first, end), limits in zip(windows, parity.leftover_of_the_dark(light, changed, windows)):
            before, after = (parity.shape_of_light(parity.light_in_window(image, first, end)) for image in (light, changed))
            inside += [abs(after[key] - before[key]) <= limit for key, limit in limits.items()]
    assert len(inside) == 40 * 3 * 5 and np.mean(inside) == pytest.approx(0.95, abs=0.04)  # a 95 % interval
    assert parity.leftover_of_the_dark(light, light, [(0, 850)]) == [{}]  # light everywhere: no place to measure


@pytest.mark.parametrize("delta, leftover, verdict", [
    (0.15, 0.0, parity.DIFFERENT), (0.15, 0.08, parity.INCONCLUSIVE), (0.25, 0.2, parity.INCONCLUSIVE),
    (0.35, 0.2, parity.DIFFERENT), (0.01, 0.0, parity.PASS), (0.01, 0.05, parity.PASS), (0.01, 0.2, parity.INCONCLUSIVE)])
def test_what_the_camera_can_change_counts_on_top_of_the_tolerance(delta, leftover, verdict):
    found, low, high = parity.judge_difference(delta, 0.01, 6, 0.1, leftover)
    assert found == verdict and (high - low) / 2 == pytest.approx(np.hypot(leftover, 0.01 * 2.447), abs=1e-3)
    values, is_new, errors = np.array([1.0, 1.0 + delta]), np.array([0, 1]), [(0.007, 3), (0.007, 3)]
    assert parity.judge_few_recordings(values, is_new, errors, 0.1, True, leftover)["verdict"] == verdict


@pytest.mark.filterwarnings("ignore:Mean of empty slice")
def test_a_program_whose_pictures_are_empty_does_not_stop_the_report():
    """Constant pictures have a yield of exactly 0, and the fluctuation is divided by it."""
    made = []
    for order, (software, kind) in enumerate([(parity.LABVIEW, parity.HHG), (parity.NEW, parity.HHG)], start=1):
        found = replace(_recording(software, order, _light(), kind=kind), rows=(0, HEIGHT))
        if software == parity.NEW:
            empty = np.full((HEIGHT, WIDTH), 295.0)
            found = replace(found, mean_image=empty, part_images=[empty] * 4,
                            spectra=np.full((IMAGES, WIDTH), 295.0 * HEIGHT))
        made.append(found)
    found = _compared(made)
    assert found["overall"] == parity.DIFFERENT and "harmonic_yield_adu" in _harmonics(found)


def test_yields_hold_the_light_only_even_without_darks():
    made = [replace(_recording(software, order, _light(), extra), rows=(0, HEIGHT))
            for order, (software, extra) in enumerate([(parity.LABVIEW, 0.0), (parity.NEW, 0.3)], start=1)]
    found = _compared(made)
    assert not found["hhg"]["dark_subtracted"]
    rows = [row for row in found["metrics"] if row["metric"] == "harmonic_yield_adu"]
    assert len(rows) == 3 and all(row["verdict"] == parity.PASS for row in rows)
    for row, height in zip(rows, (8.0, 5.0, 10.0)):
        # 91 % of the light is in the picture, and its faint sides (about a tenth) go with the level beside it. The
        # dark level alone would be 295 ADU x 120 rows x 100 columns = 3,500,000.
        assert row["labview_mean"] == pytest.approx(0.8 * height * 14 * 35 * 2 * np.pi, rel=0.08)


def test_light_in_a_window_is_what_stands_above_a_straight_line_between_its_sides():
    x = np.arange(60.0)
    peak = 100 * np.exp(-((x - 30) ** 2) / (2 * 3.0 ** 2))
    slopes = np.array([[0.0, 0.0], [50.0, 0.4], [-7.0, -0.1]])  # level and slope of three images
    images = peak + slopes[:, :1] + slopes[:, 1:] * x
    np.testing.assert_allclose(parity.light_in_window(images, 10, 50).sum(axis=1), peak.sum(), rtol=1e-4)
    np.testing.assert_allclose(parity.light_in_window(images[:2, 25:] - slopes[:2, 1:] * x[25:], 0, 30).sum(axis=1),
                               peak[25:55].sum(), rtol=1e-4)  # at the edge of the picture: a level, from the other side
    for first, end in ((28, 33), (0, 60)):  # no room for sides: the counts as they are, never a silent zero
        np.testing.assert_array_equal(parity.light_in_window(images, first, end), images[:, first:end])


def test_equal_harmonics_are_drawn_equally_high_although_the_dark_drifted():
    windows, light = [(150, 250), (400, 500), (650, 750)], _light().sum(axis=0)
    drawn = parity.spectrum_as_drawn(light, windows)
    drifted = parity.spectrum_as_drawn(light + (_drift(0.36) + _patches(0.1)).sum(axis=0), windows)
    peaks = [200, 450, 700]
    assert drifted[peaks] == pytest.approx(drawn[peaks], rel=0.05) and drawn[peaks].max() > 0.01
    for shifted in ([(-50, 40), (900, 990)], []):  # windows outside the picture, or none at all
        assert np.isfinite(parity.spectrum_as_drawn(light, shifted)).all()
    assert not parity.spectrum_as_drawn(np.zeros(900), windows).any()


def test_a_drifted_dark_does_not_change_the_depth_of_a_tc_scan(tmp_path, monkeypatch):
    plain = scans._images
    monkeypatch.setattr(scans, "_images", lambda *a, level=0.0, **k: plain(*a, **k) + level)
    faint = {"brightness": 0.03}
    darks = [*parts.find_recordings(scans._labview_scan(tmp_path / "x", 1, steps=2, light=False), parity.LABVIEW),
             *parts.find_recordings(scans._new_scan(tmp_path / "y", 3, steps=2, light=False), parity.NEW)]
    labview = [scans._labview_scan(tmp_path / name, minute, **faint) for name, minute in (("p", 0), ("r", 20))]
    drifted = scans._run(tmp_path, labview, [scans._new_scan(tmp_path / "q", 10, level=4.0, **faint)], darks)
    assert drifted["dark_subtracted"] and _check(drifted, "Oscillation depth")["verdict"] == parity.PASS
    weaker = scans._run(tmp_path, labview, [scans._new_scan(tmp_path / "s", 10, level=4.0, depth=0.4, **faint)], darks)
    assert _check(weaker, "Oscillation depth")["verdict"] == parity.DIFFERENT


# --- reading the camera back ----------------------------------------------------------------------

def test_a_reading_after_the_new_software_says_what_it_cannot_show(tmp_path, capsys):
    labview = {"Exposure": "1 ms", "ROI Y (counted from 1)": "Y 1017 to 1144", "Noise filter": "off"}
    assert reader.main(ask=lambda _: "1", read=lambda: labview, folder=tmp_path) == 0
    said = capsys.readouterr().out
    assert "after it closed" not in said and "Check the ROI" in said and "ON" not in said
    assert reader.main(ask=lambda _: "2", read=lambda: {**labview, "Exposure": "100 ms"}, folder=tmp_path) == 0
    said = capsys.readouterr().out
    assert "after it closed" in said and ".h5" in said and "Check the ROI" not in said
    assert "after it closed" in (tmp_path / "camera_settings.txt").read_text(encoding="utf-8")


def test_a_filter_that_is_on_is_said_right_after_reading_the_camera(tmp_path, capsys):
    assert reader.main(ask=lambda _: "1", read=lambda: {"Noise filter": "on"}, folder=tmp_path) == 0
    assert "noise filter is ON" in capsys.readouterr().out
    assert reader.main(ask=lambda _: "1", read=lambda: {"Noise filter": reader.NOT_AVAILABLE}, folder=tmp_path) == 0
    assert "noise filter is ON" not in capsys.readouterr().out
