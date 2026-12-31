"""The timing and subtraction check: do matching darks remove the camera's row steps? Simulated camera only."""

import re

import h5py
import numpy as np
import pytest

from hhg_control.camera.drivers.base_camera import ReadoutMode, TriggerMode
from parity_check import image_timing as timing
from tests.fakes.camera import MockPcoCamera
from tests.fakes.triggered_camera import encode_bcd_timestamp

ROW_MS = 0.0164


class SteppyCamera(MockPcoCamera):
    """Reads a reference and then the picture, both from the outer rows to the middle, like the pco.edge.

    An event after the previous image's readout lowers the rows read before it by
    1 ADU, in whichever readout it falls: the larger step. The start of the
    exposure does the same with 0.5 ADU: the smaller step. ``lights`` switches the
    uneven room light; ``grows`` makes the steps larger while the light is on.
    40 of its images are as precise as 200 of the real camera, whose rows scatter by 1.4 ADU.
    """

    WIDTH, HEIGHT = 120, 2160

    def __init__(self, *, pulses=True, grows=0.0, step=1.0, light=400.0, steps_until=999, bend_grows=0.0,
                 lights_until=999):
        super().__init__()
        self.pulses, self.grows, self.step, self.light, self.steps_until = pulses, grows, step, light, steps_until
        self.bend_grows, self.lights_until = bend_grows, lights_until  # the lights go off by themselves
        self.lights = True
        self.recordings, self.pictures, self.delays = 0, [], []
        self.noise = np.random.default_rng(3)
        rows = np.arange(self.HEIGHT)
        self.sensor_rows = self.noise.normal(300, 0.3, self.HEIGHT)
        self.lamp = 1 + 0.2 * np.cos(rows / 900) + 0.01 * np.sin(rows / 11) + self.noise.normal(0, 0.003, self.HEIGHT)

    def set_delay_time(self, delay_s):
        super().set_delay_time(delay_s)
        self.delays.append(delay_s)

    def interval_ms(self, half):
        cycle = 2 * (half + 3) * ROW_MS + self.get_delay_time() * 1e3
        return float(np.ceil(cycle)) if self.get_trigger_mode() == TriggerMode.EXTERNAL_EXPOSURE_START else cycle

    def steps(self, half, interval):
        """Level of the rows by their distance from the middle (0 = next to it), in ADU."""
        exposure = self.get_exposure_time() * 1e3
        order = half - 1 - np.arange(half)  # the outermost row is read first
        start = interval - (2 * half + 3) * ROW_MS
        event = 0.09 + 0.01345 * 2 * half
        read_reference = start + order * ROW_MS
        read_picture = read_reference + (half + 3) * ROW_MS
        level = np.where(read_picture >= event, 0.0, -1.0) - np.where(read_reference >= event, 0.0, -1.0)
        level = self.step * (level + 0.5 * (np.arange(half) < exposure / ROW_MS))
        bend = (interval - 36.4) * np.exp(-order / 100.0) if half > 200 else 0.0
        return level * (1 + self.grows * self.lights) + bend * (1 + self.bend_grows * self.lights)

    def iter_frames(self, num_frames, batch_size=4, stop_check=None):
        self.recordings += 1
        if self.recordings > self.lights_until:
            self.lights = False
        if self.get_trigger_mode() == TriggerMode.EXTERNAL_EXPOSURE_START and not self.pulses:
            raise RuntimeError("no trigger")
        _x0, top, _x1, bottom = self.get_roi()
        interval, half = self.interval_ms((bottom - top) // 2), (bottom - top) // 2
        rows = self.sensor_rows[top:bottom].copy()
        if self.lights:
            rows += self.light * self.get_exposure_time() / 0.01 * self.lamp[top:bottom]
        if self.recordings <= self.steps_until:
            steps = self.steps(half, interval)
            rows += np.concatenate([steps[::-1], steps])
        for first in range(0, num_frames, batch_size):
            count = min(batch_size, num_frames - first)
            level = rows + self.noise.normal(0, 0.6, (count, 2 * half))
            images = np.rint(level[:, :, None] + self.noise.normal(0, 2, (count, 2 * half, self.WIDTH)))
            images = np.clip(images, 0, 65535).astype(np.uint16)
            images[:, 5::97, 24] = 900  # hot pixels
            for index in range(count):
                images[index, 0, :14] = encode_bcd_timestamp(first + index + 1, round((first + index) * interval * 1000))
            self.pictures.append((images, images.copy()))
            yield images, [{"frame_id": first + index + 1} for index in range(count)]


@pytest.fixture
def connected():
    cameras = []

    def make(**kwargs):
        camera = SteppyCamera(**kwargs)
        camera.connect()
        cameras.append(camera)
        return camera

    yield make
    for camera in cameras:
        camera.close()


def _silent(_text):
    return None


def _both(camera, images=40):
    """Both steps of the check, without the questions."""
    timing.prepare(camera, images)
    with timing.restored(camera):
        lit = timing.measure(camera, images=images, lit=True, say=_silent)
        camera.lights = False
        dark = timing.measure(camera, images=images, say=_silent)
    table = timing.subtract(lit, dark)
    return lit, dark, {row["setting"].name: row for row in table}, "\n".join(timing.report_lines(lit, dark, table))


@pytest.fixture(scope="module")
def fixed_steps():
    """Both steps with a camera whose steps do not depend on the light."""
    camera = SteppyCamera()
    camera.connect()
    yield _both(camera)
    camera.close()


def test_a_matching_dark_removes_fixed_steps(fixed_steps):
    _lit, dark, rows, text = fixed_steps
    assert rows["delay 2 ms"]["place"] == pytest.approx(511, abs=timing.SAME_PLACE_ROWS)
    assert rows["delay 2 ms"]["on"] == pytest.approx(-1, abs=0.3) == rows["delay 2 ms"]["off"]
    assert rows["delay 12 ms"]["place"] == pytest.approx(38, abs=timing.SAME_PLACE_ROWS) and rows["delay 12 ms"]["off"] > 0.7
    assert rows["exposure 5 ms"]["place"] == 305 and rows["exposure 15 ms"]["place"] == 915
    assert rows["exposure 5 ms"]["on"] == pytest.approx(-0.5, abs=0.25)
    assert rows["1 ms, 128 rows, trigger"]["place"] == pytest.approx(5, abs=1)
    assert all(abs(row["left"]) < 4 * row["left_error"] for row in rows.values())
    assert "SUBTRACTION WORKS: a dark with the same settings removes the steps" in text
    assert text.count(": REMOVED,") == 3 and "TIMING: AS EXPECTED. In all 7 full-sensor darks" in text
    assert re.search(r"128 rows: REMOVED, .* \(tested with 4\d ADU of light\)", text)
    assert re.search(r"Light: (39|4\d)\d ADU per pixel at 10 ms", text) and "Note:" not in text
    assert timing.analyse(dark)[0]["interval_ms"] == pytest.approx(35.522, abs=0.002)


def test_the_outer_rows_are_compared_as_well(fixed_steps):
    row = fixed_steps[2]["delay 12 ms"]
    assert row["outer_on"] > 6 and row["outer_off"] > 6 and abs(row["outer_left"]) < 0.5


def test_steps_that_grow_with_the_light_are_not_called_removed(connected):
    _lit, _dark, rows, text = _both(connected(grows=1.0))
    assert rows["delay 2 ms"]["left"] == pytest.approx(-1, abs=0.35)
    assert "SUBTRACTION DOES NOT REMOVE EVERYTHING" in text and "SUBTRACTION WORKS" not in text
    assert "larger step: NOT REMOVED" in text


def _row(name, off, left, error=0.05, problem=""):
    setting = next(setting for setting in timing.SETTINGS if setting.name == name)
    return {"setting": setting, "kind": setting.kind, "problem": problem, "off": off, "off_error": error,
            "left": left, "left_error": error, "light": 400.0, "outer_left": 0.0}


@pytest.mark.parametrize("rows, verdict", [
    ([("delay 2 ms", -1.0, 0.02), ("delay 12 ms", 1.0, 0.03)], "REMOVED"),
    ([("delay 2 ms", -1.0, -0.4), ("delay 12 ms", 1.0, -0.4)], "NOT REMOVED"),  # opposite: the average hides it
    ([("delay 2 ms", -1.0, -0.2), ("delay 12 ms", 1.0, 0.2)], "NOT REMOVED"),
    # Only one of the two readouts changes with the light: the clean one must not hide it.
    ([("delay 2 ms", -1.0, -0.24, 0.06), ("delay 12 ms", 1.0, 0.0, 0.06),
      ("external trigger", -1.0, -0.1, 0.06)], "NOT CLEAR"),
    ([("delay 2 ms", -1.0, 0.1, 0.2)], "NOT CLEAR"),
    ([("delay 2 ms", -0.1, 0.0)], "NOT CLEAR"),
    ([("delay 2 ms", 0.0, 0.0, 0.05, "the time between images was not the same in both steps")], "NOT CLEAR"),
])
def test_verdict_for_one_kind_of_step(rows, verdict):
    assert timing._left([_row(*row) for row in rows])[0] == verdict


def test_both_readouts_are_needed_for_the_larger_step():
    clean = _row("delay 2 ms", -1.0, 0.0, 0.03)
    verdict, text = timing._left([clean, _row("delay 12 ms", 1.0, 0.0, problem="stopped")])
    assert verdict == "NOT CLEAR" and "only one of the camera's two readouts" in text
    assert timing._left([_row("exposure 5 ms", -0.5, 0.0, 0.02)])[0] == "REMOVED"  # is in one readout only


def test_the_readout_that_is_not_clean_is_named():
    text = timing._left([_row("delay 2 ms", -1.0, 0.0, 0.03), _row("delay 12 ms", 1.0, 0.24, 0.07)])[1]
    assert "(delay 12 ms: +24 +- 7 %)" in text


def test_the_worst_setting_is_named():
    text = timing._left([_row("delay 2 ms", -1.0, -0.3), _row("delay 12 ms", 1.0, 0.9)])[1]
    assert "(most: delay 12 ms)" in text


def test_leftover_in_the_outer_rows_is_said(connected):
    text = _both(connected(bend_grows=0.5))[3]
    assert re.search(r"The outer rows still differ by \+[345]\.\d ADU", text)


def test_lights_that_go_off_during_step_1_are_noticed(connected):
    rows = _both(connected(lights_until=6), images=12)[2]
    assert "light was not on" in rows["external trigger"]["problem"] and not rows["delay 2 ms"]["problem"]
    assert "light was not on" in rows["1 ms, 128 rows, trigger"]["problem"]


def test_missed_pulses_in_one_step_are_not_compared(fixed_steps):
    lit, dark, _rows, _text = fixed_steps
    dark = [dict(result) for result in dark]
    times = dark[7]["times_us"].copy()
    times[10:] += 1000.0  # one missed pulse in 40 images: the usual interval stays the same
    dark[7]["times_us"] = times
    lit = [dict(result) for result in lit]
    table = {row["setting"].name: row for row in timing.subtract(lit, dark)}
    assert not table["external trigger"]["problem"]  # 0.026 ms on average: less than two rows
    times[20:] += 1000.0
    assert "not the same" in {row["setting"].name: row for row in timing.subtract(lit, dark)}["external trigger"]["problem"]


def test_one_unclear_kind_is_not_passed_over():
    rows = [_row("delay 2 ms", -1.0, 0.0, 0.03), _row("delay 12 ms", 1.0, 0.0, 0.03), _row("exposure 5 ms", -0.1, 0.0)]
    text = "\n".join(timing.subtraction_conclusions(rows))
    assert "WORKS for the larger step; not everything could be judged" in text and "smaller step: NOT CLEAR" in text


def test_camera_without_steps_gives_no_verdict(connected):
    text = _both(connected(step=0.0), images=12)[3]
    assert "SUBTRACTION: NOT CLEAR" in text and "TIMING: NO CONCLUSION" in text and "WORKS" not in text


def test_a_step_that_fades_by_itself_gives_no_timing_conclusion(connected):
    text = _both(connected(steps_until=10), images=20)[3]
    assert "TIMING: NO CONCLUSION, today's settings gave different steps" in text and "WORKS" not in text


def test_step_at_an_unexpected_row_is_said():
    table = [{"setting": setting, "interval_ms": 35.522 + setting.delay_ms, "jump": (389, -1.0)}
             for setting in timing.SETTINGS if not setting.external]
    (line,) = timing.timing_conclusions(table)
    assert "NOT AS EXPECTED" in line and "delay 2 ms: 389 rows from the middle, expected 511" in line


@pytest.mark.parametrize("rows, interval, expected", [
    # Measured with the real camera on 24., 27. and 29.12.26
    (2160, 35.522, (389, -1)), (2160, 36.523, (451, -1)), (2160, 37.523, (511, -1)), (2160, 40.524, (694, -1)),
    (2160, 44.526, (938, -1)), (2160, 47.527, (37, 1)), (2160, 54.530, (465, 1)), (2160, 35.998, (417, -1)),
    (128, 3.001, (5, 1)),
])
def test_rule_for_the_larger_step_fits_the_real_camera(rows, interval, expected):
    place, sign = timing.expected_step(rows, interval)
    assert sign == expected[1] and place == pytest.approx(expected[0], abs=2)


def test_no_step_is_expected_after_a_long_pause():
    assert timing.expected_step(128, 11.152) is None and timing.expected_step(2160, 70.0) is None


def test_different_timing_in_the_two_steps_is_not_compared(fixed_steps):
    lit, dark, _rows, _text = fixed_steps
    lit = [dict(result) for result in lit]
    lit[3]["times_us"] = lit[3]["times_us"] * 1.01
    table = {row["setting"].name: row for row in timing.subtract(lit, dark)}
    assert "not the same in both steps" in table["delay 2 ms"]["problem"] and not table["delay 12 ms"]["problem"]


def test_pictures_are_only_read_and_the_settings_are_restored(connected):
    camera = connected()
    camera.set_delay_time(0.003)
    trigger = camera.get_trigger_mode()
    timing.prepare(camera, 4)
    with timing.restored(camera):
        timing.light_level(camera)
        timing.measure(camera, images=4, say=_silent)
    assert camera.get_trigger_mode() == trigger != TriggerMode.EXTERNAL_EXPOSURE_START  # which was the last setting
    assert camera.pictures and all(np.array_equal(seen, copy) for seen, copy in camera.pictures)
    assert camera.get_delay_time() == 0.003
    assert camera.get_roi() == (0, 0, 120, 2160) and camera.get_readout_mode() == ReadoutMode.GLOBAL_SHUTTER


def test_average_leaves_out_the_first_image_and_nothing_else(connected):
    camera = connected()
    result = timing.record(camera, timing.Setting("as now"), 7)
    images = np.concatenate([batch for batch, _copy in camera.pictures]).astype(float)
    np.testing.assert_allclose(result["average"], images[1:].mean(axis=0), rtol=1e-6)
    assert len(images) == 7 == len(result["levels"])


def test_delay_is_restored_after_an_error(connected, monkeypatch):
    camera = connected()
    monkeypatch.setattr(camera, "iter_frames", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("cable")))
    with pytest.raises(RuntimeError, match="cable"), timing.restored(camera):
        timing.measure(camera, images=4, settings=(timing.Setting("x", delay_ms=5),), say=_silent)
    assert camera.delays[-1] == 0.0


