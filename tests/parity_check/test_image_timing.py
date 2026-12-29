"""The camera timing test finds the cause of the row jump and the shortest pause. Simulated camera only."""

import re

import h5py
import numpy as np
import pytest

from hhg_control.camera.drivers.base_camera import ReadoutMode, TriggerMode
from parity_check import image_timing as timing
from tests.fakes.camera import MockPcoCamera
from tests.fakes.triggered_camera import encode_bcd_timestamp

ROW_MS = 35.522 / 2160  # one readout of half the rows takes 17.76 ms


class JumpyCamera(MockPcoCamera):
    """Free running, rows beyond the jump are 1 ADU lower; with a pause of 0.5 ms or more they are not.

    ``rule`` moves the jump with the exposure (``outwards``, ``inwards``) or not (``fixed``).
    A delay only makes a pause once delay and exposure are longer than one readout.
    """

    WIDTH, HEIGHT = 120, 2160

    def __init__(self, rule="outwards", pulses=True, removable=True, jumps_until=999, light=0.0):
        super().__init__()
        self.rule, self.pulses, self.removable = rule, pulses, removable
        self.jumps_until, self.light = jumps_until, light  # recording number; ADU per ms
        self.recordings = 0
        self.noise = np.random.default_rng(3)
        self.sensor_rows = self.noise.normal(300, 0.3, self.HEIGHT)
        self.pictures = []
        self.delays = []

    def set_delay_time(self, delay_s):
        super().set_delay_time(delay_s)
        self.delays.append(delay_s)

    def iter_frames(self, num_frames, batch_size=4, stop_check=None):
        external = self.get_trigger_mode() == TriggerMode.EXTERNAL_EXPOSURE_START
        self.recordings += 1
        if external and not self.pulses:
            raise RuntimeError("no trigger")
        exposure, delay, readout = self.get_exposure_time() * 1e3, self.get_delay_time() * 1e3, 1080 * ROW_MS
        interval = readout + max(readout, delay + exposure)
        if external:
            interval = np.ceil(interval)
        rows = self.sensor_rows + self.light * exposure
        if self.recordings <= self.jumps_until and (interval - 2 * readout < 0.4 or not self.removable):
            sign = {"outwards": -1, "inwards": 1, "fixed": 0}[self.rule]
            jump = round(389 + sign * (exposure - 10) / ROW_MS)
            distance = np.abs(np.arange(self.HEIGHT) - 1079.5) + 0.5
            rows[distance > jump] -= 1.0
        for first in range(0, num_frames, batch_size):
            count = min(batch_size, num_frames - first)
            level = rows + self.noise.normal(0, 1.4, (count, self.HEIGHT))
            images = np.rint(level[:, :, None] + self.noise.normal(0, 4.5, (count, self.HEIGHT, self.WIDTH))).astype(np.uint16)
            images[:, 5::97, 24] = 900  # hot pixels
            for index in range(count):
                images[index, 0, :14] = encode_bcd_timestamp(first + index + 1, round((first + index) * interval * 1000))
            self.pictures.append((images, images.copy()))
            yield images, [{"frame_id": first + index + 1} for index in range(count)]


@pytest.fixture
def connected():
    cameras = []

    def make(**kwargs):
        camera = JumpyCamera(**kwargs)
        camera.connect()
        cameras.append(camera)
        return camera

    yield make
    for camera in cameras:
        camera.close()


def _run(camera, images=40):
    results = timing.measure(camera, images=images, say=lambda _text: None)
    table = timing.analyse(results)
    return results, table, "\n".join(timing.report_lines(table, 2160))


def test_finds_the_jump_its_cause_and_the_shortest_pause(connected):
    camera = connected()
    _results, table, text = _run(camera)
    rows = {row["setting"].name: row for row in table}
    assert rows["as now"]["jump"][0] == pytest.approx(389, abs=2)
    assert rows["as now"]["jump"][1] == pytest.approx(-1, abs=0.35)
    assert rows["as now"]["interval_ms"] == pytest.approx(35.522, abs=0.002)
    assert rows["exposure 5 ms"]["jump"][0] == pytest.approx(693, abs=3)
    assert rows["exposure 15 ms"]["jump"][0] == pytest.approx(85, abs=3)
    assert rows["delay 5 ms"]["jump"] is not None and rows["delay 9 ms"]["jump"] is None
    assert "CAUSE CONFIRMED" in text
    assert "SHORTEST DELAY WITHOUT A JUMP: 9 ms (36.76 ms between images, 3.5 % slower than now)" in text
    assert "External trigger: 36.00 ms between images, jump: none." in text


