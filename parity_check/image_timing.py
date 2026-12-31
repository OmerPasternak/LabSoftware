"""Where do the row steps come from, and does subtracting a dark with the same settings remove them?

The pictures have small steps in whole rows, mirrored about the middle of the
sensor. In Global Shutter the camera reads the sensor twice for each image,
first a reference and then the picture, both from the outer rows to the middle.
What happens during a readout leaves a step at the row being read:

* the larger step (about 1 ADU) follows the time since the previous image;
* the smaller one (about 0.5 ADU) sits at exposure / 16.4 us rows from the middle.

This check records the same camera settings twice with the new software's own
driver: step 1 with the lights on, step 2 with them off. It asks when to switch.
The laser stays blocked and no motor moves.

For every setting the average lights-off picture is subtracted from the average
lights-on picture. The room light is never even, so each setting is compared
with another timing: there the light cancels, and only the steps remain. The
report gives each step with the lights on, with the lights off, and what the
subtraction leaves.

The pictures themselves are only read and are not saved. The report keeps the
row levels. Close LabVIEW and the new software first, then double-click
``timing_and_subtraction_check.bat``. Do not close its window while it runs:
the camera would keep the check's settings.
"""

from __future__ import annotations

import sys
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterator

import numpy as np

FOLDER = Path(__file__).resolve().parent
sys.path[:0] = [str(FOLDER.parent / "src"), str(FOLDER.parent)]  # this checkout's hhg_control and parity_check

from parity_check.single_file import add_single_file  # noqa: E402  (here, so that a problem shows before the recording)

IMAGES = 200  # full sensor: about 2.2 GB in memory
SENSOR_ROWS = 2160
HARMONIC_ROWS = (1016, 1144)  # as typed in the camera window
FIRST_COLUMN = 20  # the first columns of row 1 hold the camera's time stamp
JUMP_WINDOW = 15  # rows averaged on each side of a possible jump
BEND_WINDOW = 121  # the level also bends slowly towards the outer rows; that is not a jump
JUMP_LIMIT = 6.0  # times the scatter of the same step elsewhere
SMALLEST_JUMP_ADU = 0.4
SAME_PLACE_ROWS = 4  # two steps this close together are the same step
ROW_TIME_MS = 0.0164  # the camera reads one row in each half in this time (manual, 160 MHz)
GAP_ROWS = 3  # pause after each readout, in row times: 35.522 ms = 2 x (1080 + 3) x 16.40 us
# The larger step comes this long after the end of the previous image's readout (measured 24. to 29.12.26).
STEP_AFTER_MS, STEP_PER_ROW_MS = 0.09, 0.01345
HOT_ADU = 25.0  # a pixel this far from its row's middle value in the dark is left out everywhere
LIGHT_MIN_ADU = 30.0  # step 1 needs at least this much light in 10 ms
LIGHT_MAX_ADU = 6000.0  # above this in 10 ms the noise of the light itself hides the steps
LIGHT_LEFT = 0.1  # part of step 1's light that may be left in step 2
TOO_BRIGHT_ADU = 50000
WORKS_BELOW = 0.25  # "works": less than this part of a step is left, error included


@dataclass(frozen=True)
class Setting:
    """One recording: exposure and delay in ms; ``external`` waits for the trigger input.

    ``partner`` names the setting with another timing that it is compared with.
    ``harmonic`` records only the rows of the harmonics. ``times`` multiplies the
    number of images, where a step is small or the picture has few rows.
    """

    name: str
    exposure_ms: float = 10.0
    delay_ms: float = 0.0
    external: bool = False
    harmonic: bool = False
    partner: str = ""
    times: int = 1

    @property
    def kind(self) -> str:
        """Which step the comparison with the partner shows: see ``KINDS``."""
        return "your settings" if self.harmonic else "larger" if self.exposure_ms == 10 else "smaller"


# The settings that need trigger pulses come last: without pulses the others are still complete.
SETTINGS = (
    Setting("as now"),
    Setting("exposure 5 ms", exposure_ms=5, partner="as now", times=2),
    Setting("exposure 15 ms", exposure_ms=15, partner="as now", times=2),
    Setting("delay 2 ms", delay_ms=2, partner="as now"),
    Setting("delay 12 ms", delay_ms=12, partner="as now"),
    Setting("as now, repeated"),
    Setting("1 ms, 128 rows", exposure_ms=1, harmonic=True, times=5),
    Setting("external trigger", external=True, partner="as now"),
    Setting("1 ms, 128 rows, trigger", exposure_ms=1, external=True, harmonic=True, partner="1 ms, 128 rows", times=5),
)


# --------------------------------------------------------------------------
# Rows and steps
# --------------------------------------------------------------------------