# --------------------------------------------------------------------------
# The double-click run
# --------------------------------------------------------------------------

def _answers(camera, *answers):
    """Answers in order, then Enter. The lights go off at "off"."""
    left = list(answers)
    asked = []

    def ask(text):
        asked.append(text)
        answer = left.pop(0) if left else ""
        if answer == "off":
            camera.lights = False
            return ""
        return answer

    return ask, asked


def _main(camera, folder, *answers, images=12):
    ask, asked = _answers(camera, *answers)

    def connect():
        if not camera.is_connected:
            camera.connect()
        return camera

    return timing.main(ask=ask, connect=connect, folder=folder, images=images), asked


def test_double_click_run_asks_for_the_lights_and_writes_the_report(tmp_path, capsys):
    camera = SteppyCamera()
    code, asked = _main(camera, tmp_path, "", "off")
    assert code == 0 and "lights ON" in asked[0] and "lights OFF" in asked[1] and len(asked) == 2
    (folder,) = tmp_path.iterdir()
    assert {path.name for path in folder.iterdir()} == {"report.txt", "row_levels.png", "row_levels.h5", "subtraction.png",
                                                        f"ALL_IN_ONE_{folder.name}.zip"}
    with h5py.File(folder / "row_levels.h5") as h5:
        assert len(h5["lights_on"]) == len(h5["lights_off"]) == len(timing.SETTINGS)
        assert h5["lights_off/01/row_levels_adu"].shape == (12, 2160) and h5["lights_off/02/row_levels_adu"].shape[0] == 24
        assert h5["lights_on/07/row_levels_adu"].shape == (60, 128)  # the harmonic rows
        assert h5["lights_on/02"].attrs["exposure_ms"] == pytest.approx(5)
        assert h5["comparison/delay 2 ms/left"].shape == (1080,)
    assert not camera.is_connected and "SUBTRACTION" in capsys.readouterr().out


