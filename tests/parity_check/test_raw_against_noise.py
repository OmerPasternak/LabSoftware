"""Raw difference against noise, LabVIEW's time text and the camera settings reader (synthetic data only)."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import numpy as np
import pytest

from parity_check import read_camera_settings as reader
from parity_check import software_parity as parity
from parity_check import software_parity_area as area
from parity_check import software_parity_noise as noise
from tests.parity_check.test_area_header_trigger import WIDE, _check, _compare, _failing, _frames, _labview, _new

HEIGHT, WIDTH, IMAGES = 120, 900, 1000
READ_NOISE, GAIN = 18.0, 2.2  # ADU², ADU² per ADU
PEAKS = {200: 8.0, 450: 5.0, 700: 10.0}  # column (from 0): ADU
CORNER = (1024, 0)  # sensor position of the first compared pixel (y, x), from 0


def _light(scale: float = 1.0, shift: float = 0.0, tilt: float = 0.0) -> np.ndarray:
    """Three harmonics; ``shift`` in px, ``tilt`` in px from the top to the bottom row."""
    x, y = np.arange(WIDTH)[None, :], np.arange(HEIGHT)[:, None]
    place = shift + tilt * (y / (HEIGHT - 1) - 0.5)
    return scale * sum(height * np.exp(-((x - peak - place) ** 2) / (2 * 14.0 ** 2) - ((y - 60) ** 2) / (2 * 35.0 ** 2))
                       for peak, height in PEAKS.items())


def _recording(software: str, order: int, light: np.ndarray | float = 0.0, extra: np.ndarray | float = 0.0,
               gain: float = GAIN, kind: str = parity.HHG) -> parity.BlockSummary:
    """The summary of 1000 images of the same sensor, without making the images."""
    rng = np.random.default_rng(order)
    sensor = 295 + np.random.default_rng(7).normal(0, 1.5, (HEIGHT, WIDTH)) + np.linspace(3, -3, WIDTH)
    light = np.broadcast_to(np.asarray(light, dtype=float), (HEIGHT, WIDTH))
    variance = READ_NOISE + gain * light
    parts = [sensor + extra + rng.normal(1, 0.005) * light
             + rng.normal(0, np.sqrt(variance / (IMAGES / 4))) for _ in range(4)]
    spectra = parts[0].sum(axis=0) + rng.normal(0, np.sqrt(variance.sum(axis=0)), (IMAGES, WIDTH))
    first = sensor + extra + light + rng.normal(0, np.sqrt(variance))
    return parity.BlockSummary(
        block=parity.Block(order, software, kind, Path(f"{software}_{order}")), native_frames=IMAGES, images=IMAGES,
        image_shape=(HEIGHT, WIDTH), rows=(1, HEIGHT), mean_image=np.mean(parts, axis=0),
        variance_image=variance * rng.chisquare(IMAGES - 1, variance.shape) / (IMAGES - 1), spectra=spectra,
        max_value=400.0, values_above_uint16=0, saturated_fraction=0.0, histogram=None, integrity={},
        settings={"header_file": "scan.txt", "image_width_px": WIDTH, "image_height_px": HEIGHT, "image_files": IMAGES,
                  "images": IMAGES},
        header_text="", files=[], problems=[], warnings=[], first_frame=first, first_image=first, min_value=200.0,
        part_images=parts, saved_shape=(HEIGHT, WIDTH))


def _noise(new: dict, labview: dict | None = None, kind: str = parity.HHG, **repeat) -> dict:
    recordings = [_recording(parity.LABVIEW, 1, kind=kind, **(labview or {})), _recording(parity.NEW, 2, kind=kind, **new)]
    return noise.compare_noise(recordings, kind, CORNER)


def _verdict(result: dict, name: str) -> dict:
    return next(check for check in noise.noise_checks(result, parity.ParityOptions()) if check["check"] == name)


# --- the statistics --------------------------------------------------------------

def test_equal_programs_differ_only_by_noise():
    result = _noise({"light": _light()}, {"light": _light()})
    assert [peak for _, _, peak in result["windows"]] == pytest.approx(list(PEAKS), abs=3)
    for row in result["pixels"].values():  # new - LabVIEW and the two halves of each recording
        assert [row["within_1"], row["within_2"], row["within_3"]] == pytest.approx(noise.PURE_NOISE, abs=0.8)
        assert row["excess_adu"] < 0.05
    assert result["regions"]["blocks_beyond_noise"] <= 1 and result["causes"] is None
    assert result["single_image"]["measured_adu"] == pytest.approx(result["single_image"]["expected_adu"], rel=0.03)
    assert _verdict(result, "Raw pixels within noise")["verdict"] == parity.PASS
    assert _verdict(result, "Camera gain (noise against light)")["verdict"] == parity.PASS
    assert result["gain"][parity.NEW]["slope"] == pytest.approx(GAIN, rel=0.1)


def test_a_dark_has_no_harmonics_and_an_offset_is_not_noise():
    result = _noise({"extra": 0.8}, kind=parity.DARK)
    assert result["windows"] == [] and "light" not in result
    assert result["pixels"]["New - LabVIEW"]["excess_adu"] == pytest.approx(0.8, abs=0.05)
    assert _verdict(result, "Raw pixels within noise")["verdict"] == parity.DIFFERENT
    assert "contain light" not in "\n".join(noise.noise_lines(result, parity.DARK, []))


def test_light_in_a_recording_called_dark_is_said_openly():
    result = _noise({"light": _light()}, {"light": _light()}, kind=parity.DARK)
    assert "**These recordings seem to contain light** (at X " in "\n".join(noise.noise_lines(result, parity.DARK, []))


def test_bright_columns_of_the_camera_are_not_taken_for_light_in_a_dark():
    glow = _light(0.5)  # a fixed pattern of the sensor: as bright as faint harmonics, but without their noise
    result = _noise({"extra": glow}, {"extra": glow}, kind=parity.DARK)
    assert noise.find_light(_recording(parity.LABVIEW, 1, extra=glow).mean_image) and result["windows"] == []


def test_a_change_of_light_in_recordings_called_dark_does_not_pass():
    recordings = [_recording(parity.LABVIEW, 1, _light(), kind=parity.DARK),
                  _recording(parity.NEW, 2, _light(0.8), kind=parity.DARK)]
    found = {parity.DARK: noise.compare_noise(recordings, parity.DARK, CORNER)}
    results = parity.compare_blocks(recordings, parity.ParityOptions(focus=parity.DARK), None, found)
    light = _check(results, "Metric harmonic_light_adu")
    assert light["verdict"] == parity.INCONCLUSIVE and "laser drift" in light["detail"]
    assert results["overall"] == parity.INCONCLUSIVE


def test_a_small_region_is_found_at_its_camera_position():
    patch = np.zeros((HEIGHT, WIDTH))
    patch[36:60, 300:340] = 0.6  # far below the noise of one image (4.2 ADU)
    result = _noise({"light": _light(), "extra": patch}, {"light": _light()})
    found = [region for region in result["regions"]["list"] if region["harmonic"] is None]
    assert len(found) == 1 and found[0]["blocks"] == 4 * 4
    assert found[0]["average_adu"] == pytest.approx(0.6, abs=0.1)
    assert "| X 301 to 340, Y 1061 to 1084 | 16 | +0." in "\n".join(noise.noise_lines(result, parity.HHG, []))


def test_row_offsets_mirrored_about_the_sensor_middle_are_put_down_to_the_readout():
    rows = np.arange(HEIGHT) + CORNER[0]
    offsets = 0.3 * np.random.default_rng(3).normal(size=noise.SENSOR_ROWS)[np.minimum(rows, noise.SENSOR_ROWS - 1 - rows)]
    result = _noise({"extra": offsets[:, None]}, kind=parity.DARK)
    assert result["rows"]["mirror_r"] > 0.95
    assert result["rows"]["rms_adu"] == pytest.approx(np.std(offsets), rel=0.1)
    assert result["regions"]["blocks_beyond_noise"] <= 1  # they are taken off before the search for regions
    assert "mirrored about the middle of the sensor" in "\n".join(noise.noise_lines(result, parity.DARK, []))
    one_sided = _noise({"extra": np.where(rows < 1080, offsets, 0)[:, None]}, kind=parity.DARK)
    assert abs(one_sided["rows"]["mirror_r"]) < 0.5


@pytest.mark.parametrize("change, largest", [({"scale": 0.85}, 0), ({"shift": 1.5}, 2), ({"tilt": 6.0}, 3)])
def test_each_change_of_the_light_is_put_down_to_its_cause(change, largest):
    result = _noise({"light": _light(**change)}, {"light": _light()})
    causes = result["causes"]
    assert int(np.argmax(causes["shares"])) == largest and causes["shares"][largest] > 80
    for shape in causes["shapes"]:
        assert shape["shift_px"] == pytest.approx(change.get("shift", 0.0), abs=0.5)
        # The harmonics fill less than the full height, so the tilt is found a little low.
        assert shape["tilt_px"] == pytest.approx(change.get("tilt", 0.0), abs=1.5)
    for (value, _, _), (base, _, _) in zip(result["light"][1][2], result["light"][0][2]):
        assert value / base == pytest.approx(change.get("scale", 1.0), abs=0.03)
    (_, old), (_, new) = result["along"][1], result["along"][2]
    assert np.mean(old["position"]) == pytest.approx(0, abs=1e-9)
    assert np.mean(new["position"]) == pytest.approx(change.get("shift", 0.0), abs=0.3)
    assert np.mean(new["light"]) / np.mean(old["light"]) == pytest.approx(change.get("scale", 1.0), abs=0.03)
    assert all(region["harmonic"] is not None for region in result["regions"]["list"])


def test_another_camera_gain_is_different():
    result = _noise({"light": _light(), "gain": 1.4 * GAIN}, {"light": _light()})
    assert _verdict(result, "Camera gain (noise against light)")["verdict"] == parity.DIFFERENT


def test_a_repeated_labview_recording_is_listed_next_to_the_new_one(tmp_path):
    recordings = [_recording(parity.LABVIEW, 1, _light()), _recording(parity.NEW, 2, _light(0.8)),
                  _recording(parity.LABVIEW, 3, _light(0.8))]
    result = noise.compare_noise(recordings, parity.HHG, CORNER)
    text = "\n".join(noise.noise_lines(result, parity.HHG, []))
    assert "| Harmonic at X | New software #2 (%) | LabVIEW #3 (%) |" in text
    first = next(line for line in text.splitlines() if line.startswith("| 201 |") or line.startswith("| 200 |"))
    assert first.count("-20.") + first.count("-19.") == 2
    names = noise.write_noise_figures(result, parity.HHG, tmp_path)
    assert names == ["noise_pixels_hhg.png", "noise_map_hhg.png", "harmonic_light_hhg.png", "harmonic_graphs_hhg.png"]
    assert all((tmp_path / name).stat().st_size > 10_000 for name in names)
    json.dumps(parity._json_ready(noise.stored_noise(result)))


def test_one_program_alone_is_not_compared():
    assert noise.compare_noise([_recording(parity.NEW, 1)], parity.HHG, CORNER) is None
    assert noise.noise_checks(None, parity.ParityOptions()) == [] and noise.noise_lines(None, parity.HHG, []) == []


# --- LabVIEW's time text ------------------------------------------------------------

def _with_text(frames: np.ndarray, columns: int = 100) -> np.ndarray:
    """LabVIEW's pictures as saved with the camera's "binary & ascii" timestamp."""
    frames = frames.copy()
    letters = np.random.default_rng(1).random((len(frames), 8, columns - 16)) < 0.3
    frames[:, :8, 16:columns] = np.where(letters, 65535, 0)
    return frames


def test_the_time_text_is_left_out_for_both_programs(tmp_path):
    results = _compare("dark", _labview(tmp_path / "l", _with_text(_frames(1, WIDE))),
                       _new(tmp_path / "n", _frames(2, WIDE), WIDE), make_figures=True)
    assert results["overall"] == parity.PASS, _failing(results)
    assert _check(results, "Hot pixels at the same places")["verdict"] == parity.PASS
    report = (Path(results["output_dir"]) / "report.md").read_text(encoding="utf-8")
    assert "left out for both programs: Y 11 to 18." in report and "X 1 to 200, Y 19 to 50" in report
    assert "## Raw difference against noise (dark)" in report and "noise_map_dark.png" in report
    stored = json.loads((Path(results["output_dir"]) / "results.json").read_text(encoding="utf-8"))
    assert stored["noise"]["dark"]["pixels"]["New - LabVIEW"]["excess_adu"] < 0.2


def test_pictures_without_text_stay_whole_and_text_alone_is_only_mentioned(tmp_path):
    plain = _compare("dark", _labview(tmp_path / "l", _frames(1, WIDE)), _new(tmp_path / "n", _frames(2, WIDE), WIDE))
    assert "time as text" not in (Path(plain["output_dir"]) / "report.md").read_text(encoding="utf-8")
    block = parity.Block(1, parity.LABVIEW, parity.DARK, _labview(tmp_path / "t", _with_text(_frames(1, WIDE))))
    alone = area.match_areas([block], parity.ParityOptions(), [block])
    assert alone.blocks[0].crop is None and "hold the time as text" in alone.note


def test_time_text_rows():
    picture = _frames(1, WIDE)[0].astype(np.uint32)
    text = _with_text(picture[None])[0]
    assert area.time_text_rows(picture) == 0 and area.time_text_rows(text) == 8
    assert area.time_text_rows(_with_text(np.stack([picture] * 4)).sum(axis=0)) == 8  # LabVIEW images that are sums
    assert area.time_text_rows(np.zeros((40, 200), np.uint32)) == 0  # an empty picture is not text
    assert area.time_text_rows(np.full((40, 200), 65535, np.uint32)) == 0  # nor a saturated one
    assert area.time_text_rows(text[:, :60]) == 0  # too narrow for the text


# --- reading the camera settings ------------------------------------------------------

class _AskOnly:
    """A camera SDK that answers questions and refuses everything else."""

    answers = {
        "get_camera_name": {"camera name": "pco.edge 5.5"},
        "get_delay_exposure_time": {"delay": 250, "delay timebase": "us", "exposure": 1000400, "exposure timebase": "ns"},
        "get_image_timing": {"trigger delay s": 0, "trigger delay ns": 250000, "trigger system delay ns": 300,
                             "trigger system jitter ns": 100},
        "get_trigger_mode": {"trigger mode": "external exposure start & software trigger"},
        "get_roi": {"x0": 1, "y0": 1017, "x1": 2500, "y1": 1144}, "get_camera_setup": {"setup": (2, 0, 0, 0)},
        "get_pixel_rate": {"pixel rate": 286000000}, "get_timestamp_mode": {"timestamp mode": "binary & ascii"},
        "get_hwio_signal_count": {"hwio signal count": 1},
        "get_hwio_signal_descriptor": {"signal name": ["exposure trigger", "", "", ""]},
        "get_hwio_signal": {"enabled": "on", "polarity": "rising edge", "filter": "off"},
    }

    def __init__(self, error: int = 0) -> None:
        self.error, self.log, self.refused = error, [], []

    def open_camera_sn(self, interface, serialnumber):
        self.log.append("open")
        return {"error": self.error}

    def close_camera(self):
        self.log.append("close")

    def __getattr__(self, name):
        if not name.startswith("get_"):
            self.refused.append(name)  # checked at the end: the reader itself swallows errors
        if name not in self.answers:
            raise ValueError("not supported by this camera")
        return lambda *_: self.answers[name]


def _install(monkeypatch, sdk) -> list:
    """A stand-in for the vendor SDK modules; returns the calls of its library loader."""
    calls: list = []
    loader = types.SimpleNamespace(increment=lambda: calls.append("load"), decrement=lambda: calls.append("free"))
    monkeypatch.setitem(sys.modules, "pco", types.ModuleType("pco"))  # has no Camera: using it would fail
    monkeypatch.setitem(sys.modules, "pco.loader", types.SimpleNamespace(shared_library_loader=loader))
    monkeypatch.setitem(sys.modules, "pco.sdk", types.SimpleNamespace(Sdk=lambda: sdk))
    return calls


def test_settings_are_only_asked_for_and_the_camera_is_released(monkeypatch):
    sdk = _AskOnly()
    calls = _install(monkeypatch, sdk)
    settings = reader.read_camera()
    assert settings["Delay after the trigger"] == "0.25 ms" and settings["Exposure"] == "1.0004 ms"
    assert settings["ROI Y (counted from 1)"] == "Y 1017 to 1144" and settings["Shutter"] == "global"
    assert settings["Connector: exposure trigger"] == "on, rising edge, filter off"
    assert settings["Trigger mode"] == "external exposure start & software trigger"
    assert settings["Noise filter"] == reader.NOT_AVAILABLE
    assert sdk.refused == []  # nothing but questions
    assert sdk.log == ["open", "close"] and calls == ["load", "free"]


def test_the_camera_is_released_after_an_error(monkeypatch):
    sdk = _AskOnly()
    calls = _install(monkeypatch, sdk)

    def broken(_):
        raise RuntimeError("cable pulled")

    monkeypatch.setattr(reader, "read_settings", broken)
    with pytest.raises(RuntimeError, match="cable pulled"):
        reader.read_camera()
    assert sdk.log == ["open", "close"] and calls == ["load", "free"]


def test_a_camera_in_use_is_reported(monkeypatch, tmp_path, capsys):
    calls = _install(monkeypatch, _AskOnly(error=0x80002001))
    assert reader.main(ask=lambda _: "1", folder=tmp_path) == 1
    assert "Close LabVIEW and the new software" in capsys.readouterr().err
    assert calls == ["load", "free"] and not list(tmp_path.iterdir())


def test_both_programs_are_shown_next_to_each_other(tmp_path, capsys):
    old = {"Delay after the trigger": "0.25 ms", "Exposure": "1 ms"}
    assert reader.main(ask=lambda _: "1", read=lambda: old, folder=tmp_path) == 0
    assert "differs" not in capsys.readouterr().out
    assert reader.main(ask=lambda _: "2", read=lambda: {**old, "Delay after the trigger": "0 ms"}, folder=tmp_path) == 0
    shown = (tmp_path / "camera_settings.txt").read_text(encoding="utf-8").splitlines()
    assert "LabVIEW" in shown[0] and "New software" in shown[0]
    assert [line for line in shown if line.endswith("<-- differs")] == [line for line in shown if line.startswith("Delay")]
    assert reader.main(ask=lambda _: "LabVIEW", read=lambda: old, folder=tmp_path) == 1
