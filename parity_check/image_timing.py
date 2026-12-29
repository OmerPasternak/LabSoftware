"""Why do whole rows jump at full sensor, and which pause between images prevents it?

In the full-sensor darks of 27.12.26 the new software's images had a jump of
about 1 ADU, 389 rows above and below the middle of the sensor. LabVIEW's had
none. The new software lets the camera run without a pause between images;
LabVIEW starts each image itself, so there is always a pause.

This test records short full-sensor darks with the new software's own camera
driver and changes only the camera's timing:

* the exposure (5, 10, 15 ms): if the exposure causes the jump, it moves to other rows;
* a delay before each exposure: at some length the camera gets its pause, and the jump disappears;
* the external trigger, if pulses arrive.

It moves no motor. The pictures are only measured: nothing is corrected, and
they are not saved. The report keeps the level of every row of every image.
Block the laser and keep the room dark. It takes about 3 minutes. Close LabVIEW and
the new software first, then double-click ``image_timing_test.bat``. Do not close
its window while it runs: the camera would keep the test's settings.
"""

from __future__ import annotations

import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np

FOLDER = Path(__file__).resolve().parent
sys.path[:0] = [str(FOLDER.parent / "src")]  # this checkout's hhg_control
IMAGES = 200  # per setting: about 2.2 GB in memory at full sensor
JUMP_WINDOW = 15  # rows averaged on each side of a possible jump
BEND_WINDOW = 121  # the level also bends slowly towards the outer rows; that is not a jump
JUMP_LIMIT = 6.0  # times the scatter of the same step elsewhere
SMALLEST_JUMP_ADU = 0.4
SAME_PLACE_ROWS = 12  # two jumps this close together are the same jump
DARK_RISE_ADU = 3.0  # a real dark hardly changes between 5 and 15 ms; light makes it rise


@dataclass(frozen=True)
class Setting:
    """One recording: exposure and delay in ms; ``external`` waits for the trigger input."""

    name: str
    exposure_ms: float = 10.0
    delay_ms: float = 0.0
    external: bool = False


SETTINGS = (
    Setting("as now"),
    Setting("exposure 5 ms", exposure_ms=5),
    Setting("exposure 15 ms", exposure_ms=15),
    Setting("delay 1 ms", delay_ms=1),
    Setting("delay 2 ms", delay_ms=2),
    Setting("delay 5 ms", delay_ms=5),
    Setting("delay 9 ms", delay_ms=9),
    Setting("delay 12 ms", delay_ms=12),
    Setting("delay 19 ms", delay_ms=19),
    Setting("as now, repeated"),
    Setting("external trigger", external=True),
)


def row_levels(image: np.ndarray) -> np.ndarray:
    """Dark level of each row in ADU, from every 4th column, without hot pixels. The image is only read."""
    sample = image[:, 20::4].astype(np.float32)
    middle = np.median(sample, axis=1, keepdims=True)
    used = np.abs(sample - middle) <= 25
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


def record(camera: Any, setting: Setting, images: int) -> dict[str, Any]:
    """Record one setting; row levels [image, row] in ADU and the camera's own time of each image in µs."""
    from hhg_control.camera.drivers.base_camera import TriggerMode
    from hhg_control.camera.drivers.pco_timestamp import decode_bcd_timestamp

    mode = TriggerMode.EXTERNAL_EXPOSURE_START if setting.external else TriggerMode.AUTO_SEQUENCE
    if camera.get_trigger_mode() != mode:
        camera.set_trigger_mode(mode)
    camera.set_exposure_time(setting.exposure_ms / 1000)
    camera.set_delay_time(setting.delay_ms / 1000)
    # Keep the pictures until the camera has stopped, so that measuring them cannot slow it down.
    with closing(camera.iter_frames(images, batch_size=4)) as frames:  # also stops the camera on Ctrl+C
        pictures = [batch for batch, _metadata in frames]
    levels = np.array([row_levels(image) for batch in pictures for image in batch])
    stamps = [decode_bcd_timestamp(image[0, :14]) for batch in pictures for image in batch]
    times = np.array([np.nan if stamp is None else stamp[1] for stamp in stamps], dtype=float)
    return {"setting": setting, "levels": levels, "times_us": times,
            "exposure_ms": camera.get_exposure_time() * 1000, "delay_ms": camera.get_delay_time() * 1000}