@pytest.mark.parametrize("light", [400.0, 5000.0])  # bright light that fades a little must not pass for a dark
def test_lights_left_on_are_noticed_before_step_2(tmp_path, light):
    camera = SteppyCamera(light=light)
    asked = []

    def ask(text):
        asked.append(text)
        if len(asked) == 2:
            camera.light *= 0.97
        if len(asked) == 3:
            camera.lights = False
        return ""

    def connect():
        camera.connect()
        return camera

    assert timing.main(ask=ask, connect=connect, folder=tmp_path, images=4) == 0
    assert len(asked) == 3 and "not dark yet" in asked[2]


def test_a_step_2_with_light_gives_no_verdict(connected):
    camera = connected(light=5000.0, grows=1.0)
    lit = timing.measure(camera, images=12, lit=True, say=_silent)
    camera.light *= 0.98
    dark = timing.measure(camera, images=12, say=_silent)
    text = "\n".join(timing.report_lines(lit, dark, timing.subtract(lit, dark)))
    assert "SUBTRACTION: NO CONCLUSION, it was not dark enough in step 2" in text and "WORKS" not in text


def test_step_1_without_light_gives_no_verdict(connected):
    camera = connected(grows=1.0)
    camera.lights = False  # they went off right after the quick look
    lit = timing.measure(camera, images=12, lit=True, say=_silent)
    camera.sensor_rows -= 0.3  # the camera's level drifts a little
    dark = timing.measure(camera, images=12, say=_silent)
    text = "\n".join(timing.report_lines(lit, dark, timing.subtract(lit, dark)))
    assert "SUBTRACTION: NO CONCLUSION, the light was not on in step 1" in text and "WORKS" not in text


