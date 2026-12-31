"""The raw look of the parity report: pictures, curves and numbers to check by eye.

Nothing here is dark-subtracted, normalized, smoothed, aligned or fitted. The
only arithmetic is adding pixels up and averaging images, on copies. The
section comes first in the report, before any verdict that needs statistics:

* a table of simple numbers per program (average, darkest and brightest pixel,
  pixel noise, total counts, brightest column and row, frame rate);
* the first image as saved and the average image of each program on the same
  grey scale;
* every 1D graph as a pair, LabVIEW on the left and the new software on the
  right with the same axes: one row of the first image, the counts summed over
  all rows, the total counts of every single image, and the histogram of all
  pixel values;
* a few pixel values with the MATLAB lines that read them from the files.

``raw_look.h5`` holds the arrays behind the pictures, for MATLAB.

Row 0 holds the camera timestamp, so sums, averages and extremes leave it out;
the pictures of the first image show it as saved. Pixel positions in the
tables count from 1 and are given as (x, y), as MATLAB indexes the arrays it
reads from both file formats. If the programs saved different parts of the
sensor, only the pixels both have are shown, without the rows of LabVIEW's time
text (``Block.crop``), and positions count from the first of those; the MATLAB lines give the position in the file.
Units: ADU (camera counts), pixels.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import h5py
import numpy as np

from hhg_control.safe_io import filesystem_path
from .software_parity import DARK, HHG, LABVIEW, NEW, SOFTWARE_COLORS, SOFTWARE_NAMES, BlockSummary

KIND_NAMES = {DARK: "Dark", HHG: "HHG"}


def _picture(image: np.ndarray) -> np.ndarray:
    """The image without row 0 (camera timestamp), if it has more than one row."""
    return image[1:] if image.shape[0] > 1 else image


def _groups(summaries: list[BlockSummary], kind: str) -> dict[str, list[BlockSummary]]:
    """The recordings of one kind per program, leaving out programs without any."""
    groups = {software: [s for s in summaries if s.block.kind == kind and s.block.software == software]
              for software in (LABVIEW, NEW)}
    return {software: group for software, group in groups.items() if group}


def _short_name(summary: BlockSummary) -> str:
    path = summary.block.path
    return path.name if path.is_dir() else path.stem


def _name(summary: BlockSummary) -> str:
    """Program and recording, e.g. "LabVIEW: hhg_1"."""
    return f"{SOFTWARE_NAMES[summary.block.software]}: {_short_name(summary)}"


def counts_per_image(summary: BlockSummary) -> np.ndarray:
    """Total counts (ADU) of every image, summed over the spectra rows and all columns."""
    return summary.spectra.sum(axis=1, dtype=np.float64)


# --------------------------------------------------------------------------
# Tables
# --------------------------------------------------------------------------

def _frame_rate(summary: BlockSummary) -> float:
    interval = summary.integrity.get("interval_median_us")
    return 1e6 / interval if interval else math.nan


def _noise(summary: BlockSummary) -> float:
    if summary.variance_image is None:
        return math.nan
    return float(np.median(np.sqrt(_picture(summary.variance_image))))


def _brightness_scatter(summary: BlockSummary) -> float:
    counts = counts_per_image(summary)
    return float(100 * counts.std(ddof=1) / counts.mean()) if len(counts) > 1 and counts.mean() else math.nan


def _saturated(summary: BlockSummary) -> float:
    return math.nan if summary.saturated_fraction is None else 100 * summary.saturated_fraction


# (label, value of one recording, how repeats combine, HHG only)
_QUANTITIES: list[tuple[str, Callable[[BlockSummary], float], Callable, bool]] = [
    ("Average pixel (ADU)", lambda s: float(_picture(s.mean_image).mean()), np.mean, False),
    ("Darkest pixel (ADU)", lambda s: s.min_value, np.min, False),
    ("Brightest pixel (ADU)", lambda s: s.max_value, np.max, False),
    ("Pixel noise, image to image (ADU)", _noise, np.mean, False),
    ("Total counts per image (ADU)", lambda s: float(counts_per_image(s).mean()), np.mean, False),
    ("Brightness scatter, image to image (%)", _brightness_scatter, np.mean, True),
    ("Brightest column x (px)", lambda s: float(_picture(s.mean_image).sum(axis=0).argmax() + 1), np.mean, True),
    ("Brightest row y (px)",
     lambda s: float(_picture(s.mean_image).sum(axis=1).argmax() + 1 + (s.image_shape[0] > 1)), np.mean, True),
    ("Saturated pixels (%)", _saturated, np.mean, True),
    ("Frame rate (images/s)", _frame_rate, np.mean, False),
]


def _show(value: float) -> str:
    if not math.isfinite(value):
        return "-"
    if value == 0 or abs(value) >= 1000:
        return f"{value:,.0f}"
    return f"{value:.4g}"


def glance_rows(summaries: list[BlockSummary], kind: str) -> list[dict[str, Any]]:
    """The simple numbers of one kind (dark or HHG), one row per quantity."""
    groups = _groups(summaries, kind)
    rows = []
    for label, measure, combine, hhg_only in _QUANTITIES:
        if hhg_only and kind != HHG:
            continue
        row: dict[str, Any] = {"quantity": label}
        for software in (LABVIEW, NEW):
            values = [measure(s) for s in groups.get(software, [])]
            finite = [value for value in values if math.isfinite(value)]
            row[software] = float(combine(finite)) if finite else math.nan
        row["difference"] = row[NEW] - row[LABVIEW]
        rows.append(row)
    return rows


def _glance_lines(summaries: list[BlockSummary], kind: str) -> list[str]:
    groups = _groups(summaries, kind)
    if not groups:
        return []

    def recorded(software: str) -> str:
        group = groups.get(software)
        if not group:
            return "-"
        sizes = sorted({f"{s.saved_shape[1]} x {s.saved_shape[0]}" for s in group})
        return f"{' + '.join(str(s.images) for s in group)} images, {', '.join(sizes)} px"

    lines = [f"### {KIND_NAMES[kind]}", "",
             "| | LabVIEW | New software | New - LabVIEW |", "| --- | --- | --- | --- |",
             f"| Recorded | {recorded(LABVIEW)} | {recorded(NEW)} | |"]
    for row in glance_rows(summaries, kind):
        if not (math.isfinite(row[LABVIEW]) or math.isfinite(row[NEW])):
            continue
        difference = _show(row["difference"])
        if math.isfinite(row["difference"]) and row[LABVIEW] and "px" not in row["quantity"] \
                and "%" not in row["quantity"]:
            difference += f" ({100 * row['difference'] / abs(row[LABVIEW]):+.2f} %)"
        lines.append(f"| {row['quantity']} | {_show(row[LABVIEW])} | {_show(row[NEW])} | {difference} |")
    return lines + [""]


def _check_positions(summaries: list[BlockSummary], kind: str) -> list[tuple[int, int]]:
    """Three pixels (row, column; from 0): centre, brightest on average, last."""
    first = next(iter(_groups(summaries, kind).values()))[0]
    height, width = first.image_shape
    picture = _picture(first.mean_image)
    y, x = np.unravel_index(int(np.argmax(picture)), picture.shape)
    return [(height // 2, width // 2), (int(y) + (height - picture.shape[0]), int(x)), (height - 1, width - 1)]


def _hand_check_lines(summaries: list[BlockSummary]) -> list[str]:
    """Pixel values of the first saved image and the MATLAB lines that read them."""
    lines = ["## Check it yourself in MATLAB", "",
             "Pixel values of the first image in the file, exactly as saved. (x, y) counts from 1.", "",
             "| Recording | Centre pixel | Brightest pixel | Last pixel |", "| --- | --- | --- | --- |"]
    commands: list[str] = []
    for kind in (DARK, HHG):
        groups = _groups(summaries, kind)
        if not groups:
            continue
        positions = _check_positions(summaries, kind)
        for software, group in groups.items():
            s = group[0]
            top, left = s.block.origin  # the same camera pixel sits elsewhere in a file that holds more of them
            cells = []
            for y, x in positions:
                inside = y < s.image_shape[0] and x < s.image_shape[1]
                y, x = y + top, x + left
                cells.append(f"{int(s.first_frame[y, x])} at ({x + 1}, {y + 1})" if inside else "-")
            lines.append(f"| {_name(s)} | " + " | ".join(cells) + " |")
            y, x = positions[1][0] + top, positions[1][1] + left
            height, width = s.saved_shape
            path = s.files[0].replace("'", "''")
            if software == NEW:
                commands.append(f"h5read('{path}', '/images', [{x + 1} {y + 1} 1], [1 1 1])")
            else:
                commands.append(f"f = fopen('{path}', 'r', 'b'); im = fread(f, [{width} {height}], 'uint32'); "
                                f"fclose(f); im({x + 1}, {y + 1})")
    return lines + ["", "The brightest pixel of each, read straight from the files:", "", "```matlab",
                    *commands, "```", "",
                    "`raw_look.h5` holds the arrays behind the pictures above, per recording: `first_image`, "
                    "`average_image`, `counts_by_column`, `counts_per_image`.", ""]


# --------------------------------------------------------------------------
# Pictures
# --------------------------------------------------------------------------

def _limits(images: list[np.ndarray]) -> tuple[float, float]:
    """One grey scale for all images: 0.5 to 99.8 % of their values, so hot pixels do not blank them."""
    ranges = [np.percentile(_picture(image), [0.5, 99.8]) for image in images]
    low, high = min(r[0] for r in ranges), max(r[1] for r in ranges)
    return float(low), float(high) if high > low else float(low) + 1.0


def _style(axis) -> None:
    axis.spines[["top", "right"]].set_visible(False)
    axis.grid(True, color="0.92", lw=0.8)
    axis.set_axisbelow(True)


@dataclass
class GraphPair:
    """One 1D graph, drawn once per program next to each other with the same axes."""

    title: str
    x_label: str
    y_label: str
    curves: dict[str, list[tuple[np.ndarray, np.ndarray, str]]] = field(default_factory=dict)  # program -> x, y, name
    log: bool = False
    log_x: bool = False
    steps: bool = False
    points: bool = False  # mark every value (few points, e.g. motor positions)
    one_after_the_other: bool = False  # repeats follow each other along x
    fits: bool = False  # curves named "fit ..." are drawn as grey lines, the data as points

    def add(self, software: str, x: np.ndarray, y: np.ndarray, name: str) -> None:
        self.curves.setdefault(software, []).append((np.asarray(x, dtype=float), np.asarray(y, dtype=float), name))


def _range(curves: list[tuple[np.ndarray, np.ndarray, str]], axis: int, log: bool = False) -> tuple[float, float]:
    values = np.concatenate([curve[axis] for curve in curves])
    values = values[np.isfinite(values) & ((values > 0) | (not log))]
    return (float(values.min()), float(values.max())) if len(values) else (0.0, 1.0)


def _padded(low: float, high: float, log: bool) -> tuple[float, float]:
    if log:
        return low / 1.6, high * 1.6
    margin = 0.05 * (high - low) or max(abs(high) * 0.05, 1.0)
    return low - margin, high + margin


def draw_graph_pairs(pairs: list[GraphPair]):
    """All 1D graphs of a report in one figure: one row per graph, one column per program.

    Both panels of a row have the same axes, so shapes and heights compare at
    a glance. Only when one program's values are more than 3 times the other's
    (LabVIEW images that are sums, for example) does each get its own height,
    and the titles say so.
    """
    from matplotlib.figure import Figure  # no pyplot: works without a display

    programs = [software for software in (LABVIEW, NEW) if any(software in pair.curves for pair in pairs)]
    figure = Figure(figsize=(14, 2.75 * len(pairs)), constrained_layout=True)
    axes = figure.subplots(len(pairs), len(programs), squeeze=False)
    for row, pair in zip(axes, pairs):
        spans = {software: _range(curves, 1, pair.log) for software, curves in pair.curves.items()}
        peaks = [abs(span[1]) for span in spans.values()]
        shared = max(peaks) <= 3 * max(min(peaks), 1e-12)
        everything = [curve for curves in pair.curves.values() for curve in curves]
        for axis, software in zip(row, programs):
            curves = pair.curves.get(software, [])
            axis.set_title(f"{SOFTWARE_NAMES[software]}: {pair.title}" + ("" if shared else " (own height scale)"),
                           fontsize=10, loc="left", pad=14 if pair.one_after_the_other and len(curves) > 1 else 6)
            _style(axis)
            if not curves:
                axis.text(0.5, 0.5, "no data", transform=axis.transAxes, ha="center", va="center", color="0.5")
                continue
            for number, (x, y, name) in enumerate(curves):
                look = {"color": SOFTWARE_COLORS[software], "lw": 1.1, "label": name}
                if pair.points:
                    look.update(marker="o", ms=3)
                if pair.fits and name.startswith("fit"):
                    look.update(color="0.35", marker=None, ls="-" if number < 2 else "--")
                elif pair.fits:
                    look.update(marker="o" if number < 2 else "x", ms=4, ls="none")
                elif not pair.one_after_the_other:
                    look["ls"] = ("-", "--", ":", "-.")[number % 4]
                if pair.steps:
                    axis.step(x, y, where="mid", **look)
                    if not pair.points:  # a value with empty neighbours is too narrow to see as a step
                        filled = np.pad(np.isfinite(y), 1)
                        alone = filled[1:-1] & ~filled[:-2] & ~filled[2:]
                        axis.scatter(x[alone], y[alone], s=5, color=look["color"], clip_on=False)
                else:
                    axis.plot(x, y, **look)
                if pair.one_after_the_other and len(curves) > 1:
                    axis.text(float(np.mean(x)), 1.0, name, transform=axis.get_xaxis_transform(), ha="center",
                              va="bottom", fontsize=8)
            if pair.log:
                axis.set_yscale("log")
            span = _range(everything, 1, pair.log) if shared else spans[software]
            axis.set_ylim(*_padded(*span, pair.log))
            low, high = _range(everything, 0)
            margin = 0.01 * (high - low) if pair.points or pair.fits else 0.0
            if pair.log_x:
                axis.set_xscale("log")
            axis.set_xlim(low - margin, high + margin)
            axis.set_xlabel(pair.x_label + (", logarithmic" if pair.log_x else ""))
            axis.set_ylabel(pair.y_label)
            if len(curves) > 1 and not pair.one_after_the_other:
                axis.legend(frameon=False, fontsize=8, ncols=len(curves), loc="lower right",
                            bbox_to_anchor=(1.0, 1.0), borderaxespad=0.1, handlelength=1.6, columnspacing=1.0)
    return figure


def draw_images(firsts: list[BlockSummary], title: str,
                columns: tuple[str, str] = ("first image", "average of all images")):
    """``first_image`` and ``mean_image`` of each program (rows), one grey scale per column.

    When one program's values are more than 3 times the other's, each image
    gets its own scale, and the titles say so.
    """
    from matplotlib.figure import Figure

    figure = Figure(figsize=(14, 3.1 * len(firsts)), constrained_layout=True)
    axes = figure.subplots(len(firsts), 2, squeeze=False)
    for column, (what, pick) in enumerate(zip(columns, (lambda s: s.first_image, lambda s: s.mean_image))):
        scales = [_limits([pick(s)]) for s in firsts]
        shared = max(high for _, high in scales) <= 3 * max(min(high for _, high in scales), 1e-12)
        if shared:
            scales = [_limits([pick(s) for s in firsts])] * len(firsts)
        for axis, s, (low, high) in zip(axes[:, column], firsts, scales):
            height, width = s.image_shape
            shown = axis.imshow(pick(s), cmap="gray", vmin=low, vmax=high, aspect="auto",
                                interpolation="nearest", extent=(0.5, width + 0.5, height + 0.5, 0.5))
            axis.set_title(f"{_name(s)}, {what}" + ("" if shared else " (own grey scale)"), fontsize=10)
            axis.set_xlabel("x (px)")
            axis.set_ylabel("y (px)")
            figure.colorbar(shown, ax=axis, label="ADU")
    figure.suptitle(f"{title}: raw images (brightest 0.2 % shown white)", fontsize=11)
    return figure


def _histogram(group: list[BlockSummary]) -> tuple[np.ndarray, np.ndarray] | None:
    """Every pixel value (ADU), darkest to brightest, and how many pixels per image have it."""
    group = [s for s in group if s.histogram is not None and s.native_frames]
    if not group:
        return None
    counts = np.zeros(max(len(s.histogram) for s in group))
    for s in group:
        counts[:len(s.histogram)] += s.histogram
    counts /= sum(s.native_frames for s in group)
    used = np.flatnonzero(counts)
    values = np.arange(int(used[0]), int(used[-1]) + 1)
    return values, np.where(counts[values] > 0, counts[values], np.nan)


def graph_pairs(summaries: list[BlockSummary], kind: str) -> list[GraphPair]:
    """The raw 1D graphs of one kind (dark or HHG)."""
    groups = _groups(summaries, kind)
    firsts = [group[0] for group in groups.values()]
    row = _check_positions(summaries, kind)[1 if kind == HHG else 0][0]
    rows = firsts[0].rows
    line = GraphPair(f"row y = {row + 1} of the first image", "x (px)", "pixel value (ADU)")
    columns = GraphPair(f"rows {rows[0] + 1} to {rows[1]} summed, average image", "x (px)", "counts per column (ADU)")
    every = GraphPair("total counts of every image", "image number", "total counts (ADU)", one_after_the_other=True)
    histogram = GraphPair("how often each pixel value occurs, up to the brightest", "pixel value (ADU)",
                          "pixels per image", log=True, steps=True)
    for software, group in groups.items():
        start = 1
        for s in group:
            x = np.arange(1, s.image_shape[1] + 1)
            if s is group[0] and row < s.image_shape[0]:
                line.add(software, x, s.first_image[row], _short_name(s))
            columns.add(software, x, s.spectra.mean(axis=0, dtype=np.float64), _short_name(s))
            counts = counts_per_image(s)
            every.add(software, np.arange(start, start + len(counts)), counts, _short_name(s))
            start += len(counts)
        values = _histogram(group)
        if values is not None:
            histogram.add(software, *values, "")
    if histogram.curves:  # one very bright pixel would squeeze all others into the edge of a linear axis
        darkest, brightest = _range([curve for curves in histogram.curves.values() for curve in curves], 0)
        histogram.log_x = 0 < 10 * darkest < brightest
    return [pair for pair in (line, columns, every, histogram) if pair.curves]


def write_raw_figures(summaries: list[BlockSummary], folder: Path) -> list[str]:
    """Write the raw pictures as PNG and return their file names, in report order."""
    folder.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for kind in (DARK, HHG):
        groups = _groups(summaries, kind)
        if not groups:
            continue
        for name, figure in ((f"raw_images_{kind}.png", draw_images([g[0] for g in groups.values()], KIND_NAMES[kind])),
                             (f"raw_graphs_{kind}.png", draw_graph_pairs(graph_pairs(summaries, kind)))):
            figure.savefig(filesystem_path(folder / name), dpi=120)
            written.append(name)
    return written


def write_raw_arrays(summaries: list[BlockSummary], path: Path) -> None:
    """Write the arrays behind the pictures to a new HDF5 file, one group per recording.

    MATLAB: ``h5read('raw_look.h5', '/block_01_labview_dark/average_image')``
    gives ``[x, y]``.
    """
    with h5py.File(filesystem_path(path), "x") as h5:
        h5.attrs["description"] = ("Raw look of the parity report. first_image: first image as saved. "
                                   "average_image: plain average of all images. counts_by_column: rows summed, "
                                   "averaged over images. counts_per_image: total counts of every image. All but "
                                   "first_image hold only the pixels both programs saved; first_compared_pixel_xy "
                                   "is the first of them in the file, counted from 1.")
        for s in summaries:
            group = h5.create_group(f"block_{s.block.order:02d}_{s.block.software}_{s.block.kind}")
            group.attrs["source_path"] = str(s.block.path)
            group.attrs["units"] = "ADU"
            group.attrs["first_compared_pixel_xy"] = [s.block.origin[1] + 1, s.block.origin[0] + 1]
            group.create_dataset("first_image", data=s.first_frame)
            group.create_dataset("average_image", data=s.mean_image)
            group.create_dataset("counts_by_column", data=s.spectra.mean(axis=0, dtype=np.float64))
            group.create_dataset("counts_per_image", data=counts_per_image(s))


def raw_look_lines(summaries: list[BlockSummary], figures: list[str]) -> list[str]:
    """The raw section of the report, as Markdown lines."""
    lines = ["## Raw look", "",
             "Straight from the files: nothing subtracted, normalized, smoothed or lined up. LabVIEW is on the "
             "left, the new software on the right, with the same axes. Row 1 (camera timestamp) is left out of "
             "the numbers." + (" Only the camera pixels that are compared are shown."
                               if any(s.block.crop is not None for s in summaries) else ""), ""]
    for kind in (DARK, HHG):
        lines += _glance_lines(summaries, kind)
    lines += [f"![{name}](figures/{name})" for name in figures] + [""]
    return lines + _hand_check_lines(summaries)