@pytest.mark.parametrize("rule, verdict", [("inwards", "CAUSE CONFIRMED"), ("fixed", "CAUSE: not the exposure")])
def test_other_causes_are_told_apart(connected, rule, verdict):
    assert verdict in _run(connected(rule=rule))[2]


def test_says_so_when_no_delay_helps(connected):
    text = _run(connected(removable=False))[2]
    assert "None of the delays removed the jump." in text and "SHORTEST" not in text


def test_a_jump_that_fades_by_itself_gives_no_cause_and_no_delay(connected):
    text = _run(connected(jumps_until=1))[2]
    assert "NO CONCLUSION" in text and "changes by itself" in text
    assert "SHORTEST" not in text and "CAUSE" not in text


def test_light_on_the_camera_gives_no_conclusion(connected):
    text = _run(connected(light=1.0), images=12)[2]
    assert re.search(r"NO CONCLUSION: light reached the camera. The level rises by (9|10|11) ADU", text)
    assert "SHORTEST" not in text and "CAUSE" not in text


def _table(jumps, interval=35.5):
    """One row for each setting with the given jump place, or None."""
    return [{"setting": setting, "interval_ms": interval + setting.delay_ms / 10, "level_adu": 300.0,
             "jump": None if jumps.get(setting.name, 389) is None else (jumps.get(setting.name, 389), -1.0)}
            for setting in timing.SETTINGS]


@pytest.mark.parametrize("clean, expected", [
    (["delay 1 ms"], "DELAY NOT CLEAR: the jump is gone at some delays, but it is back"),
    (["delay 1 ms", "delay 9 ms", "delay 12 ms", "delay 19 ms"], "SHORTEST DELAY WITHOUT A JUMP: 9 ms (36.40 ms"),
    (["delay 19 ms"], "DELAY NOT CLEAR: only the longest one, 19 ms"),
    ([], "None of the delays removed the jump."),
])
def test_one_clean_recording_alone_does_not_name_a_delay(clean, expected):
    assert expected in "\n".join(timing.conclusions(_table(dict.fromkeys(clean)), 2160))


@pytest.mark.parametrize("first, last", [(None, 389), (389, None), (389, 600)])
def test_no_conclusion_when_todays_settings_disagree(first, last):
    (line,) = timing.conclusions(_table({"as now": first, "as now, repeated": last}), 2160)
    assert line.startswith("NO CONCLUSION: today's settings gave different results")


def test_images_without_a_readable_time_are_not_given_a_speed():
    delays = dict.fromkeys(["delay 9 ms", "delay 12 ms", "delay 19 ms"])
    text = "\n".join(timing.conclusions(_table({"exposure 5 ms": 693, "exposure 15 ms": 85, **delays}, float("nan")), 2160))
    assert "CAUSE NOT CLEAR" in text and "no readable time" in text and "nan" not in text
    assert "SHORTEST DELAY WITHOUT A JUMP: 9 ms (time between images unknown)" in text


def test_one_unreadable_time_only_drops_its_own_intervals(connected):
    results = timing.measure(connected(), images=12, settings=(timing.Setting("as now"),), say=lambda _text: None)
    results[0]["times_us"][5] = np.nan
    assert timing.analyse(results)[0]["interval_ms"] == pytest.approx(35.522, abs=0.002)


def test_pictures_are_only_read_and_the_settings_are_restored(connected):
    camera = connected()
    camera.set_delay_time(0.003)
    trigger = camera.get_trigger_mode()
    timing.measure(camera, images=4, say=lambda _text: None)
    assert camera.get_trigger_mode() == trigger != TriggerMode.EXTERNAL_EXPOSURE_START  # which was the last setting
    assert camera.pictures and all(np.array_equal(seen, copy) for seen, copy in camera.pictures)
    assert camera.get_delay_time() == 0.003
    assert camera.get_roi() == (0, 0, 120, 2160) and camera.get_readout_mode() == ReadoutMode.GLOBAL_SHUTTER