def measure(camera: Any, *, images: int = IMAGES, settings: tuple[Setting, ...] = SETTINGS,
            say: Callable[[str], None] = print, results: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Record every setting on a connected camera in Global Shutter, full sensor.

    Restores the delay and the trigger mode, also after an error. ``results`` is
    filled as the recordings finish, so an error keeps the ones already made.
    """
    from hhg_control.camera.drivers.base_camera import ReadoutMode
    from hhg_control.safe_io import available_physical_memory_bytes

    results = [] if results is None else results
    sensor = camera.get_sensor_info()
    needed = images * sensor["width"] * sensor["height"] * 2 + 2 ** 30
    free = available_physical_memory_bytes()
    if free < needed:
        raise MemoryError(f"it needs {needed / 2 ** 30:.1f} GB of free memory and only {free / 2 ** 30:.1f} GB is free. "
                          "Close a large program and start it again.")
    if camera.get_readout_mode() != ReadoutMode.GLOBAL_SHUTTER:
        camera.set_exposure_time(0.01)
        camera.set_readout_mode(ReadoutMode.GLOBAL_SHUTTER)
    camera.set_roi((0, 0, sensor["width"], sensor["height"]))
    original_delay, original_trigger = camera.get_delay_time(), camera.get_trigger_mode()
    try:
        for number, setting in enumerate(settings, 1):
            say(f"{number} of {len(settings)}: {setting.name} ({images} images)...")
            try:
                results.append(record(camera, setting, images))
            except Exception as exc:
                if not setting.external or getattr(camera, "state_unknown", False):
                    raise
                say(f"   skipped, no pictures with the external trigger: {exc}")  # it is the last setting
    finally:
        if not getattr(camera, "state_unknown", False):
            try:
                camera.set_delay_time(original_delay)
            finally:
                camera.set_trigger_mode(original_trigger)
    return results


def analyse(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Image interval, jump and outer rows of every setting.

    The first image is left out here, because it follows a longer pause. Every
    setting is judged by itself: a comparison would hide a jump that both have.
    """
    table = []
    for result in results:
        profile = from_middle(result["levels"][1:].mean(axis=0))
        middle = profile[20:200].mean()
        intervals = np.diff(result["times_us"]) / 1000
        intervals = intervals[np.isfinite(intervals)]  # an image without a readable time has no interval
        known = 2 * intervals.size >= len(result["times_us"]) - 1 > 0
        table.append({
            "setting": result["setting"], "exposure_ms": result["exposure_ms"], "delay_ms": result["delay_ms"],
            "interval_ms": float(np.median(intervals)) if known else float("nan"),
            "interval_spread_ms": float(np.ptp(intervals)) if known else float("nan"),
            "jump": find_jump(profile),
            "level_adu": float(middle),  # the rows whose level depends least on the timing
            "outer_adu": float(profile[-60:-10].mean() - middle),
        })
    return table


def line_time_ms(table: list[dict[str, Any]], rows: int) -> float:
    """Time to read one row, from the running speed without a pause: two readouts of half the rows each."""
    free = [row["interval_ms"] for row in table if not row["setting"].delay_ms and not row["setting"].external
            and row["setting"].exposure_ms <= 10  # shorter than one readout, so it adds no time
            and np.isfinite(row["interval_ms"])]
    return min(free) / rows if free else float("nan")


def _place(jump: tuple[int, float] | None) -> str:
    return "none" if jump is None else f"{jump[0]} rows from the middle"


def _same_place(first: tuple[int, float] | None, second: tuple[int, float] | None) -> bool:
    return first is not None and second is not None and abs(first[0] - second[0]) <= SAME_PLACE_ROWS


def conclusions(table: list[dict[str, Any]], rows: int) -> list[str]:
    """What the recordings say, in plain sentences.

    A cause or a delay is named only if the pictures were dark and today's
    settings show the same jump at the start and at the end. Otherwise a jump
    that comes and goes by itself would look like one that a delay removed.
    """
    by_name = {row["setting"].name: row for row in table}
    now, again = by_name.get("as now"), by_name.get("as now, repeated")
    if now is None or again is None:
        return ["NO CONCLUSION: the test did not get as far as repeating today's settings. Run it again."]
    short, long = by_name.get("exposure 5 ms"), by_name.get("exposure 15 ms")
    if short and long and long["level_adu"] - short["level_adu"] > DARK_RISE_ADU:
        return [f"NO CONCLUSION: light reached the camera. The level rises by {long['level_adu'] - short['level_adu']:.0f} "
                "ADU from 5 to 15 ms, and a dark does not. Block the light and run it again."]
    if now["jump"] is None and again["jump"] is None:
        return ["NO CONCLUSION: today's settings showed no jump, so its cause cannot be tested today."]
    if not _same_place(now["jump"], again["jump"]):
        return ["NO CONCLUSION: today's settings gave different results at the start and at the end "
                f"({_place(now['jump'])}; {_place(again['jump'])}). The jump changes by itself. Run it again."]
    where = now["jump"][0]
    lines = [f"Without a pause: a jump of {abs(now['jump'][1]):.2f} ADU, {where} rows from the middle "
             f"(repeated at the end: {again['jump'][0]})."]
    return [*lines, *_cause(table, now, rows), *_delay(table, now), *_external(by_name.get("external trigger"))]


def _cause(table: list[dict[str, Any]], now: dict[str, Any], rows: int) -> list[str]:
    """Does the jump move with the exposure, as it must if the exposure causes it?"""
    others = [row for row in table if not row["setting"].delay_ms and not row["setting"].external
              and row["setting"].exposure_ms != now["setting"].exposure_ms]
    if not others:
        return []
    where, per_row = now["jump"][0], line_time_ms(table, rows)
    lines = ["Jump at other exposures: "
             + ", ".join(f"{row['setting'].exposure_ms:g} ms: {_place(row['jump'])}" for row in others) + "."]

    def fits(direction: int) -> bool:
        return all(row["jump"] is not None and abs(row["jump"][0] - where - direction
                   * (row["setting"].exposure_ms - now["setting"].exposure_ms) / per_row) <= SAME_PLACE_ROWS
                   for row in others)

    if all(_same_place(row["jump"], now["jump"]) for row in others):
        lines.append("CAUSE: not the exposure. The jump stays in the same rows.")
    elif not np.isfinite(per_row):
        lines.append("CAUSE NOT CLEAR: the jump changes with the exposure, but the images carry no readable time.")
    elif fits(-1) or fits(1):
        lines.append("CAUSE CONFIRMED: the jump moves with the exposure exactly as the timing predicts. "
                     "The exposure runs while the camera is still reading.")
    else:
        lines.append("CAUSE NOT CLEAR: the jump changes with the exposure, but not as the timing predicts.")
    return lines


def _delay(table: list[dict[str, Any]], now: dict[str, Any]) -> list[str]:
    """The shortest delay from which on every longer one is without a jump too; one alone could be chance."""
    delays = sorted((row for row in table if row["setting"].delay_ms), key=lambda row: row["setting"].delay_ms)
    if not delays:
        return []
    with_jump = [number for number, row in enumerate(delays) if row["jump"] is not None]
    clean = delays[with_jump[-1] + 1:] if with_jump else delays
    if not clean:
        if len(with_jump) == len(delays):
            return ["None of the delays removed the jump."]
        return ["DELAY NOT CLEAR: the jump is gone at some delays, but it is back at the longest one."]
    if len(clean) < 2:
        return [f"DELAY NOT CLEAR: only the longest one, {clean[0]['setting'].delay_ms:g} ms, is without a jump, "
                "and one recording alone could be chance."]
    best = clean[0]
    cost = best["interval_ms"] / now["interval_ms"] - 1
    slower = f", {100 * cost:.1f} % slower than now" if np.isfinite(cost) else ""
    return [f"SHORTEST DELAY WITHOUT A JUMP: {best['setting'].delay_ms:g} ms ({_speed(best)}{slower}). "
            "All longer delays are without a jump too."]


def _speed(row: dict[str, Any]) -> str:
    return f"{row['interval_ms']:.2f} ms between images" if np.isfinite(row["interval_ms"]) else "time between images unknown"


def _external(row: dict[str, Any] | None) -> list[str]:
    return [] if row is None else [f"External trigger: {_speed(row)}, jump: {_place(row['jump'])}."]


def report_lines(table: list[dict[str, Any]], rows: int) -> list[str]:
    """The table and the conclusions as text."""
    lines = [f"{'Setting':<18}{'ms between images':>19}{'uneven by (ms)':>16}{'jump (rows from middle)':>25}"
             f"{'jump (ADU)':>12}{'outer rows (ADU)':>18}"]
    for row in table:
        jump = row["jump"]
        lines.append(f"{row['setting'].name:<18}{row['interval_ms']:>19.3f}{row['interval_spread_ms']:>16.3f}"
                     f"{'none' if jump is None else jump[0]:>25}{'' if jump is None else format(jump[1], '+.2f'):>12}"
                     f"{row['outer_adu']:>+18.2f}")
    return [*lines, "", *conclusions(table, rows)]


def save(results: list[dict[str, Any]], table: list[dict[str, Any]], text: str, folder: Path) -> Path:
    """Write report.txt, row_levels.png and row_levels.h5 to a new folder."""
    import h5py
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    target = folder / f"image_timing_{datetime.now():%Y%m%d_%H%M%S}"
    target.mkdir(parents=True)
    (target / "report.txt").write_text(text + "\n", encoding="utf-8")
    with h5py.File(target / "row_levels.h5", "w") as h5:
        h5.attrs["description"] = "Dark level of every row (ADU) of every image, [image, row]; times in us, camera clock."
        for number, result in enumerate(results, 1):
            group = h5.create_group(f"{number:02d}")
            group.attrs.update(name=result["setting"].name, exposure_ms=result["exposure_ms"],
                               delay_ms=result["delay_ms"], external=result["setting"].external)
            group["row_levels_adu"] = result["levels"].astype(np.float32)
            group["times_us"] = result["times_us"]
    columns = 3
    figure, axes = plt.subplots(-(-len(results) // columns), columns, figsize=(15, 2.6 * -(-len(results) // columns)),
                                sharex=True, sharey=True, squeeze=False)
    for axis in axes.flat[len(results):]:
        axis.set_visible(False)
    for axis, result, row in zip(axes.flat, results, table):
        level = result["levels"][1:].mean(axis=0)
        half = len(level) // 2
        axis.plot(np.arange(1, len(level) + 1), level - np.median(level[half - 200:half + 200]), color="#257de0", lw=0.7)
        axis.set_ylim(-8, 8)
        axis.grid(axis="y", color="#e6e6e6", lw=0.6)
        jump = "no jump" if row["jump"] is None else f"jump {row['jump'][0]} rows from the middle"
        axis.set_title(f"{result['setting'].name}: {row['interval_ms']:.1f} ms, {jump}", fontsize=9, loc="left")
    for axis in axes[:, 0]:
        axis.set_ylabel("row level (ADU)")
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


def main(ask: Callable[[str], str] = input, connect: Callable[[], Any] = open_camera, folder: Path = FOLDER,
         images: int = IMAGES) -> int:
    print("Tests the camera's timing with short full-sensor darks. No motor moves and no picture is saved.\n"
          "Close LabVIEW and the new software. Block the laser and turn the lights off.\n"
          "Do not close this window while it runs. If it does get closed, switch the camera off and on.\n")
    if ask("Press Enter to start, or type q to leave: ").strip():
        return 1
    try:
        camera = connect()
    except Exception as exc:
        print(f"[ERROR] The camera does not open: {exc}", file=sys.stderr)
        return 1
    results: list[dict[str, Any]] = []
    problems = []
    rows = 0
    try:
        rows = camera.get_sensor_info()["height"]
        measure(camera, images=images, results=results)
    except (Exception, KeyboardInterrupt) as exc:
        first = exc.__context__  # set if restoring the settings failed as well
        problems.append(f"The test stopped: {exc or type(exc).__name__}" + (f" (after: {first})" if first else ""))
    if getattr(camera, "state_unknown", False):
        problems.append("The camera may still have the test's settings. Switch it off and on before you use it.")
    try:
        camera.close()
    except Exception as exc:
        problems.append(f"The camera did not close properly; switch it off and on: {exc}")
    if results:  # also after an error: what was recorded is still worth reading
        table = analyse(results)
        text = "\n".join([*report_lines(table, rows), *(f"[ERROR] {problem}" for problem in problems)])
        print("\n" + text)
        print(f"\nSaved in {save(results, table, text, folder)}")
    for problem in problems:
        print(f"[ERROR] {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
