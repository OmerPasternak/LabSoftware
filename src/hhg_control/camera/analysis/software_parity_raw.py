"""The raw look of the parity report: pictures, curves and numbers to check by eye.

Nothing here is dark-subtracted, normalized, smoothed, aligned or fitted. The
only arithmetic is adding pixels up and averaging images, on copies. The
section comes first in the report, before any verdict that needs statistics:

* a table of simple numbers per program (average, darkest and brightest pixel,
  pixel noise, total counts, brightest column and row, frame rate);
* the first image as saved and the average image of each program, side by side
  on the same grey scale;
* one row of the first image, and the counts summed over all rows;
* the total counts of every single image, in recording order;
* histograms of all pixel values;
* a few pixel values with the MATLAB lines that read them from the files.

``raw_look.h5`` holds the arrays behind the pictures, for MATLAB.

Row 0 holds the camera timestamp, so sums, averages and extremes leave it out;
the pictures of the first image show it as saved. Pixel positions in the
tables count from 1 and are given as (x, y), as MATLAB indexes the arrays it
reads from both file formats. Units: ADU (camera counts), pixels.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Callable

import h5py
import numpy as np

from ...safe_io import filesystem_path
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
    return f"{SOFTWARE_NAMES[summary.block.software]} {_short_name(summary)}"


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
        sizes = sorted({f"{s.image_shape[1]} x {s.image_shape[0]}" for s in group})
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
            cells = []
            for y, x in positions:
                inside = y < s.image_shape[0] and x < s.image_shape[1]
                cells.append(f"{int(s.first_frame[y, x])} at ({x + 1}, {y + 1})" if inside else "-")
            lines.append(f"| {_name(s)} | " + " | ".join(cells) + " |")
            y, x = positions[1]
            height, width = s.image_shape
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


def _line_width(software: str) -> float:
    """LabVIEW is drawn wide with the new software thin on top, so both show when they coincide."""
    return 3.2 if software == LABVIEW else 1.0


def write_raw_figures(summaries: list[BlockSummary], folder: Path) -> list[str]:
    """Write the raw pictures as PNG and return their file names, in report order."""
    from matplotlib.figure import Figure  # no pyplot: works without a display

    folder.mkdir(parents=True, exist_ok=True)
    written: list[str] = []

    def save(figure, name: str) -> None:
        figure.savefig(filesystem_path(folder / name), dpi=120)
        written.append(name)

    for kind in (DARK, HHG):
        groups = _groups(summaries, kind)
        if not groups:
            continue
        firsts = [group[0] for group in groups.values()]
        figure = Figure(figsize=(14, 3.1 * len(firsts)), constrained_layout=True)
        axes = figure.subplots(len(firsts), 2, squeeze=False)
        for column, (title, pick) in enumerate((("first image", lambda s: s.first_image),
                                                ("average of all images", lambda s: s.mean_image))):
            low, high = _limits([pick(s) for s in firsts])
            for axis, s in zip(axes[:, column], firsts):
                height, width = s.image_shape
                shown = axis.imshow(pick(s), cmap="gray", vmin=low, vmax=high, aspect="auto",
                                    interpolation="nearest", extent=(0.5, width + 0.5, height + 0.5, 0.5))
                axis.set_title(f"{_name(s)}: {title}", fontsize=10)
                axis.set_xlabel("x (px)")
                axis.set_ylabel("y (px)")
            figure.colorbar(shown, ax=axes[:, column], label="ADU")
        figure.suptitle(f"{KIND_NAMES[kind]}: raw images, same grey scale for both programs (brightest 0.2 % shown white)", fontsize=11)
        save(figure, f"raw_images_{kind}.png")

        row = _check_positions(summaries, kind)[1 if kind == HHG else 0][0]
        figure = Figure(figsize=(14, 7), constrained_layout=True)
        top, bottom = figure.subplots(2, 1)
        for s in firsts:
            if row < s.image_shape[0]:
                top.plot(np.arange(1, s.image_shape[1] + 1), s.first_image[row], label=_name(s),
                         color=SOFTWARE_COLORS[s.block.software], lw=_line_width(s.block.software))
        shots = " (different laser shots, so the heights differ)" if kind == HHG and len(firsts) > 1 else ""
        top.set_title(f"{KIND_NAMES[kind]}: row y = {row + 1} of the first image{shots}", fontsize=10)
        top.set_ylabel("pixel value (ADU)")
        for software, group in groups.items():
            for number, s in enumerate(group):
                bottom.plot(np.arange(1, s.image_shape[1] + 1), s.spectra.mean(axis=0, dtype=np.float64),
                            color=SOFTWARE_COLORS[software], lw=_line_width(software), alpha=0.8,
                            label=SOFTWARE_NAMES[software] if number == 0 else None)
        bottom.set_title(f"{KIND_NAMES[kind]}: rows {firsts[0].rows[0] + 1} to {firsts[0].rows[1]} summed, "
                         "average over the images, every recording", fontsize=10)
        bottom.set_ylabel("counts per column (ADU)")
        for axis in (top, bottom):
            axis.set_xlabel("x (px)")
            _style(axis)
            axis.legend(frameon=False)
        save(figure, f"raw_curves_{kind}.png")

    kinds = [kind for kind in (DARK, HHG) if _groups(summaries, kind)]
    figure = Figure(figsize=(14, 3.4 * len(kinds)), constrained_layout=True)
    for axis, kind in zip(np.atleast_1d(figure.subplots(len(kinds), 1)), kinds):
        start = 1
        used = set()
        for s in sorted((s for s in summaries if s.block.kind == kind), key=lambda s: s.block.order):
            counts = counts_per_image(s)
            software = s.block.software
            axis.plot(np.arange(start, start + len(counts)), counts, lw=0.9, color=SOFTWARE_COLORS[software],
                      marker="." if len(counts) < 50 else None,
                      label=None if software in used else SOFTWARE_NAMES[software])
            used.add(software)
            axis.text(start + len(counts) / 2, 1.0, _short_name(s), transform=axis.get_xaxis_transform(),
                      ha="center", va="bottom", fontsize=8)
            start += len(counts)
            axis.axvline(start - 0.5, color="0.7", lw=0.8)
        axis.set_title(f"{KIND_NAMES[kind]}: total counts of every image, recordings one after the other",
                       fontsize=10, pad=16)
        axis.set_xlabel("image number")
        axis.set_ylabel("total counts (ADU)")
        _style(axis)
        axis.legend(frameon=False)
    save(figure, "raw_counts_per_image.png")

    kinds = [kind for kind in kinds
             if any(s.histogram is not None for s in summaries if s.block.kind == kind)]
    if kinds:
        figure = Figure(figsize=(14, 3.4 * len(kinds)), constrained_layout=True)
        for axis, kind in zip(np.atleast_1d(figure.subplots(len(kinds), 1)), kinds):
            limit = 1
            for software, group in _groups(summaries, kind).items():
                group = [s for s in group if s.histogram is not None and s.native_frames]
                if not group:
                    continue
                counts = np.zeros(max(len(s.histogram) for s in group))
                for s in group:
                    counts[:len(s.histogram)] += s.histogram
                counts /= sum(s.native_frames for s in group)
                limit = max(limit, int(np.searchsorted(np.cumsum(counts), 0.9999 * counts.sum())) + 1)
                axis.step(np.arange(len(counts)), np.where(counts > 0, counts, np.nan), where="mid",
                          color=SOFTWARE_COLORS[software], lw=_line_width(software),
                          label=SOFTWARE_NAMES[software])
            axis.set_xlim(0, limit * 1.05)
            axis.set_yscale("log")
            axis.set_title(f"{KIND_NAMES[kind]}: how often each pixel value occurs (brightest 0.01 % cut off)",
                           fontsize=10)
            axis.set_xlabel("pixel value (ADU)")
            axis.set_ylabel("pixels per image")
            _style(axis)
            axis.legend(frameon=False)
        save(figure, "raw_histograms.png")
    return written


def write_raw_arrays(summaries: list[BlockSummary], path: Path) -> None:
    """Write the arrays behind the pictures to a new HDF5 file, one group per recording.

    MATLAB: ``h5read('raw_look.h5', '/block_01_labview_dark/average_image')``
    gives ``[x, y]``.
    """
    with h5py.File(filesystem_path(path), "x") as h5:
        h5.attrs["description"] = ("Raw look of the parity report. first_image: first image as saved. "
                                   "average_image: plain average of all images. counts_by_column: rows summed, "
                                   "averaged over images. counts_per_image: total counts of every image.")
        for s in summaries:
            group = h5.create_group(f"block_{s.block.order:02d}_{s.block.software}_{s.block.kind}")
            group.attrs["source_path"] = str(s.block.path)
            group.attrs["units"] = "ADU"
            group.create_dataset("first_image", data=s.first_frame)
            group.create_dataset("average_image", data=s.mean_image)
            group.create_dataset("counts_by_column", data=s.spectra.mean(axis=0, dtype=np.float64))
            group.create_dataset("counts_per_image", data=counts_per_image(s))


def raw_look_lines(summaries: list[BlockSummary], figures: list[str]) -> list[str]:
    """The raw section of the report, as Markdown lines."""
    lines = ["## Raw look", "",
             "Straight from the files: nothing subtracted, normalized, smoothed or lined up. "
             "Row 1 (camera timestamp) is left out of the numbers.", ""]
    for kind in (DARK, HHG):
        lines += _glance_lines(summaries, kind)
    lines += [f"![{name}](figures/{name})" for name in figures] + [""]
    return lines + _hand_check_lines(summaries)
