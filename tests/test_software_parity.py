"""Tests for the LabVIEW vs new-software parity comparison (synthetic data only)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import h5py
import numpy as np
import pytest

from hhg_control.camera.analysis import software_parity as parity
from hhg_control.camera.analysis import software_parity_folders as folders
from hhg_control.camera.drivers.pco_timestamp import encode_bcd_timestamp

HEIGHT, WIDTH = 24, 160
PEAKS_X = (20, 45, 70, 95, 120, 145)
FRAMES = 60
DARK_ORDER = ("labview", "new", "new", "labview")
HHG_ORDER = ("labview", "new", "new", "labview", "labview", "new", "new", "labview")
# The synthetic blocks are short, so shot-noise-limited quantities get loose limits;
# the tests check the machinery, not the lab's acceptance values.
LOOSE = dict(parity.DEFAULT_TOLERANCES, harmonic_rel_fluctuation=("rel", 0.6),
             total_rel_fluctuation=("rel", 0.6), harmonic_lag1_autocorrelation=("abs", 1.0),
             total_lag1_autocorrelation=("abs", 1.0), harmonic_yield_adu=("rel", 0.1),
             total_yield_adu=("rel", 0.1), harmonic_width_y_px=("abs", 0.8),
             harmonic_centroid_y_px=("abs", 0.8))


def _sensor_pattern() -> np.ndarray:
    """Fixed per-pixel offsets (about 100 ADU) and three hot pixels: the same sensor for both programs."""
    rng = np.random.default_rng(7)
    pattern = 100.0 + rng.normal(0.0, 2.0, (HEIGHT, WIDTH))
    for y, x in ((5, 30), (17, 88), (9, 150)):
        pattern[y, x] += 200.0
    return pattern


def _frames(order: int, *, light: bool, offset: float = 0.0, flip: bool = False,
            skip_at: int | None = None, frames: int = FRAMES, timestamp: bool = True,
            gain: float = 1.0) -> tuple[np.ndarray, list[int]]:
    """Synthetic uint16 frames (slow drift over the session) and their camera counters.

    With ``timestamp`` the counter and time are written into row 0 as the pco.edge's BCD timestamp.
    """
    rng = np.random.default_rng(1000 + order)
    pattern = _sensor_pattern()
    y = np.arange(HEIGHT)[:, None]
    x = np.arange(WIDTH)[None, :]
    common = rng.lognormal(0.0, 0.1, frames)
    stack = []
    for index in range(frames):
        image = pattern + offset + rng.normal(0.0, 2.0, (HEIGHT, WIDTH))
        if light:
            for number, peak in enumerate(PEAKS_X):
                amplitude = gain * 400.0 * (1 - 0.1 * number) * (1 + 0.01 * order) * common[index] * rng.lognormal(0, 0.05)
                image += amplitude * np.exp(-((x - peak) ** 2) / (2 * 2.5 ** 2) - ((y - 12) ** 2) / (2 * 4.0 ** 2))
        stack.append(image)
    data = np.clip(np.rint(np.stack(stack)), 0, 65535).astype(np.uint16)
    if flip:
        data = data[:, :, ::-1].copy()
    counters = [order * 10_000 + index for index in range(frames)]
    if skip_at is not None:
        counters = counters[:skip_at] + [value + 1 for value in counters[skip_at:]]
    if timestamp:
        for index, counter in enumerate(counters):
            data[index, 0, :14] = encode_bcd_timestamp(counter, 800_000_000_000_000 + counter * 1000)
    return data, counters


def _write_new(folder: Path, frames: np.ndarray, counters: list[int], order: int, timestamp: bool = True, *,
               file_name: str = "step_0000.h5", run_id: str | None = None, started: str | None = None,
               num_frames: int | None = None) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    with h5py.File(folder / file_name, "w") as h5:
        h5.create_dataset("images", data=frames)
        h5.attrs.update(schema_version="2.0", complete=True, frames_written=len(frames),
                        run_id=run_id or f"run{order}",
                        scan_step_index=0, exposure_time_s=0.001, roi_bounds=[0, 0, WIDTH, HEIGHT],
                        camera_timestamp_mode="binary" if timestamp else "off", readout_mode="ROLLING",
                        camera_serial="SIM")
        if started is not None:
            h5.attrs["acquisition_timestamp_utc_iso8601"] = started
        if num_frames is not None:
            h5.attrs["num_frames"] = num_frames
        h5.create_dataset("frame_metadata/json", data=[json.dumps({"frame_id": c}) for c in counters],
                          dtype=h5py.string_dtype("utf-8"))


def _write_labview(folder: Path, images: np.ndarray, *, three_numbers: bool = False) -> None:
    folder.mkdir(parents=True)
    size = f"1_{WIDTH}_{HEIGHT}" if three_numbers else f"{WIDTH}_{HEIGHT}"
    (folder / "scan.txt").write_text(f"HHG plain spectrum\nwidth_height\n{size}\n", encoding="latin-1")
    for index, image in enumerate(images):
        image.astype(">u4").tofile(folder / f"scan_{index}.bin")


def _session(tmp_path: Path, *, new_offset: float = 0.0, new_flip: bool = False, labview_sum: int | None = None,
             new_skip_block: int | None = None, expected: int | None = FRAMES, new_timestamp: bool = True,
             labview_darks: bool = True, new_gain: float = 1.0,
             plan: list[tuple[str, str]] | None = None) -> Path:
    """Write a session (default: 4 dark + 8 HHG blocks, interleaved) and its manifest."""
    rows = ["order,software,kind,path,expected_frames,notes"]
    plan = plan or [(software, "dark") for software in DARK_ORDER] + [(software, "hhg") for software in HHG_ORDER]
    for order, (software, kind) in enumerate(plan, start=1):
        new = software == "new"
        frames, counters = _frames(order, light=kind == "hhg", offset=new_offset if new else 0.0,
                                   flip=new and new_flip, timestamp=new_timestamp or not new,
                                   gain=new_gain if new else 1.0,
                                   skip_at=FRAMES // 2 if new and order == new_skip_block else None)
        if kind == "dark" and not new and not labview_darks:
            continue
        folder = tmp_path / f"{kind}_{order:02d}_{software}"
        count = expected
        if new:
            _write_new(folder, frames, counters, order, timestamp=new_timestamp)
        else:
            images = frames
            if labview_sum:
                images = frames.astype(np.uint32).reshape(-1, labview_sum, HEIGHT, WIDTH).sum(axis=1)
                count = None if expected is None else expected // labview_sum
            _write_labview(folder, images, three_numbers=order % 2 == 0)
        rows.append(f"{order},{software},{kind},{folder.name},{'' if count is None else count},")
    manifest = tmp_path / "manifest.csv"
    manifest.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return manifest


def _verdicts(results: dict) -> dict[str, str]:
    return {check["check"]: check["verdict"] for check in results["checks"]}


def _run(manifest: Path, tmp_path: Path, **overrides):
    options = parity.ParityOptions(tolerances=dict(LOOSE), **overrides)
    return parity.run_parity_comparison(manifest, tmp_path / "report", options, log=lambda *_: None)


# --- whole-session behaviour ------------------------------------------------

def test_equivalent_programs_pass_and_report_is_written(tmp_path):
    results = _run(_session(tmp_path), tmp_path)
    verdicts = _verdicts(results)
    assert results["overall"] == parity.PASS, [c for c in results["checks"] if c["verdict"] != parity.PASS]
    assert verdicts["Image size"] == parity.PASS
    assert verdicts["Orientation (dark fixed pattern)"] == parity.PASS
    assert verdicts["Frame count and order (LabVIEW)"] == parity.PASS
    assert verdicts["Frame count and order (New software)"] == parity.PASS
    assert len(results["hhg"]["windows"]) == len(PEAKS_X)
    report = tmp_path / "report"
    for name in ("report.html", "report.md", "results.json", "harmonic_windows.json", "blocks_used.csv",
                 "raw_look.h5"):
        assert (report / name).is_file()
    assert (report / "figures" / "hhg_mean_spectra.png").is_file()
    stored = json.loads((report / "results.json").read_text(encoding="utf-8"))
    assert stored["overall"] == parity.PASS
    centroids = [row for row in stored["metrics"] if row["metric"] == "harmonic_centroid_x_px"]
    assert [round(row["labview_mean"]) for row in centroids] == list(PEAKS_X)


def test_flipped_new_software_images_are_reported(tmp_path):
    results = _run(_session(tmp_path, new_flip=True), tmp_path)
    verdicts = _verdicts(results)
    assert verdicts["Orientation and position (HHG spectra)"] == parity.FAIL
    assert verdicts["Orientation (dark fixed pattern)"] == parity.FAIL
    assert results["geometry"]["x_alignment"]["flipped"] is True
    assert results["overall"] == parity.DIFFERENT


def test_dark_offset_in_new_software_is_different(tmp_path):
    results = _run(_session(tmp_path, new_offset=3.0), tmp_path)
    dark = [row for row in results["metrics"] if row["metric"] == "dark_mean_adu"][0]
    assert dark["verdict"] == parity.DIFFERENT
    assert dark["delta"] == pytest.approx(3.0, abs=0.2)
    assert results["overall"] == parity.DIFFERENT


def test_yield_difference_beyond_the_test_tolerance_is_different(tmp_path):
    results = _run(_session(tmp_path, new_gain=1.3), tmp_path)
    yields = [row for row in results["metrics"] if row["metric"] == "harmonic_yield_adu"]
    assert yields and all(row["verdict"] == parity.DIFFERENT for row in yields)
    for row in yields:
        assert row["delta"] / row["labview_mean"] == pytest.approx(0.3, abs=0.05)
    assert results["overall"] == parity.DIFFERENT


def test_report_folder_inside_a_data_folder_is_refused(tmp_path):
    manifest = _session(tmp_path)
    options = parity.ParityOptions(tolerances=dict(LOOSE), make_figures=False)
    with pytest.raises(ValueError, match="inside the data"):
        parity.run_parity_comparison(manifest, tmp_path / "hhg_06_new" / "report", options, log=lambda *_: None)
    assert not (tmp_path / "hhg_06_new" / "report").exists()


def test_missing_frame_is_found_by_the_camera_counter(tmp_path):
    results = _run(_session(tmp_path, new_skip_block=6), tmp_path)
    check = [c for c in results["checks"] if c["check"] == "Frame count and order (New software)"][0]
    assert check["verdict"] == parity.FAIL
    assert "1 missing" in check["detail"]
    # The saved frame_id metadata follows the camera counter, so it shows the same gap.
    assert "irregular frame_id" in check["detail"]
    other = [c for c in results["checks"] if c["check"] == "Frame count and order (LabVIEW)"][0]
    assert other["verdict"] == parity.PASS


def test_frame_ids_are_checked_when_the_camera_timestamp_is_off(tmp_path):
    results = _run(_session(tmp_path / "ok", new_timestamp=False), tmp_path / "ok")
    assert _verdicts(results)["Frame count and order (New software)"] == parity.PASS
    results = _run(_session(tmp_path / "gap", new_timestamp=False, new_skip_block=7), tmp_path / "gap")
    check = [c for c in results["checks"] if c["check"] == "Frame count and order (New software)"][0]
    assert check["verdict"] == parity.FAIL and "irregular frame_id" in check["detail"]


def test_hhg_yields_are_not_dark_subtracted_when_one_program_lacks_darks(tmp_path):
    results = _run(_session(tmp_path, labview_darks=False), tmp_path)
    assert _verdicts(results)["Dark subtraction of HHG data"] == parity.INFO
    assert results["hhg"]["dark_subtracted"] is False
    yields = [row for row in results["metrics"] if row["metric"] == "harmonic_yield_adu"]
    assert yields and all(row["verdict"] == parity.PASS for row in yields)
    assert _verdicts(results)["Dark frames"] == parity.NOT_CHECKED
    assert not any(row["metric"].startswith("dark_") for row in results["metrics"])


def test_wrong_expected_count_fails(tmp_path):
    results = _run(_session(tmp_path, expected=FRAMES + 1), tmp_path)
    assert _verdicts(results)["Frame count and order (LabVIEW)"] == parity.FAIL


def test_labview_sums_are_compared_with_summed_new_frames(tmp_path):
    results = _run(_session(tmp_path, labview_sum=4), tmp_path,
                   labview_image=parity.LabviewImageKind.parse("sum:4"))
    verdicts = _verdicts(results)
    assert verdicts["Frame count and order (LabVIEW)"] == parity.NOT_CHECKED
    assert verdicts["Frame count and order (New software)"] == parity.PASS
    yields = [row for row in results["metrics"] if row["metric"] == "harmonic_yield_adu"]
    assert yields and all(row["verdict"] == parity.PASS for row in yields)
    assert not any(row["metric"] == "saturated_pixel_fraction" for row in results["metrics"])


def test_reviewed_harmonic_windows_are_used(tmp_path):
    manifest = _session(tmp_path)
    windows = tmp_path / "windows.json"
    windows.write_text(json.dumps({"schema_version": "1.0", "image_shape_yx": [HEIGHT, WIDTH], "harmonics": [
        {"label": "H11", "x_start": 15, "x_stop": 26}, {"label": "H13", "x_start": 40, "x_stop": 51}]}))
    results = _run(manifest, tmp_path, harmonics_path=windows)
    labels = {row["label"] for row in results["metrics"] if row["metric"] == "harmonic_yield_adu"}
    assert labels == {"H11", "H13"}


def test_existing_report_folder_is_not_reused(tmp_path):
    manifest = _session(tmp_path)
    (tmp_path / "report").mkdir()
    (tmp_path / "report" / "old.txt").write_text("keep")
    with pytest.raises(FileExistsError):
        _run(manifest, tmp_path)


def _cli():
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "compare_labview_and_new_software.py"
    spec = importlib.util.spec_from_file_location("compare_cli", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_exit_codes_and_template(tmp_path):
    module = _cli()
    template = tmp_path / "template.csv"
    assert module.main(["--write-template", str(template)]) == 0
    assert "order,software,kind,path,expected_frames,notes" in template.read_text()
    manifest = _session(tmp_path / "session", new_offset=3.0)
    assert module.main([str(manifest), "--output", str(tmp_path / "out"), "--no-figures"]) == 2
    assert module.main([str(tmp_path / "missing.csv")]) == 1


# --- readers ------------------------------------------------------------------

def test_labview_header_parsing(tmp_path):
    two = tmp_path / "a.txt"
    two.write_text("Scan header\n1392_1040\n")
    assert parity.parse_labview_shape(two) == (1392, 1040)
    three = tmp_path / "b.txt"
    three.write_text("Scan header\n5_640_480\n")
    assert parity.parse_labview_shape(three) == (640, 480)
    ambiguous = tmp_path / "c.txt"
    ambiguous.write_text("2026_12_20\n640_480\n")
    with pytest.raises(ValueError, match="labview-shape"):
        parity.parse_labview_shape(ambiguous)


def test_labview_files_are_ordered_numerically_and_read_unchanged(tmp_path):
    (tmp_path / "run.txt").write_text("4_2\n")
    values = {}
    for number in (10, 2, 1):
        image = np.full((2, 4), number, dtype=np.uint32)
        image[1, 3] = 70000 + number  # above 16 bits: kept, not saturated
        image.astype(">u4").tofile(tmp_path / f"run_{number}.bin")
        values[number] = image
    images, headers = parity.find_labview_images(tmp_path)
    assert [path.name for path in images] == ["run_1.bin", "run_2.bin", "run_10.bin"]
    assert headers == [tmp_path / "run.txt"]
    read = parity.read_labview_file(images[2], 4, 2)
    assert read.shape == (1, 2, 4) and read.dtype == np.uint32
    np.testing.assert_array_equal(read[0], values[10])
    # Row-major x-fastest layout, as MATLAB fread(fid, [width height]) reads it.
    (tmp_path / "order.bin").write_bytes(np.arange(8, dtype=">u4").tobytes())
    np.testing.assert_array_equal(parity.read_labview_file(tmp_path / "order.bin", 4, 2)[0],
                                  [[0, 1, 2, 3], [4, 5, 6, 7]])
    (tmp_path / "short.bin").write_bytes(b"\x00" * 16)
    with pytest.raises(ValueError, match="uint16"):
        parity.read_labview_file(tmp_path / "short.bin", 4, 2)


def test_labview_non_numeric_suffix_is_refused(tmp_path):
    (tmp_path / "run.txt").write_text("4_2\n")
    np.zeros((2, 4), dtype=">u4").tofile(tmp_path / "run_final.bin")
    with pytest.raises(ValueError, match="not a number"):
        parity.find_labview_images(tmp_path / "run.txt")


def test_manifest_validation(tmp_path):
    (tmp_path / "a").mkdir()
    bad = tmp_path / "bad.csv"
    bad.write_text("order,software,kind,path\n1,labview,dark,a\n2,matlab,dark,a\n")
    with pytest.raises(ValueError, match="software"):
        parity.read_manifest(bad)
    one_sided = tmp_path / "one.csv"
    one_sided.write_text("# comment\norder,software,kind,path\n1,labview,dark,a\n")
    with pytest.raises(ValueError, match="one LabVIEW block and one new"):
        parity.read_manifest(one_sided)
    missing = tmp_path / "missing.csv"
    missing.write_text("order,software,kind,path\n1,labview,dark,nowhere\n2,new,dark,a\n")
    with pytest.raises(FileNotFoundError):
        parity.read_manifest(missing)


def test_new_software_file_from_the_mock_camera_is_read(tmp_path, monkeypatch):
    from hhg_control.camera.drivers.mock_camera import MockPcoCamera
    from hhg_control.camera.sequencer.scan_manager import CameraScanManager

    camera = MockPcoCamera()
    camera.connect()
    camera.set_roi((1200, 1064, 1264, 1096))  # 64 x 32 pixels
    try:
        path, _ = CameraScanManager(camera=camera, storage_dir=tmp_path).acquire_and_save_step(
            experiment_name="parity", step_index=0, param_name="none", param_value=0.0,
            num_frames=5, run_id="parity")
    finally:
        camera.close()
    block = parity.Block(1, parity.NEW, parity.DARK, Path(path), expected_frames=5)
    summary = parity.summarize_block(block, parity.ParityOptions())
    with h5py.File(path, "r") as h5:
        saved = h5["images"][:]
    assert summary.native_frames == 5 and summary.integrity["count_matches_expected"] is True
    np.testing.assert_allclose(summary.mean_image, saved.astype(float).mean(axis=0))
    np.testing.assert_allclose(summary.spectra, saved[:, 1:, :].astype(float).sum(axis=1))
    # The same pixels written in the LabVIEW format give the same summary.
    _write_labview(tmp_path / "lv", saved.astype(np.uint32))
    (tmp_path / "lv" / "scan.txt").write_text("64_32\n")
    lv = parity.summarize_block(parity.Block(2, parity.LABVIEW, parity.DARK, tmp_path / "lv"), parity.ParityOptions())
    np.testing.assert_array_equal(lv.mean_image, summary.mean_image)
    np.testing.assert_array_equal(lv.spectra, summary.spectra)
    # Splitting reads into one-frame pieces (as for full-sensor frames) changes nothing.
    monkeypatch.setattr(parity, "_WORKING_PIXELS", 1)
    pieces = parity.summarize_block(block, parity.ParityOptions())
    np.testing.assert_allclose(pieces.mean_image, summary.mean_image)
    np.testing.assert_allclose(pieces.variance_image, summary.variance_image)
    np.testing.assert_array_equal(pieces.spectra, summary.spectra)


# --- statistics ---------------------------------------------------------------

def test_drift_model_recovers_the_difference_under_a_linear_drift():
    orders = np.arange(1, 9)
    is_new = np.array([0, 1, 1, 0, 0, 1, 1, 0])
    noise = np.array([0.01, -0.02, 0.015, 0.0, -0.01, 0.02, -0.005, 0.01])
    values = 10.0 + 0.5 * orders + 0.3 * is_new + noise
    drift = parity.estimate_difference(orders, is_new, values, drift_model=True)
    plain = parity.estimate_difference(orders, is_new, values, drift_model=False)
    assert drift["model"] == "linear drift" and drift["delta"] == pytest.approx(0.3, abs=0.05)
    assert drift["se"] < plain["se"]


def test_lag1_correlation_sees_mixed_frames():
    clean = np.random.default_rng(3).normal(10.0, 1.0, 20_000)
    assert abs(parity._lag1(clean)) < 0.03
    share = 0.13  # each image holds 13 % of the previous one
    mixed = (1 - share) * clean[1:] + share * clean[:-1]
    assert parity._lag1(mixed) == pytest.approx(share * (1 - share) / (share ** 2 + (1 - share) ** 2), abs=0.03)


def test_judge_difference_verdicts():
    assert parity.judge_difference(0.01, 0.01, 6, 0.1)[0] == parity.PASS
    assert parity.judge_difference(0.5, 0.01, 6, 0.1)[0] == parity.DIFFERENT
    assert parity.judge_difference(0.05, 0.2, 6, 0.1)[0] == parity.INCONCLUSIVE
    assert parity.judge_difference(0.0, float("nan"), 0, 0.1)[0] == parity.INCONCLUSIVE
    assert parity.judge_difference(0.0, 0.0, 3, 0.1)[0] == parity.PASS


def test_align_profiles_finds_flip_and_shift():
    x = np.arange(200, dtype=float)
    reference = np.exp(-((x - 60) / 4) ** 2) + 0.5 * np.exp(-((x - 130) / 6) ** 2)
    shifted = np.roll(reference, -7)
    found = parity.align_profiles(reference, shifted)
    assert (found["flipped"], found["shift"]) == (False, 7)
    found = parity.align_profiles(reference, reference[::-1])
    assert (found["flipped"], found["shift"]) == (True, 0)


def test_detect_harmonic_windows_separates_peaks():
    x = np.arange(WIDTH, dtype=float)
    spectrum = sum(np.exp(-((x - p) ** 2) / (2 * 2.5 ** 2)) for p in PEAKS_X)
    windows = parity.detect_harmonic_windows(100 * spectrum + 3)
    assert [w["peak_x"] for w in windows] == list(PEAKS_X)
    for window, peak in zip(windows, PEAKS_X):
        assert window["x_start"] < peak < window["x_stop"]
    assert all(a["x_stop"] <= b["x_start"] for a, b in zip(windows, windows[1:]))


def test_labview_image_kind_parsing():
    assert parity.LabviewImageKind.parse("single") == parity.LabviewImageKind("single", 1)
    assert parity.LabviewImageKind.parse("Mean:10") == parity.LabviewImageKind("mean", 10)
    with pytest.raises(ValueError):
        parity.LabviewImageKind.parse("sum:1")


def test_labview_sums_read_as_single_frames_give_a_hint(tmp_path):
    results = _run(_session(tmp_path, labview_sum=4), tmp_path)
    hint = next(check for check in results["checks"] if check["check"] == "LabVIEW image kind")
    assert hint["verdict"] == parity.INFO and "sum:4" in hint["detail"]
    assert results["overall"] == parity.DIFFERENT  # the hint explains the failure; it does not hide it


def test_html_report_rendering():
    page = parity.markdown_report_to_html(
        "# Title\n\n| A | B |\n| --- | --- |\n| x<y | **DIFFERENT** |\n\n- item `code`\n\n![fig](figures/a.png)\n")
    assert "x&lt;y" in page and '<td class="fail"><b>DIFFERENT</b></td>' in page
    assert "<li>item <code>code</code></li>" in page and '<img src="figures/a.png"' in page


# --- two-folder mode ----------------------------------------------------------

def _folder_session(root: Path, *, interleaved: bool = True) -> tuple[Path, Path, list[tuple[str, str]]]:
    """The 12 blocks saved as in the lab: LabVIEW/<block>/ and New software/<block>/, five minutes apart."""
    labview, new = root / "LabVIEW", root / "New software"
    plan = [(software, "dark") for software in DARK_ORDER] + [(software, "hhg") for software in HHG_ORDER]
    if not interleaved:  # darks first, then all LabVIEW HHG blocks, then all new-software HHG blocks
        plan = sorted(plan, key=lambda item: (item[1] != "dark", item[0] != "labview"))
    start = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    used: dict[tuple[str, str], int] = {}
    for order, (software, kind) in enumerate(plan, start=1):
        recorded = start + timedelta(minutes=5 * order)
        frames, counters = _frames(order, light=kind == "hhg")
        used[(software, kind)] = count = used.get((software, kind), 0) + 1
        if software == "new":
            base = "dark" if kind == "dark" else "HHG Scan"  # the camera GUI's Header field
            _write_new(new / (base if count == 1 else f"{base}_{count}"), frames, counters, order,
                       started=recorded.isoformat(), num_frames=FRAMES)
        else:
            folder = labview / f"{kind}_{count}"
            _write_labview(folder, frames)
            for path in folder.iterdir():
                os.utime(path, (recorded.timestamp(), recorded.timestamp()))
    return labview, new, plan


def test_two_folder_mode_finds_the_blocks_in_recording_order_and_passes(tmp_path):
    labview, new, plan = _folder_session(tmp_path)
    found = folders.find_blocks(labview, new)
    assert [(block.software, block.kind) for block in found.blocks] == plan
    assert found.notes == []
    assert all(block.expected_frames == FRAMES for block in found.blocks if block.software == "new")
    assert "start time in the .h5 file" in found.blocks[1].notes
    results = folders.run_folder_comparison(labview, new, options=parity.ParityOptions(tolerances=dict(LOOSE)),
                                            log=lambda *_: None)
    assert results["overall"] == parity.PASS, [c for c in results["checks"] if c["verdict"] != parity.PASS]
    output = Path(results["output_dir"])
    assert output.parent == tmp_path and output.name.startswith("parity_report_")
    page = (output / "report.html").read_text(encoding="utf-8")
    assert '<img src="figures/hhg_mean_spectra.png"' in page and '<h2 class="pass">' in page
    again = parity.read_manifest(output / "blocks_used.csv")
    assert [(b.order, b.software, b.kind, b.path, b.expected_frames) for b in again] == \
        [(b.order, b.software, b.kind, b.path, b.expected_frames) for b in found.blocks]


def test_two_folder_mode_warns_when_the_programs_are_not_interleaved(tmp_path):
    labview, new, plan = _folder_session(tmp_path, interleaved=False)
    found = folders.find_blocks(labview, new)
    assert [(block.software, block.kind) for block in found.blocks] == plan
    assert any("not interleaved" in note for note in found.notes)


def test_kind_comes_from_the_folder_name():
    for name in ("dark", "dark_2", "Darks", "HHG_bg", "bg1", "background", "session/dark_1/scan"):
        assert folders.kind_from_name(name) == parity.DARK, name
    for name in ("hhg", "HHG Scan_2", "nobg", "bright", "hhg_05"):
        assert folders.kind_from_name(name) == parity.HHG, name


def test_two_folder_mode_splits_loose_files_and_falls_back_to_file_times(tmp_path):
    labview, new = tmp_path / "LV", tmp_path / "NEW"
    labview.mkdir()
    base = datetime(2027, 1, 5, 12, 0, tzinfo=timezone.utc).timestamp()
    for stem, minute in (("scan", 1), ("scan_2", 3)):  # two scans in one folder, names sharing a start
        (labview / f"{stem}.txt").write_text(f"{WIDTH}_{HEIGHT}\n")
        frames, _ = _frames(minute, light=True, frames=4)
        for index, image in enumerate(frames):
            path = labview / f"{stem}_{index}.bin"
            image.astype(">u4").tofile(path)
            os.utime(path, (base + 60 * minute, base + 60 * minute))
    for name, run, minute in (("a.h5", "r1", 2), ("dark_b.h5", "r2", 4)):  # single-file runs, no start time
        frames, counters = _frames(minute, light=False, frames=4)
        _write_new(new, frames, counters, minute, file_name=name, run_id=run)
        os.utime(new / name, (base + 60 * minute, base + 60 * minute))
    found = folders.find_blocks(labview, new)
    assert [(b.software, b.kind, b.path.name) for b in found.blocks] == [
        ("labview", "hhg", "scan.txt"), ("new", "hhg", "a.h5"), ("labview", "hhg", "scan_2.txt"),
        ("new", "dark", "dark_b.h5")]
    assert "file modification time" in found.blocks[1].notes
    assert len(parity.find_labview_images(labview / "scan.txt")[0]) == 4  # scan_2_*.bin not taken


def test_two_folder_mode_refuses_ambiguous_layouts(tmp_path):
    labview, new = tmp_path / "a", tmp_path / "b"
    (labview / "inner").mkdir(parents=True)
    new.mkdir()
    with pytest.raises(ValueError, match="at least one"):
        folders.find_blocks(None, None)
    with pytest.raises(ValueError, match="separate"):
        folders.find_blocks(labview, labview)
    with pytest.raises(ValueError, match="separate"):
        folders.find_blocks(labview, labview / "inner")
    with pytest.raises(FileNotFoundError, match="No LabVIEW"):
        folders.find_blocks(labview, new)
    frames, counters = _frames(1, light=False, frames=4)
    _write_labview(labview / "hhg_1", frames)
    with pytest.raises(FileNotFoundError, match="new-software"):
        folders.find_blocks(labview, new)
    for name, run in (("x_step_0000.h5", "r1"), ("x_step_0001.h5", "r1"), ("y_step_0000.h5", "r2")):
        _write_new(new, frames, counters, 1, file_name=name, run_id=run)
    with pytest.raises(ValueError, match="run_id"):
        folders.find_blocks(labview, new)


def test_two_folder_mode_notes_interrupted_files_and_keeps_reports_out_of_the_data(tmp_path):
    labview, new, _ = _folder_session(tmp_path)
    (new / "stopped").mkdir()
    (new / "stopped" / "x_step_0000.h5.partial").write_bytes(b"")
    found = folders.find_blocks(labview, new)
    assert len(found.blocks) == 12 and any(".h5.partial" in note for note in found.notes)
    with pytest.raises(ValueError, match="inside the data"):
        folders.run_folder_comparison(labview, new, labview / "report", log=lambda *_: None)
    assert not (labview / "report").exists()


def test_cli_asks_for_the_two_folders_and_opens_the_report(tmp_path, capsys):
    module = _cli()
    labview, new, _ = _folder_session(tmp_path / "session")
    tolerances = tmp_path / "tolerances.json"
    tolerances.write_text(json.dumps({key: list(value) for key, value in LOOSE.items()}), encoding="utf-8")
    answers = iter([labview, new])
    shown: list[Path] = []
    code = module.main(["--no-figures", "--tolerances", str(tolerances)],
                       ask=lambda *_: next(answers), show=shown.append)
    assert code == 0, capsys.readouterr()
    assert len(shown) == 1 and shown[0].name == "report.html" and shown[0].is_file()
    assert module.main([], ask=lambda *_: None, show=shown.append) == 1  # cancelled: nothing done
    assert module.main([str(tmp_path / "m.csv"), "--labview", str(labview)]) == 1
    assert len(shown) == 1


# --- few recordings, one program, raw look ------------------------------------

MINIMUM = [("labview", "dark"), ("labview", "hhg"), ("new", "hhg"), ("new", "dark")]


def _metric_verdicts(results: dict, name: str) -> set[str]:
    return {row["verdict"] for row in results["metrics"] if row["metric"] == name}


def test_one_dark_and_one_hhg_per_program_are_enough_to_compare(tmp_path):
    results = _run(_session(tmp_path, plan=MINIMUM), tmp_path)
    assert results["overall"] == parity.PASS, [c for c in results["checks"] if c["verdict"] != parity.PASS]
    assert _metric_verdicts(results, "dark_mean_adu") == {parity.PASS}
    assert _verdicts(results)["Dark map, pixel by pixel"] == parity.PASS
    assert {row["model"] for row in results["metrics"]} == {"scatter inside each recording"}


def test_a_brightness_difference_needs_a_repeat_before_it_is_blamed_on_the_software(tmp_path):
    once = _run(_session(tmp_path / "once", plan=MINIMUM, new_gain=1.6), tmp_path / "once")
    assert _metric_verdicts(once, "harmonic_yield_adu") == {parity.INCONCLUSIVE}
    detail = next(c["detail"] for c in once["checks"] if c["check"] == "Metric harmonic_yield_adu")
    assert "laser drift" in detail and once["overall"] == parity.INCONCLUSIVE
    repeated = _run(_session(tmp_path / "again", plan=MINIMUM + [("labview", "hhg")], new_gain=1.6),
                    tmp_path / "again")
    assert parity.DIFFERENT in _metric_verdicts(repeated, "harmonic_yield_adu")
    assert repeated["overall"] == parity.DIFFERENT


def test_darks_alone_give_a_verdict_that_says_so(tmp_path):
    results = _run(_session(tmp_path / "same", plan=[("labview", "dark"), ("new", "dark")]), tmp_path / "same")
    assert results["overall"] == parity.PASS and "darks only" in results["scope"]
    assert "**PASS** (darks only" in (tmp_path / "same" / "report" / "report.md").read_text(encoding="utf-8")
    shifted = _run(_session(tmp_path / "offset", plan=[("labview", "dark"), ("new", "dark")], new_offset=3.0),
                   tmp_path / "offset")
    assert _metric_verdicts(shifted, "dark_mean_adu") == {parity.DIFFERENT}  # a dark level does not drift like a laser


def test_one_recording_from_one_program_gives_the_raw_look(tmp_path):
    frames, counters = _frames(1, light=False)
    recording = tmp_path / "data" / "dark"
    _write_new(recording, frames, counters, 1, num_frames=FRAMES)
    results = folders.run_folder_comparison(None, recording, log=lambda *_: None)  # the recording's own folder
    assert results["overall"] == parity.NOT_COMPARED
    assert _verdicts(results)["Frame count and order (New software)"] == parity.PASS
    assert "Frame count and order (LabVIEW)" not in _verdicts(results)
    output = Path(results["output_dir"])
    assert output.parent == tmp_path / "data"
    report = (output / "report.md").read_text(encoding="utf-8")
    assert "raw_images_dark.png" in report and "h5read(" in report


def test_raw_look_shows_the_saved_values(tmp_path):
    from hhg_control.camera.analysis import software_parity_raw as raw

    results = _run(_session(tmp_path, plan=MINIMUM, new_offset=5.0), tmp_path, make_figures=False)
    output = Path(results["output_dir"])
    with h5py.File(tmp_path / "hhg_03_new" / "step_0000.h5", "r") as h5:
        saved = h5["images"][:]
    with h5py.File(output / "raw_look.h5", "r") as h5:
        block = h5["block_03_new_hhg"]
        np.testing.assert_array_equal(block["first_image"][:], saved[0])
        assert block["first_image"].dtype == np.uint16
        np.testing.assert_allclose(block["average_image"][:], saved.mean(axis=0))
        np.testing.assert_allclose(block["counts_per_image"][:], saved[:, 1:].sum(axis=(1, 2)), rtol=1e-6)
        assert "block_01_labview_dark" in h5
    report = (output / "report.md").read_text(encoding="utf-8")
    y, x = HEIGHT // 2, WIDTH // 2
    assert f"| New software hhg_03_new | {saved[0, y, x]} at ({x + 1}, {y + 1}) |" in report  # MATLAB counts from 1
    assert report.index("## Raw look") < report.index("## Checks")
    summaries = [parity.summarize_block(block, parity.ParityOptions())
                 for block in parity.read_manifest(tmp_path / "manifest.csv")]
    rows = {row["quantity"]: row for row in raw.glance_rows(summaries, parity.HHG)}
    assert rows["Brightest pixel (ADU)"]["new"] == saved[:, 1:].max()
    assert rows["Darkest pixel (ADU)"]["new"] == saved[:, 1:].min()
    assert rows["Average pixel (ADU)"]["new"] == pytest.approx(saved[:, 1:].mean())
    new_hhg = next(s for s in summaries if (s.block.software, s.block.kind) == ("new", "hhg"))
    np.testing.assert_array_equal(new_hhg.histogram, np.bincount(saved[:, 1:].ravel()))  # no timestamp pixels
    column = int(saved[:, 1:].sum(axis=(0, 1)).argmax()) + 1
    assert rows["Brightest column x (px)"]["new"] == column


def test_cli_runs_with_one_folder_when_the_other_question_is_cancelled(tmp_path):
    frames, counters = _frames(1, light=False)
    _write_new(tmp_path / "New" / "dark", frames, counters, 1)
    answers = iter([None, tmp_path / "New"])
    shown: list[Path] = []
    assert _cli().main(["--no-figures"], ask=lambda *_: next(answers), show=shown.append) == 3
    assert len(shown) == 1 and shown[0].is_file()