@pytest.mark.parametrize("light, message", [
    (60000.0, "too bright"), (9000.0, "too bright"), (10.0, "Too little light")])
def test_unusable_light_is_noticed_before_step_1(tmp_path, light, message):
    camera = SteppyCamera(light=light)
    code, asked = _main(camera, tmp_path, "", "q")
    assert code == 1 and message in asked[1] and not list(tmp_path.iterdir()) and not camera.is_connected


def test_rows_without_a_usable_pixel_are_not_compared(connected):
    rows = _both(connected(light=40000.0), images=8)[2]
    assert "no usable pixel" in rows["exposure 15 ms"]["problem"] and np.isfinite(rows["delay 2 ms"]["left"])


def test_stopping_before_step_2_keeps_step_1_without_a_verdict(tmp_path, capsys):
    assert _main(SteppyCamera(), tmp_path, "", "q", images=4)[0] == 1
    (folder,) = tmp_path.iterdir()
    text = (folder / "report.txt").read_text(encoding="utf-8")
    assert "SUBTRACTION: NO CONCLUSION" in text and "WORKS" not in text and "stopped with q" in text
    capsys.readouterr()


def test_missing_trigger_pulses_do_not_spoil_the_rest(tmp_path, capsys):
    code, _asked = _main(SteppyCamera(pulses=False), tmp_path, "", "off", images=20)
    assert code == 0
    (folder,) = tmp_path.iterdir()
    text = (folder / "report.txt").read_text(encoding="utf-8")
    assert "step at 1 ms, external trigger, 128 rows: NOT TESTED" in text and "TIMING: AS EXPECTED. In all 6" in text
    assert "WORKS for the larger step; not everything could be judged" in text or "SUBTRACTION: NOT CLEAR" in text
    assert capsys.readouterr().out.count("skipped, no pictures") == 2  # step 2 does not try them again