def test_delay_is_restored_after_an_error(connected, monkeypatch):
    camera = connected()
    monkeypatch.setattr(camera, "iter_frames", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("cable")))
    with pytest.raises(RuntimeError, match="cable"):
        timing.measure(camera, images=4, settings=(timing.Setting("x", delay_ms=5),), say=lambda _text: None)
    assert camera.delays[-1] == 0.0


def test_missing_trigger_pulses_do_not_spoil_the_rest(connected):
    results, _table, text = _run(connected(pulses=False), images=12)
    assert len(results) == len(timing.SETTINGS) - 1 and "External trigger" not in text


def test_double_click_run_writes_the_report_and_closes_the_camera(tmp_path, capsys):
    camera = JumpyCamera()

    def connect():
        camera.connect()
        return camera

    assert timing.main(ask=lambda _text: "", connect=connect, folder=tmp_path, images=12) == 0
    (folder,) = tmp_path.iterdir()
    assert {path.name for path in folder.iterdir()} == {"report.txt", "row_levels.png", "row_levels.h5"}
    with h5py.File(folder / "row_levels.h5") as h5:
        assert len(h5) == len(timing.SETTINGS) and h5["01/row_levels_adu"].shape == (12, 2160)
        assert h5["02"].attrs["exposure_ms"] == pytest.approx(5)
    assert not camera.is_connected and "Setting" in capsys.readouterr().out


@pytest.mark.parametrize("stop", [RuntimeError("cable"), KeyboardInterrupt()])
def test_an_error_keeps_the_recordings_made_before_it(tmp_path, capsys, monkeypatch, stop):
    camera = JumpyCamera()
    camera.connect()
    real = camera.iter_frames

    def frames(*args, **kwargs):
        if camera.recordings == 3:
            raise stop
        return real(*args, **kwargs)

    monkeypatch.setattr(camera, "iter_frames", frames)
    monkeypatch.setattr(camera, "close", lambda: (_ for _ in ()).throw(RuntimeError("stuck")))
    assert timing.main(ask=lambda _text: "", connect=lambda: camera, folder=tmp_path, images=12) == 1
    (folder,) = tmp_path.iterdir()
    text = (folder / "report.txt").read_text(encoding="utf-8")
    assert "exposure 15 ms" in text and "NO CONCLUSION" in text and "SHORTEST" not in text
    assert "The test stopped" in text and "did not close properly" in text
    assert camera.get_delay_time() == 0 and camera.get_trigger_mode() == TriggerMode.AUTO_SEQUENCE
    assert "stuck" in capsys.readouterr().err


def test_a_camera_in_an_unknown_state_is_said_with_the_first_error(tmp_path, capsys, monkeypatch):
    camera = JumpyCamera()
    camera.connect()

    def broken(_mode):  # only the last setting changes the trigger mode
        camera.state_unknown = True
        raise RuntimeError("mode not accepted")

    monkeypatch.setattr(camera, "set_trigger_mode", broken)
    assert timing.main(ask=lambda _text: "", connect=lambda: camera, folder=tmp_path, images=4) == 1
    error = capsys.readouterr().err
    assert "mode not accepted" in error and "Switch it off and on" in error


def test_a_failing_restore_does_not_hide_the_first_error(tmp_path, capsys, monkeypatch):
    camera = JumpyCamera()
    camera.connect()
    monkeypatch.setattr(camera, "iter_frames", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("cable")))

    def no_answer(_mode):
        raise RuntimeError("no answer")

    monkeypatch.setattr(camera, "set_trigger_mode", no_answer)
    assert timing.main(ask=lambda _text: "", connect=lambda: camera, folder=tmp_path, images=4) == 1
    assert "no answer (after: cable)" in capsys.readouterr().err


def test_too_little_memory_is_said_before_anything_is_recorded(connected, monkeypatch):
    camera = connected()
    monkeypatch.setattr("hhg_control.safe_io.available_physical_memory_bytes", lambda: 2 ** 29)
    with pytest.raises(MemoryError, match="0.5 GB is free"):
        timing.measure(camera, images=4, say=lambda _text: None)
    assert not camera.pictures


def test_leaving_or_a_missing_camera_changes_nothing(tmp_path, capsys):
    def missing():
        raise RuntimeError("no camera")

    assert timing.main(ask=lambda _text: "q", connect=missing, folder=tmp_path) == 1
    assert timing.main(ask=lambda _text: "", connect=missing, folder=tmp_path) == 1
    assert "no camera" in capsys.readouterr().err and not list(tmp_path.iterdir())