def row_levels(image: np.ndarray, lit: bool = False) -> np.ndarray:
    """Level of each row in ADU from every 4th column; in a dark without hot pixels. The image is only read."""
    sample = image[:, FIRST_COLUMN::4].astype(np.float32)
    if lit:  # uneven light is not a hot pixel
        return sample.mean(axis=1)
    middle = np.median(sample, axis=1, keepdims=True)
    used = np.abs(sample - middle) <= HOT_ADU
    return (sample * used).sum(axis=1) / used.sum(axis=1)


def from_middle(rows: np.ndarray) -> np.ndarray:
    """Average of the two rows at the same distance from the middle; index 0 is the row next to it.

    The camera reads both halves at the same time, so what depends on the time
    of the readout is the same in both.
    """
    half = len(rows) // 2
    return (rows[:half][::-1] + rows[half:half * 2]) / 2


def find_jump(profile: np.ndarray) -> tuple[int, float] | None:
    """(rows from the middle, size in ADU) of the largest sudden step, or None if it is within the scatter."""
    width, half = JUMP_WINDOW, BEND_WINDOW // 2
    total = np.concatenate([[0.0], np.cumsum(profile)])
    centres = np.arange(width, len(profile) - 2 * width)  # the outermost rows bend by themselves
    steps = (total[centres + width] - 2 * total[centres] + total[centres - width]) / width
    around = np.lib.stride_tricks.sliding_window_view(np.pad(steps, half, mode="reflect"), BEND_WINDOW)
    steps = steps - np.median(around, axis=1)
    scatter = 1.4826 * np.median(np.abs(steps))
    best = int(np.argmax(np.abs(steps)))
    size = float(steps[best])
    if abs(size) < max(SMALLEST_JUMP_ADU, JUMP_LIMIT * scatter):
        return None
    return int(centres[best]), size