def test_pulses_that_stop_halfway_do_not_block_the_next_recording(connected, monkeypatch):
    from hhg_control.camera.payload import CameraPayload

    camera = connected()
    real = camera.iter_frames

    def frames(*args, **kwargs):
        if camera.pending_acquisition_payloads:
            raise RuntimeError("Unpersisted acquisition payloads remain")
        if camera.get_trigger_mode() == TriggerMode.EXTERNAL_EXPOSURE_START:
            camera._pending_payloads.retain(CameraPayload.snapshot(
                np.zeros((1, 4, 4), np.uint16), [{}], origin="x", frames=1,
                recording_start=0))
            raise RuntimeError("timeout")
        return real(*args, **kwargs)

    monkeypatch.setattr(camera, "iter_frames", frames)
    timing.measure(camera, images=4, say=_silent)
    assert len(timing.measure(camera, images=4, say=_silent)) == 7


@pytest.mark.parametrize("stop", [RuntimeError("cable"), KeyboardInterrupt()])
def test_an_error_keeps_the_recordings_made_before_it(tmp_path, capsys, monkeypatch, stop):
    camera = SteppyCamera()
    camera.connect()
    real = camera.iter_frames

    def frames(*args, **kwargs):
        if camera.recordings == 16:  # in step 2
            raise stop
        return real(*args, **kwargs)

    monkeypatch.setattr(camera, "iter_frames", frames)
    monkeypatch.setattr(camera, "close", lambda: (_ for _ in ()).throw(RuntimeError("stuck")))
    assert _main(camera, tmp_path, "", "off")[0] == 1
    (folder,) = tmp_path.iterdir()
    text = (folder / "report.txt").read_text(encoding="utf-8")
    assert f"The check stopped: {str(stop) or 'Ctrl+C'}" in text
    assert "did not close properly" in text and "TIMING: NO CONCLUSION" in text
    assert camera.get_delay_time() == 0 and camera.get_trigger_mode() == TriggerMode.AUTO_SEQUENCE
    assert "stuck" in capsys.readouterr().err


