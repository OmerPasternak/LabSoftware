"""Trigger timing: did every image start on an external trigger, in both programs?

Uses the camera's own time and image counter, which the binary timestamp
writes into the first 14 pixels of every image. For each program:

* the time between images must be a whole number of trigger periods. If it is
  not, the camera ran on its own, and that fails;
* 2, 3, ... periods are one, two, ... triggers without an image. The camera is
  not expected to reach the trigger rate (rows and exposure limit it), so
  skipped triggers are counted and reported but never fail. If the image
  counter jumps there too, the image was taken and lost afterwards; "Frame
  count and order" reports that as a failure;
* the jitter (scatter of the time between images) of the new software must not
  be clearly larger than LabVIEW's.

This cannot show when the exposure opens relative to the laser pulse: the
camera's clock is not tied to the laser. That needs an oscilloscope. Times are
in µs of the camera clock (1 µs resolution), rates in Hz.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np

from hhg_control.safe_io import filesystem_path
from .software_parity import (
    DIFFERENT, FAIL, LABVIEW, NEW, NOT_CHECKED, PASS, SOFTWARE_NAMES, BlockSummary, _fmt,
)

RATE_TOLERANCE = 0.005  # the trigger may be 0.5 % off the rate the user typed
MAX_SCATTER = 0.1  # of a trigger period, around whole periods; a camera that runs on its own gives about 0.29
TOO_EVEN = 10  # images always this many periods apart (or a multiple) may as well come from a free-running camera
JITTER_ALLOWANCE_US = 2.0  # the new software's jitter may be 1.5 x LabVIEW's plus this
TRIGGERED = "external"  # part of the trigger mode the new software saves


def _groups(summaries: list[BlockSummary]) -> dict[str, list[BlockSummary]]:
    groups = {software: [s for s in summaries if s.block.software == software] for software in (LABVIEW, NEW)}
    return {software: group for software, group in groups.items() if group}


def measure_timing(intervals_us: np.ndarray, counter_steps: np.ndarray, rate_hz: float) -> dict[str, Any]:
    """Timing of consecutive images against a trigger of ``rate_hz``.

    ``periods``: trigger periods in a typical interval (1 when every trigger
    gives an image). ``skipped``: all triggers without an image; ``missed``:
    those in the ``gaps`` that are longer than a typical interval. Neither
    counts images that the counter shows were taken but not saved.
    ``extra``: images that came less than half a period after the one before.
    ``jitter_us``: standard deviation of the interval around whole periods.
    ``follows``: True if the images start on triggers, False if they do not,
    None if they come too rarely and too evenly to tell: a free-running
    camera at 10.02 ms per image also fits a 1 kHz trigger within the tolerance.
    """
    intervals = np.asarray(intervals_us, dtype=float)
    steps = np.maximum(np.asarray(counter_steps, dtype=float), 1)
    period = 1e6 / rate_hz
    median = float(np.median(intervals))
    periods = max(1, round(median / period))
    counted = np.maximum(np.rint(intervals / (median / periods)), 1) if median > 0 else np.ones(len(intervals))
    missed = np.maximum(counted - periods * steps, 0)
    residual = intervals - counted * (median / periods)
    on_rate = abs(median - periods * period) <= RATE_TOLERANCE * periods * period
    follows: bool | None = on_rate and float(np.std(residual)) <= MAX_SCATTER * period
    if follows and np.gcd.reduce(counted.astype(np.int64)) >= TOO_EVEN:
        follows = None
    return {
        "median_us": median, "min_us": float(intervals.min()), "max_us": float(intervals.max()),
        "jitter_us": float(np.std(residual)), "periods": periods,
        "follows": follows, "skipped": int(np.maximum(counted - steps, 0).sum()),
        "missed": int(missed.sum()), "gaps": int(np.count_nonzero(missed)),
        "extra": int(np.count_nonzero(intervals < 0.5 * period)),
        "duration_s": float(intervals.sum()) / 1e6, "rate_hz": 1e6 / median if median > 0 else math.nan,
    }


def trigger_checks(summaries: list[BlockSummary], rate_hz: float) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """The trigger checks and the numbers per program (``checked`` False when the images carry no camera time)."""
    period = 1e6 / rate_hz
    checks: list[dict[str, str]] = []
    timing: dict[str, Any] = {}

    def add_check(name: str, verdict: str, detail: str) -> None:
        checks.append({"check": name, "verdict": verdict, "detail": detail})

    groups = _groups(summaries)
    modes = {str(s.settings.get("trigger_mode", "")) for s in groups.get(NEW, [])}
    if NEW in groups:
        shown = ", ".join(f'"{mode}"' for mode in sorted(modes) if mode)
        if not shown or "" in modes:
            add_check("Recorded with external trigger (New software)", NOT_CHECKED, "the files do not say")
        elif all(TRIGGERED in mode.lower() for mode in modes):
            add_check("Recorded with external trigger (New software)", PASS, f"trigger mode {shown}")
        else:
            add_check("Recorded with external trigger (New software)", FAIL,
                      f"trigger mode {shown}: tick External trigger and record again")
    for software, group in groups.items():
        name = f"Follows the trigger ({SOFTWARE_NAMES[software]})"
        usable = [s for s in group if "intervals_us" in s.integrity]
        if len(usable) < len(group):
            timing[software] = {"checked": False}
            add_check(name, NOT_CHECKED, "the images carry no camera time: the camera's binary timestamp was off, "
                      "or each file holds a sum of images. Only an oscilloscope can check this program")
            continue
        # The counter steps are only used where time was lost, so joining recordings is safe.
        row = measure_timing(np.concatenate([s.integrity["intervals_us"] for s in usable]),
                             np.concatenate([s.integrity["counter_steps"] for s in usable]), rate_hz)
        timing[software] = {"checked": True, **row, "images": sum(s.native_frames for s in usable)}
        if row["follows"] is None:
            add_check(name, NOT_CHECKED, f"one image every {row['median_us'] / 1000:.2f} ms, always the same: too slow and "
                      f"even to tell a {rate_hz:g} Hz trigger from a camera that runs on its own")
        elif not row["follows"]:
            add_check(name, FAIL, f"the time between images (typically {row['median_us']:.1f} µs) is not a whole number "
                      f"of {period:.1f} µs trigger periods: the camera ran on its own, or the trigger is not "
                      f"{rate_hz:g} Hz")
        elif row["extra"]:
            add_check(name, FAIL, f"{row['extra']} image(s) came less than half a trigger period after the one before")
        else:
            detail = (f"{timing[software]['images']} images, typically {row['median_us']:.1f} µs apart "
                      f"(trigger period {period:.1f} µs), ")
            if not row["skipped"]:
                detail += "no trigger skipped"
            else:
                detail += (f"one image every {row['periods']} trigger(s), {row['rate_hz']:.0f} images per second; "
                           f"{row['skipped']} trigger(s) without an image, which is allowed")
            if row["missed"]:
                detail += (f". {row['missed']} of them in {row['gaps']} gap(s) longer than usual, longest "
                           f"{row['max_us']:.0f} µs")
            add_check(name, PASS, detail)
    if set(groups) == {LABVIEW, NEW}:
        if all(row["checked"] for row in timing.values()):
            old, new = timing[LABVIEW]["jitter_us"], timing[NEW]["jitter_us"]
            allowed = 1.5 * old + JITTER_ALLOWANCE_US
            add_check("Trigger jitter", PASS if new <= allowed else DIFFERENT,
                      f"the time between images scatters by {old:.2f} µs in LabVIEW and {new:.2f} µs in the new "
                      f"software (allowed: up to {allowed:.2f} µs)")
        else:
            add_check("Trigger jitter", NOT_CHECKED, "needs the camera time in both programs' images")
    return checks, timing


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def trigger_graph_pairs(summaries: list[BlockSummary]) -> list:
    """Time between images along the recording, and how often each time occurs, LabVIEW next to the new software."""
    from .software_parity_raw import GraphPair, _short_name  # it needs software_parity, like this module

    along = GraphPair("time between consecutive images", "image number", "time since the image before (µs)",
                      one_after_the_other=True)
    often = GraphPair("how often each time occurs", "time since the image before (µs)", "images", log=True, steps=True,
                      points=True)
    groups = {software: [s for s in group if "intervals_us" in s.integrity]
              for software, group in _groups(summaries).items()}
    everything = [s.integrity["intervals_us"] for group in groups.values() for s in group]
    if not everything:
        return []
    values = np.concatenate(everything)
    low, high = math.floor(values.min()), math.ceil(values.max())
    width = max(1, math.ceil((high - low + 1) / 400))  # whole µs, the resolution of the camera clock
    edges = np.arange(low - 0.5, high + width + 0.5, width)
    for software, group in groups.items():
        start = 2
        for s in group:
            intervals = s.integrity["intervals_us"]
            along.add(software, np.arange(start, start + len(intervals)), intervals, _short_name(s))
            start += len(intervals) + 1
        if group:
            counts = np.histogram(np.concatenate([s.integrity["intervals_us"] for s in group]), edges)[0].astype(float)
            often.add(software, (edges[:-1] + edges[1:]) / 2, np.where(counts > 0, counts, np.nan), "")
    return [pair for pair in (along, often) if pair.curves]


def write_trigger_figure(summaries: list[BlockSummary], folder: Path) -> list[str]:
    """Write the timing graphs as one PNG; return its name (nothing when no image carries a time)."""
    from .software_parity_raw import draw_graph_pairs

    pairs = trigger_graph_pairs(summaries)
    if not pairs:
        return []
    folder.mkdir(parents=True, exist_ok=True)
    draw_graph_pairs(pairs).savefig(filesystem_path(folder / "raw_graphs_trigger.png"), dpi=120)
    return ["raw_graphs_trigger.png"]


def trigger_lines(timing: dict[str, Any], rate_hz: float, figures: list[str]) -> list[str]:
    """The trigger section of the report, as Markdown lines."""
    lines = ["## Trigger timing", "",
             f"From the camera's own clock in every image, against a {rate_hz:g} Hz trigger "
             f"({1e6 / rate_hz:.1f} µs). It shows whether the images follow the trigger, not when the exposure opens "
             "relative to the laser pulse. The camera may skip triggers: that is counted, not failed.", "",
             "| | LabVIEW | New software |", "| --- | --- | --- |"]
    rows = [("Images", "images", 6), ("Typical time between images (µs)", "median_us", 6),
            ("Shortest (µs)", "min_us", 6), ("Longest (µs)", "max_us", 6), ("Images per second", "rate_hz", 6),
            ("Jitter (µs)", "jitter_us", 3), ("Triggers without an image", "skipped", 6),
            ("of these, in gaps longer than usual", "missed", 6)]
    for label, key, digits in rows:
        cells = []
        for software in (LABVIEW, NEW):
            row = timing.get(software, {})
            cells.append(_fmt(row[key], digits) if row.get("checked") else "not known" if row else "-")
        lines.append(f"| {label} | " + " | ".join(cells) + " |")
    return lines + [""] + [f"![{name}](figures/{name})" for name in figures] + [""]