def _sharp(profile: np.ndarray) -> np.ndarray:
    """The profile without its slow bend: minus the average of the rows around each row."""
    width = min(BEND_WINDOW, len(profile) // 4 * 2 + 1)
    around = np.convolve(np.pad(profile, width // 2, mode="reflect"), np.ones(width) / width, "valid")
    return profile - around


@lru_cache(maxsize=2048)
def _step_shape(count: int, place: int) -> np.ndarray:
    """What a step of 1 ADU, ``place`` rows from the middle, looks like after ``_sharp``."""
    return _sharp((np.arange(count) >= place).astype(float))


def _fitted_rows(count: int) -> slice:
    """The rows used for fits: the outermost ones bend too fast to tell a step from the bend."""
    return slice(2, count - 3) if count < 200 else slice(10, count - 100)


def _fit(profile: np.ndarray, places: tuple[int, ...]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    used = _fitted_rows(len(profile))
    design = np.stack([_step_shape(len(profile), place)[used] for place in places], axis=1)
    values = _sharp(profile)[used]
    sizes, *_rest = np.linalg.lstsq(design, values, rcond=None)
    return sizes, values - design @ sizes, design


def step_sizes(profile: np.ndarray, places: tuple[int, ...]) -> tuple[np.ndarray, np.ndarray]:
    """Sizes in ADU (outer minus inner rows) of steps at known rows from the middle, and their errors.

    All steps are fitted together, because two of them can be close. The error
    comes from the scatter of the rows or, if larger, from the scatter of the
    same fit at rows where no step is known.
    """
    count = len(profile)
    sizes, rest, design = _fit(profile, places)
    scatter = float(np.sqrt((rest ** 2).sum() / (len(rest) - len(places))))
    used, spacing = _fitted_rows(count), max(1, count // 70)
    elsewhere = [place for place in range(used.start + 3, used.stop - 3, spacing)
                 if min(abs(place - known) for known in places) > max(2, spacing)]
    if len(elsewhere) >= 5:
        shapes = np.stack([_step_shape(count, place)[used] for place in elsewhere])
        scatter = max(scatter, float(np.sqrt(np.mean((shapes @ rest) ** 2 / (shapes ** 2).sum(axis=1)))))
    errors = scatter * np.sqrt(np.diag(np.linalg.inv(design.T @ design)))
    return sizes, errors


def expected_step(rows: int, interval_ms: float) -> tuple[int, int] | None:
    """(rows from the middle, sign) of the larger step by the camera's timing, or None if no readout is hit.

    ``rows`` is the picture height. The sign is that of outer minus inner rows:
    +1 in the reference readout, which is subtracted, and -1 in the picture's.
    For exposures shorter than one readout.
    """
    half = rows // 2
    start_ms = interval_ms - (2 * half + GAP_ROWS) * ROW_TIME_MS  # of the reference readout
    line = (STEP_AFTER_MS + STEP_PER_ROW_MS * rows - start_ms) / ROW_TIME_MS
    if 0 <= line < half:
        return round(half - line), 1
    line -= half + GAP_ROWS
    return (round(half - line), -1) if 0 <= line < half else None


def two_steps(profile: np.ndarray) -> tuple[int, int]:
    """Rows from the middle of the two steps that explain a short profile best."""
    rows = range(3, len(profile) - 6)
    pairs = [(first, second) for first in rows for second in rows if second - first > 2]
    return min(pairs, key=lambda pair: float((_fit(profile, pair)[1] ** 2).sum()))


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------

def record(camera: Any, setting: Setting, images: int, lit: bool = False) -> dict[str, Any]:
    """Record one setting: row levels [image, row] in ADU, the average picture, and the camera's own times in us.

    The first image is not in the average: it has no image before it, so it
    lacks the larger step.
    """
    from hhg_control.camera.drivers.base_camera import TriggerMode
    from hhg_control.camera.drivers.pco_timestamp import decode_bcd_timestamp

    mode = TriggerMode.EXTERNAL_EXPOSURE_START if setting.external else TriggerMode.AUTO_SEQUENCE
    if camera.get_trigger_mode() != mode:
        camera.set_trigger_mode(mode)
    sensor = camera.get_sensor_info()
    first_row, end_row = HARMONIC_ROWS if setting.harmonic else (0, sensor["height"])
    area = (0, first_row, sensor["width"], end_row)
    if camera.get_roi() != area:
        camera.set_roi(area)
    camera.set_exposure_time(setting.exposure_ms / 1000)
    camera.set_delay_time(setting.delay_ms / 1000)
    # Keep the pictures until the camera has stopped, so that measuring them cannot slow it down.
    with closing(camera.iter_frames(images * setting.times, batch_size=4)) as frames:  # also stops the camera on Ctrl+C
        pictures = [batch for batch, _metadata in frames]
    total = -pictures[0][0].astype(np.int64)
    for batch in pictures:
        total += batch.sum(axis=0, dtype=np.int64)
    stamps = [decode_bcd_timestamp(image[0, :14]) for batch in pictures for image in batch]
    return {"setting": setting, "lit": lit, "average": (total / (len(stamps) - 1)).astype(np.float32),
            "levels": np.array([row_levels(image, lit) for batch in pictures for image in batch]),
            "times_us": np.array([np.nan if stamp is None else stamp[1] for stamp in stamps], dtype=float),
            "exposure_ms": camera.get_exposure_time() * 1000, "delay_ms": camera.get_delay_time() * 1000}


def light_level(camera: Any) -> tuple[float, bool]:
    """(light in ADU that reaches each pixel in 10 ms, too bright?) from a few quick pictures.

    A dark has the same level at 5 and at 15 ms, so what it gains is light. The
    longest exposure also shows whether any recording would be too bright.
    """
    short, long = (record(camera, Setting("quick look", exposure_ms=exposure), 3, lit=True)["average"][:, FIRST_COLUMN:]
                   for exposure in (5, 15))
    light = float(long.mean(dtype=np.float64) - short.mean(dtype=np.float64))
    return light, light > LIGHT_MAX_ADU or bool((long > TOO_BRIGHT_ADU).mean() > 0.001)


def _dark_enough(left: float, light: float) -> bool:
    """Whether the light left in step 2 is small enough to call it a dark."""
    return left <= max(5.0, LIGHT_LEFT * light)


@contextmanager
def restored(camera: Any) -> Iterator[None]:
    """Give the camera its delay, trigger mode and full sensor back at the end, also after an error."""
    delay, trigger, sensor = camera.get_delay_time(), camera.get_trigger_mode(), camera.get_sensor_info()

    def in_turn(*commands: Callable[[], None]) -> None:
        if commands and not getattr(camera, "state_unknown", False):
            try:
                commands[0]()
            finally:
                in_turn(*commands[1:])

    try:
        yield
    finally:
        in_turn(lambda: camera.set_delay_time(delay), lambda: camera.set_trigger_mode(trigger),
                lambda: camera.set_roi((0, 0, sensor["width"], sensor["height"])))


def prepare(camera: Any, images: int = IMAGES) -> None:
    """Global Shutter, and enough free memory for the largest recording."""
    from hhg_control.camera.drivers.base_camera import ReadoutMode
    from hhg_control.safe_io import available_physical_memory_bytes

    sensor = camera.get_sensor_info()
    most = images * max(setting.times for setting in SETTINGS if not setting.harmonic)
    needed = most * sensor["width"] * sensor["height"] * 2 + 2 ** 30
    free = available_physical_memory_bytes()
    if free < needed:
        raise MemoryError(f"it needs {needed / 2 ** 30:.1f} GB of free memory and only {free / 2 ** 30:.1f} GB is free. "
                          "Close a large program and start it again.")
    if camera.get_readout_mode() != ReadoutMode.GLOBAL_SHUTTER:
        camera.set_exposure_time(0.01)
        camera.set_readout_mode(ReadoutMode.GLOBAL_SHUTTER)


def measure(camera: Any, *, images: int = IMAGES, settings: tuple[Setting, ...] = SETTINGS, lit: bool = False,
            say: Callable[[str], None] = print, results: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Record every setting on a connected camera; use it inside ``restored``.

    ``results`` is filled as the recordings finish, so an error keeps the ones
    already made. A setting with the external trigger is skipped if no pulses
    arrive.
    """
    results = [] if results is None else results
    for number, setting in enumerate(settings, 1):
        say(f"  {number} of {len(settings)}: {setting.name}...")
        try:
            results.append(record(camera, setting, images, lit))
        except Exception as exc:
            if not setting.external or getattr(camera, "state_unknown", False):
                raise
            say(f"     skipped, no pictures with the external trigger: {exc}")
            # Pictures of a stopped recording would block the next one. This check keeps no pictures.
            camera.recover_pending_payloads(lambda _payload: None)
    return results


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------

def _outer(profile: np.ndarray) -> float:
    """Level of the outer rows against the rows next to the middle, in ADU."""
    count = len(profile)
    return float(profile[-60:-10].mean() - profile[20:200].mean()) if count >= 400 else float("nan")


def analyse(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Image interval and, for full-sensor darks, the larger step and the outer rows of every setting.

    Every setting is judged by itself: a comparison would hide a step that both have.
    """
    table = []
    for result in results:
        profile = from_middle(result["levels"][1:].mean(axis=0))
        intervals = np.diff(result["times_us"]) / 1000
        intervals = intervals[np.isfinite(intervals)]  # an image without a readable time has no interval
        known = 2 * intervals.size >= len(result["times_us"]) - 1 > 0
        table.append({
            "setting": result["setting"],
            "interval_ms": float(np.median(intervals)) if known else float("nan"),
            "interval_mean_ms": float(np.mean(intervals)) if known else float("nan"),  # shows missed pulses
            "interval_spread_ms": float(np.ptp(intervals)) if known else float("nan"),
            "jump": None if result["lit"] or result["setting"].harmonic else find_jump(profile),
            "outer_adu": _outer(profile),
        })
    return table


def _good_pixels(darks: list[np.ndarray], lights: list[np.ndarray]) -> np.ndarray:
    """The pixels used for every profile of one comparison: not hot in any dark, not too bright in any light."""
    good = np.ones(darks[0].shape, dtype=bool)
    good[:, :FIRST_COLUMN] = False
    for dark in darks:
        good &= np.abs(dark - np.median(dark, axis=1, keepdims=True)) <= HOT_ADU
    for light in lights:
        good &= light <= TOO_BRIGHT_ADU
    return good


def _average(recorded: dict[str, dict[str, Any]], name: str) -> np.ndarray:
    """Average picture of a setting; with its repetition at the end, a steady drift of the light cancels too."""
    return np.mean([recorded[one]["average"] for one in (name, f"{name}, repeated") if one in recorded], axis=0)


def _level(results: list[dict[str, Any]], name: str, rows: slice = slice(None)) -> float:
    return next((float(result["average"][rows, FIRST_COLUMN:].mean(dtype=np.float64)) for result in results
                 if result["setting"].name == name), float("nan"))


def _light(lit: list[dict[str, Any]], dark: list[dict[str, Any]], name: str, rows: slice = slice(None)) -> float:
    """Light per pixel in ADU in one setting: lights on minus lights off."""
    return _level(lit, name, rows) - _level(dark, name, rows)


def subtract(lit: list[dict[str, Any]], dark: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What is left of each step after subtracting the dark with the same settings.

    The light is uneven, so every setting is compared with its partner, which
    has the same light but its steps in other rows. With L and D the average
    pictures with the lights on and off, and r the ratio of their light:
    ``on = L - r L'``, ``off = D - r D'`` and ``left = on - off``. If the steps
    do not depend on the light, ``left`` is flat.
    """
    by_name = [{result["setting"].name: result for result in results} for results in (lit, dark)]
    times = [{row["setting"].name: row for row in analyse(results)} for results in (lit, dark)]
    table = []
    for result in dark:
        setting = result["setting"]
        pair = (setting.name, setting.partner)
        if not setting.partner or any(name not in recorded for recorded in by_name for name in pair):
            continue
        row: dict[str, Any] = {"setting": setting, "place": None, "problem": "", "kind": setting.kind}
        table.append(row)
        if any(abs(times[0][name][key] - times[1][name][key]) > 2 * ROW_TIME_MS
               for name in pair for key in ("interval_ms", "interval_mean_ms")):
            row["problem"] = "the time between images was not the same in both steps"
            continue
        lights, darks = ([_average(recorded, name) for name in pair] for recorded in by_name)
        good = _good_pixels(darks, lights)
        used = good.sum(axis=1)
        if not used.all():
            row["problem"] = "some rows have no usable pixel: too bright, or not dark in step 2"
            continue
        light, partner_light, level, partner_level = (
            from_middle((picture * good).sum(axis=1, dtype=np.float64) / used) for picture in (*lights, *darks))
        # The same rows in the first recording: light that is weaker in the middle is not a light that is off.
        usual = _light(lit, dark, "as now", slice(*HARMONIC_ROWS) if setting.harmonic else slice(None)) / 10  # per ms
        gained = [(light - level).mean(), (partner_light - partner_level).mean()]
        if min(one / by_name[1][name]["setting"].exposure_ms for one, name in zip(gained, pair)) < usual / 2:
            row["problem"] = "the light was not on in step 1, or not off in step 2, during this recording"
            continue
        ratio = gained[0] / gained[1]
        on, off = light - ratio * partner_light, level - ratio * partner_level
        profiles = {"on": on, "off": off, "left": on - off}
        # The row where the step was found, or else where the timing puts it: a fit there needs fewer images.
        jumps = [times[1][name]["jump"] or expected_step(SENSOR_ROWS, times[1][name]["interval_ms"]) for name in pair]
        if setting.harmonic:
            places = list(two_steps(off))
            expected = expected_step(2 * len(off), times[1][setting.name]["interval_ms"])
            if expected is None:
                row["problem"] = "no step is expected at this time between images"
                continue
            place = min(places, key=lambda at: abs(at - expected[0]))  # the other one is the partner's
        elif None in jumps:
            row["problem"] = "no larger step is expected at this time between images"
            continue
        else:
            smaller = [round(by_name[1][name]["setting"].exposure_ms / ROW_TIME_MS) for name in pair]
            place = smaller[0] if smaller[0] != smaller[1] else jumps[0][0]
            places = _apart([place, *(jump[0] for jump in jumps), *smaller])
        row.update(place=place, profiles=profiles, light=float(gained[0]))
        for name, profile in profiles.items():
            sizes, errors = step_sizes(profile, tuple(places))
            row[name], row[f"{name}_error"] = float(sizes[places.index(place)]), float(errors[places.index(place)])
            row[f"outer_{name}"] = _outer(profile)
    return table


def _apart(places: list[int]) -> list[int]:
    """The places without repeats: steps closer together than ``SAME_PLACE_ROWS`` cannot be told apart."""
    kept: list[int] = []
    for place in places:
        if all(abs(place - other) > SAME_PLACE_ROWS for other in kept):
            kept.append(place)
    return kept


def timing_conclusions(table: list[dict[str, Any]]) -> list[str]:
    """Do the steps in the darks sit where the camera's own timing puts them?"""
    rows = [row for row in table if not row["setting"].harmonic]
    by_name = {row["setting"].name: row for row in rows}
    now, again = by_name.get("as now"), by_name.get("as now, repeated")
    if now is None or again is None:
        return ["TIMING: NO CONCLUSION, the check did not get as far as repeating today's settings."]
    if now["jump"] is None or again["jump"] is None or abs(now["jump"][0] - again["jump"][0]) > SAME_PLACE_ROWS:
        return ["TIMING: NO CONCLUSION, today's settings gave different steps at the start and at the end "
                f"({_place(now['jump'])}; {_place(again['jump'])})."]
    if not all(np.isfinite(row["interval_ms"]) for row in rows):
        return ["TIMING: NO CONCLUSION, the images carry no readable time."]
    wrong = []
    for row in rows:
        expected = expected_step(SENSOR_ROWS, row["interval_ms"])
        found = row["jump"]
        if (found is None) != (expected is None) or (found and expected and (
                abs(found[0] - expected[0]) > SAME_PLACE_ROWS or np.sign(found[1]) != expected[1])):
            wrong.append(f"{row['setting'].name}: {_place(found)}, expected {_place(expected)}")
    if wrong:
        return ["TIMING: NOT AS EXPECTED. " + "; ".join(wrong) + "."]
    return [f"TIMING: AS EXPECTED. In all {len(rows)} full-sensor darks the larger step is where the time between "
            f"images puts it, within {SAME_PLACE_ROWS} rows. It comes from the camera's timing."]


def _place(step: tuple[int, float] | None) -> str:
    return "none" if step is None else f"{step[0]} rows from the middle"


KINDS = {"larger": "larger step", "smaller": "smaller step",
         "your settings": "step at 1 ms, external trigger, 128 rows"}


def _pooled(rows: list[dict[str, Any]]) -> tuple[float, float]:
    """(part of the step that is left, its error), averaged over the settings by their precision."""
    parts = np.array([row["left"] / row["off"] for row in rows])
    weights = np.array([(row["off"] / row["left_error"]) ** 2 for row in rows])
    return float((parts * weights).sum() / weights.sum()), float(weights.sum() ** -0.5)


def _left(rows: list[dict[str, Any]]) -> tuple[str, str]:
    """(verdict, sentence) for one kind of step: how much of it the subtraction leaves."""
    clear = [row for row in rows if not row["problem"] and abs(row["off"]) > 4 * row["off_error"]]
    if not clear:
        reasons = sorted({row["problem"] or "the step is too small in the dark to judge" for row in rows})
        return "NOT CLEAR", "; ".join(reasons)
    part, error = _pooled(clear)
    text = f"{100 * part:+.0f} +- {100 * error:.0f} % is left"
    # One setting alone counts too: opposite leftovers would cancel in the average.
    alone = [row for row in clear if abs(row["left"]) > max(4 * row["left_error"], WORKS_BELOW * abs(row["off"]))]
    if alone or abs(part) > max(4 * error, 0.1):
        worst = max(alone, key=lambda row: abs(row["left"] / row["off"])) if alone else None
        return "NOT REMOVED", text + (f" (most: {worst['setting'].name})" if worst else "")
    # The sign tells which of the camera's two readouts has the step. Each must be clean by itself.
    readouts = [group for sign in (1, -1) if (group := [row for row in clear if row["off"] * sign > 0])]
    if rows[0]["kind"] == "larger" and len(readouts) < 2:
        return "NOT CLEAR", text + ", but only one of the camera's two readouts could be judged"
    for group in readouts:
        one, its_error = _pooled(group)
        if abs(one) + 2 * its_error > WORKS_BELOW:
            names = " and ".join(row["setting"].name for row in group)
            return "NOT CLEAR", f"{text}, too uncertain to judge ({names}: {100 * one:+.0f} +- {100 * its_error:.0f} %)"
    return "REMOVED", text


def subtraction_conclusions(table: list[dict[str, Any]]) -> list[str]:
    """Does subtracting the matching dark remove the steps? One line for each kind of step."""
    lines, verdicts = [], {}
    for kind, name in KINDS.items():
        rows = [row for row in table if row["kind"] == kind]
        if not rows:
            lines.append(f"  {name}: NOT TESTED, there is no recording of it in both steps.")
            continue
        verdicts[kind], text = _left(rows)
        light = max((row["light"] for row in rows if not row["problem"]), default=0.0)
        lines.append(f"  {name}: {verdicts[kind]}, {text}" + (f" (tested with {light:.0f} ADU of light)." if light else "."))
    if not verdicts:
        return ["SUBTRACTION: NO CONCLUSION, there are not enough recordings with the lights on and off."]
    if "NOT REMOVED" in verdicts.values():
        head = "SUBTRACTION DOES NOT REMOVE EVERYTHING: part of a step changes with the light."
    elif set(verdicts.values()) == {"REMOVED"} and len(verdicts) == len(KINDS):
        head = "SUBTRACTION WORKS: a dark with the same settings removes the steps, also with the lights on."
    elif verdicts.get("larger") == "REMOVED":
        head = "SUBTRACTION WORKS for the larger step; not everything could be judged."
    else:
        head = "SUBTRACTION: NOT CLEAR."
    outer = max((row["outer_left"] for row in table if not row["problem"] and np.isfinite(row["outer_left"])),
                key=abs, default=0.0)
    if abs(outer) > 1:
        lines.append(f"  The outer rows still differ by {outer:+.1f} ADU. Light that changed its shape can do that too.")
    return [head, *lines, "  The analysis app subtracts 0.95 x the dark, so there another 5 % of every step stays."]


def light_lines(lit: list[dict[str, Any]], dark: list[dict[str, Any]]) -> tuple[list[str], str]:
    """(how bright and how steady the light was, why it rules out a conclusion or "")."""
    light = _light(lit, dark, "as now")
    if not np.isfinite(light):
        return [], ""
    if light < LIGHT_MIN_ADU / 2:
        return [f"Light: {light:.0f} ADU per pixel at 10 ms."], "the light was not on in step 1, or not off in step 2"
    drift = _light(lit, dark, "as now, repeated") / light - 1
    lines = [f"Light: {light:.0f} ADU per pixel at 10 ms"
             + (f"; it changed by {100 * drift:+.1f} % until the repetition." if np.isfinite(drift) else ".")]
    left = _level(dark, "exposure 15 ms") - _level(dark, "exposure 5 ms")  # a real dark hardly changes
    if left > 3:
        lines.append(f"Note: about {left:.0f} ADU of light still reached the camera in step 2.")
    return lines, "it was not dark enough in step 2" if np.isfinite(left) and not _dark_enough(left, light) else ""


def report_lines(lit: list[dict[str, Any]], dark: list[dict[str, Any]], table: list[dict[str, Any]]) -> list[str]:
    """Conclusions first, then the numbers behind them."""
    light, reason = light_lines(lit, dark)
    lines = ["TIMING AND SUBTRACTION CHECK", "", *light, *(
        [f"SUBTRACTION: NO CONCLUSION, {reason}. Run it again."] if reason else subtraction_conclusions(table))]
    timing = analyse(dark)
    if dark:
        lines += timing_conclusions(timing)
    if table:
        lines += ["", "What the subtraction leaves (ADU, each setting against the same light with another timing)",
                  f"{'Setting':<25}{'step at row*':>13}{'lights on':>11}{'lights off':>12}{'left':>8}{'+-':>7}"
                  f"{'outer rows on':>15}{'off':>8}{'left':>8}"]
        for row in table:
            if row["problem"]:
                lines.append(f"{row['setting'].name:<25}  {row['problem']}")
                continue
            outer = [f"{row[f'outer_{name}']:+.2f}" if np.isfinite(row[f"outer_{name}"]) else "-"
                     for name in ("on", "off", "left")]
            lines.append(f"{row['setting'].name:<25}{row['place']:>13}{row['on']:>+11.2f}{row['off']:>+12.2f}"
                         f"{row['left']:>+8.2f}{row['left_error']:>7.2f}{outer[0]:>15}{outer[1]:>8}{outer[2]:>8}")
    if dark:
        lines += ["", "Timing, lights off", f"{'Setting':<25}{'ms between images':>19}{'uneven by (ms)':>16}"
                  f"{'larger step at row*':>21}{'size (ADU)':>12}{'outer rows (ADU)':>18}"]
    for row in timing:
        jump, full = row["jump"], not row["setting"].harmonic
        lines.append(f"{row['setting'].name:<25}{row['interval_ms']:>19.3f}{row['interval_spread_ms']:>16.3f}"
                     f"{(jump[0] if jump else 'none') if full else '-':>21}{format(jump[1], '+.2f') if jump else '-':>12}"
                     f"{format(row['outer_adu'], '+.2f') if full else '-':>18}")
    return [*lines, "", "* rows from the middle of the sensor, the same above and below it"]


# --------------------------------------------------------------------------
# Report and start
# --------------------------------------------------------------------------

def _figure(columns: int, count: int, plt: Any) -> tuple[Any, Any]:
    lines = -(-count // columns)
    figure, axes = plt.subplots(lines, columns, figsize=(15, 2.7 * lines), squeeze=False)
    for axis in axes.flat[count:]:
        axis.set_visible(False)
    for axis in axes.flat[:count]:
        axis.grid(axis="y", color="#e6e6e6", lw=0.6)
        axis.spines[["top", "right"]].set_visible(False)
    return figure, axes.flat


def save(lit: list[dict[str, Any]], dark: list[dict[str, Any]], table: list[dict[str, Any]], text: str,
         folder: Path) -> Path:
    """Write report.txt, row_levels.h5 and the graphs to a new folder."""
    import h5py
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    target = folder / f"image_timing_{datetime.now():%Y%m%d_%H%M%S}"
    target.mkdir(parents=True)
    (target / "report.txt").write_text(text + "\n", encoding="utf-8")
    with h5py.File(target / "row_levels.h5", "w") as h5:
        h5.attrs["description"] = ("Level of every row (ADU) of every image, [image, row]; times in us, camera clock. "
                                   "comparison: rows from the middle, setting minus its partner.")
        for name, results in (("lights_on", lit), ("lights_off", dark)):
            for number, result in enumerate(results, 1):
                group = h5.create_group(f"{name}/{number:02d}")
                setting = result["setting"]
                group.attrs.update(name=setting.name, exposure_ms=result["exposure_ms"], delay_ms=result["delay_ms"],
                                   external=setting.external, harmonic_rows=setting.harmonic)
                group["row_levels_adu"] = result["levels"].astype(np.float32)
                group["times_us"] = result["times_us"]
        for row in table:
            for name, profile in row.get("profiles", {}).items():
                h5[f"comparison/{row['setting'].name}/{name}"] = profile
    shown = [row for row in table if not row["problem"]]
    if shown:
        figure, axes = _figure(2, len(shown), plt)
        for axis, row in zip(axes, shown):
            wide = 15 if len(row["profiles"]["on"]) > 200 else 1
            rows = np.arange(1, len(row["profiles"]["on"]) + 1)
            for name, label, color, shift in (("on", "lights on", "#f47230", 2.5), ("off", "lights off", "#8a8a86", 0),
                                              ("left", "after subtraction", "#257de0", -2.5)):
                smooth = np.convolve(np.pad(row["profiles"][name], wide // 2, mode="edge"), np.ones(wide) / wide, "valid")
                axis.plot(rows, smooth - np.median(smooth) + shift, color=color, lw=1.2, label=label)
            axis.axvline(row["place"] + 0.5, color="#666666", lw=0.8, ls=(0, (4, 3)))
            axis.set_ylim(-6, 6)
            axis.set_xlabel("rows from the middle")
            axis.set_title(f"{row['setting'].name} compared with {row['setting'].partner}", fontsize=9, loc="left")
        axes[0].set_ylabel("row level (ADU, shifted apart)")
        axes[0].legend(fontsize=8, ncols=3, frameon=False, loc="lower left")
        figure.tight_layout()
        figure.savefig(target / "subtraction.png", dpi=110)
        plt.close(figure)
    full = [result for result in dark if not result["setting"].harmonic]
    if full:
        figure, axes = _figure(3, len(full), plt)
        for axis, result, row in zip(axes, full, analyse(full)):
            level = result["levels"][1:].mean(axis=0)
            half = len(level) // 2
            axis.plot(np.arange(1, len(level) + 1), level - np.median(level[half - 200:half + 200]), color="#257de0", lw=0.7)
            axis.set_ylim(-8, 8)
            axis.set_title(f"{result['setting'].name}: {row['interval_ms']:.1f} ms, larger step {_place(row['jump'])}",
                           fontsize=9, loc="left")
        axes[0].set_ylabel("row level (ADU)")
        figure.tight_layout()
        figure.savefig(target / "row_levels.png", dpi=110)
        plt.close(figure)
    return target


def open_camera() -> Any:
    """Connect the lab's camera through the new software's driver."""
    from hhg_control.camera.drivers.pco_edge import PcoEdgeCamera

    camera = PcoEdgeCamera()
    camera.connect()
    return camera


class Stopped(Exception):
    """The user typed q."""


def both_steps(camera: Any, ask: Callable[[str], str], images: int, lit: list[dict[str, Any]],
               dark: list[dict[str, Any]]) -> None:
    """Record all settings with the lights on, ask for the lights to be switched off, and record them again.

    Fills ``lit`` and ``dark`` as it goes. Step 1 starts only with enough light, and step 2 only when it is dark.
    """
    def wait(text: str) -> None:
        if ask(text).strip():
            raise Stopped("stopped with q")

    prepare(camera, images)
    with restored(camera):
        light, too_bright = light_level(camera)
        while too_bright or light < LIGHT_MIN_ADU:
            wait("It is too bright for this check. Dim the light, then press Enter (q to stop): " if too_bright else
                 f"Too little light reaches the camera: {light:.0f} ADU in 10 ms, {LIGHT_MIN_ADU:.0f} are needed.\n"
                 "Let more room light in, then press Enter (q to stop): ")
            light, too_bright = light_level(camera)
        print(f"Step 1 of 2, lights ON ({light:.0f} ADU of light in 10 ms)")
        measure(camera, images=images, lit=True, results=lit)
        wait("\a\nSTEP 2 of 2: switch the lights OFF and keep the laser blocked, then press Enter (q to stop): ")
        while not _dark_enough(left := light_level(camera)[0], light):
            wait(f"It is not dark yet: {left:.0f} ADU of light in 10 ms, {light:.0f} in step 1.\n"
                 "Switch the lights off, then press Enter (q to stop): ")
        print("Step 2 of 2, lights OFF")
        measure(camera, images=images, settings=tuple(result["setting"] for result in lit), results=dark)


def main(ask: Callable[[str], str] = input, connect: Callable[[], Any] = open_camera, folder: Path = FOLDER,
         images: int = IMAGES) -> int:
    print("Checks the camera's row steps and whether subtracting a dark removes them. About 6 minutes.\n"
          "No motor moves and no picture is saved. Close LabVIEW and the new software, and block the laser.\n"
          "Keep the light steady: do not walk in front of the camera during step 1.\n"
          "Do not close this window while it runs. If it does get closed, switch the camera off and on.\n")
    if ask("STEP 1 of 2: switch the lights ON, then press Enter (q to leave): ").strip():
        return 1
    try:
        camera = connect()
    except Exception as exc:
        print(f"[ERROR] The camera does not open: {exc}", file=sys.stderr)
        return 1
    lit: list[dict[str, Any]] = []
    dark: list[dict[str, Any]] = []
    problems = []
    try:
        both_steps(camera, ask, images, lit, dark)
    except (Exception, KeyboardInterrupt) as exc:
        reason, first = "Ctrl+C" if isinstance(exc, KeyboardInterrupt) else str(exc) or type(exc).__name__, exc
        while first.__context__ is not None:  # restoring the settings failed as well: say what came first
            first = first.__context__
        problems.append(f"The check stopped: {reason}"
                        + (f" (after: {str(first) or type(first).__name__})" if first is not exc else ""))
    if getattr(camera, "state_unknown", False):
        problems.append("The camera may still have the check's settings. Switch it off and on before you use it.")
    try:
        camera.close()
    except Exception as exc:
        problems.append(f"The camera did not close properly; switch it off and on: {exc}")
    if lit or dark:  # also after an error: what was recorded is still worth reading
        table = subtract(lit, dark)
        text = "\n".join([*report_lines(lit, dark, table), *(f"[ERROR] {problem}" for problem in problems)])
        print("\n" + text)
        saved = save(lit, dark, table, text, folder)
        print(f"\nSaved in {saved}")
        add_single_file(saved, settings_folder=folder)
    for problem in problems:
        print(f"[ERROR] {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