def test_a_camera_in_an_unknown_state_is_said_with_the_first_error(tmp_path, capsys, monkeypatch):
    camera = SteppyCamera()
    camera.connect()

    def broken(_mode):  # only the settings with the external trigger change the trigger mode
        camera.state_unknown = True
        raise RuntimeError("mode not accepted")

    monkeypatch.setattr(camera, "set_trigger_mode", broken)
    assert _main(camera, tmp_path, images=4)[0] == 1
    error = capsys.readouterr().err
    assert "mode not accepted" in error and "Switch it off and on" in error


def test_a_failing_restore_does_not_hide_the_first_error(tmp_path, capsys, monkeypatch):
    camera = SteppyCamera()
    camera.connect()
    real = camera.iter_frames

    def frames(*args, **kwargs):
        if camera.recordings == 4:
            raise RuntimeError("cable")
        return real(*args, **kwargs)

    def no_answer(_mode):
        raise RuntimeError("no answer")

    monkeypatch.setattr(camera, "iter_frames", frames)
    monkeypatch.setattr(camera, "set_trigger_mode", no_answer)
    assert _main(camera, tmp_path, images=4)[0] == 1
    assert "no answer (after: cable)" in capsys.readouterr().err


def test_nothing_more_is_sent_to_a_camera_in_an_unknown_state(connected, monkeypatch):
    camera = connected()
    sent = []

    def lost(_delay):
        camera.state_unknown = True
        raise RuntimeError("no answer")

    monkeypatch.setattr(camera, "set_roi", lambda roi: sent.append(roi))
    monkeypatch.setattr(camera, "set_trigger_mode", lambda mode: sent.append(mode))
    with pytest.raises(RuntimeError, match="no answer"), timing.restored(camera):
        monkeypatch.setattr(camera, "set_delay_time", lost)
    assert not sent


def test_too_little_memory_is_said_before_anything_is_recorded(connected, monkeypatch):
    camera = connected()
    monkeypatch.setattr("hhg_control.safe_io.available_physical_memory_bytes", lambda: 2 ** 29)
    with pytest.raises(MemoryError, match="0.5 GB is free"):
        timing.prepare(camera, 4)
    assert not camera.pictures


def test_images_without_a_readable_time_give_no_timing_conclusion(connected):
    camera = connected()
    camera.lights = False
    results = timing.measure(camera, images=40, settings=timing.SETTINGS[:6], say=_silent)
    results[0]["times_us"][5] = np.nan
    assert timing.analyse(results)[0]["interval_ms"] == pytest.approx(35.522, abs=0.002)  # one only drops its own
    for result in results:
        result["times_us"][:] = np.nan
    assert "no readable time" in timing.timing_conclusions(timing.analyse(results))[0]


def test_leaving_or_a_missing_camera_changes_nothing(tmp_path, capsys):
    def missing():
        raise RuntimeError("no camera")

    assert timing.main(ask=lambda _text: "q", connect=missing, folder=tmp_path) == 1
    assert timing.main(ask=lambda _text: "", connect=missing, folder=tmp_path) == 1
    assert "no camera" in capsys.readouterr().err and not list(tmp_path.iterdir())
