"""Is the difference between the two programs more than noise, where, and why?

Works on the average and the pixel noise of every recording (derived copies;
nothing is written back). For each pixel the difference "new - LabVIEW" of the
averages is divided by the noise expected for it, from the measured
image-to-image scatter of that pixel and the number of images. Pure noise then
puts 68.3 / 95.4 / 99.7 % of the pixels within 1 / 2 / 3.

* **Reference:** the same numbers for the second half of each recording minus
  its first half. That is how much one program differs from itself.
* **Rows:** the camera adds a small offset to whole rows. It is measured
  between the harmonics and removed before looking for smaller regions.
* **Regions:** averages over blocks of 6 rows x 10 columns that differ by more
  than chance allows in the whole picture (5 % for one false alarm).
* **Light:** columns with harmonics are found in the average pictures (in a
  dark, only if their noise grows with their brightness, as light does). Their
  difference is split into a common brightness factor, a factor per harmonic,
  a sideways shift, a tilt and a change of width: exposure and gain can only
  do the first, so the rest is the light itself.
* **Along the recording:** brightness and position of the harmonics in 20
  consecutive groups of images.
* **Noise against light:** the pixel variance grows in proportion to the light.
  The slope is the camera gain, so both programs must give the same one.

Units: ADU (camera counts), pixels. Positions in texts are camera pixels
counted from 1 when the new software's files say where the picture lies on the
sensor, otherwise pixels of the compared picture.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from statistics import NormalDist
from typing import Any

import numpy as np

from hhg_control.safe_io import filesystem_path
from .software_parity import (
    DARK, DIFFERENT, HHG, INFO, LABVIEW, NEW, PASS, SOFTWARE_COLORS, SOFTWARE_NAMES, BlockSummary, ParityOptions,
    _fmt, _limit_verdict, _part_error, _pearson, t_quantile_975,
)
from .software_parity_area import SENSOR_SIZE

BLOCK_ROWS, BLOCK_COLUMNS = 6, 10  # size of the areas searched for differences
GROUPS = 20  # points along each recording
SENSOR_ROWS = SENSOR_SIZE[1]  # its two halves are read out separately, mirrored about the middle
PURE_NOISE = tuple(100 * (2 * NormalDist().cdf(n) - 1) for n in (1, 2, 3))
MIN_LIGHT_ADU = 0.5  # columns must be this much brighter than their surroundings to count as light
CAUSES = ("one brightness factor for all harmonics", "a different factor for each harmonic", "sideways shift",
          "tilt, and brightness changing with height", "width and curvature")
NEXT_TO_LIGHT_PX = 4 * BLOCK_COLUMNS  # a difference this close to a harmonic is put down to its faint side
WIDEST_HARMONIC_PX = 200  # wider structures count as background
SMOOTH_PX = 4.0  # Gaussian width of the smoothing that turns the average picture into a light template


@dataclass
class Program:
    """Average picture of one program, over all its recordings of one kind."""

    mean: np.ndarray
    variance: np.ndarray  # of one image, per pixel
    images: int
    halves: np.ndarray | None  # second minus first half of the first recording
    half_images: int
    summaries: list[BlockSummary]

    @property
    def variance_of_mean(self) -> np.ndarray:
        return self.variance / self.images


def _robust_std(values: np.ndarray) -> float:
    values = values[np.isfinite(values)]
    return 1.4826 * float(np.median(np.abs(values - np.median(values)))) if len(values) else math.nan


def _program(group: list[BlockSummary]) -> Program | None:
    if not group or len({s.image_shape for s in group}) != 1 or any(s.variance_image is None for s in group):
        return None
    weights = np.array([s.images for s in group], dtype=float)
    share = weights / weights.sum()
    first = group[0]
    parts, halves = first.part_images, None
    if len(parts) >= 2:
        middle = len(parts) // 2
        halves = np.mean(parts[-middle:], axis=0, dtype=float) - np.mean(parts[:middle], axis=0, dtype=float)
    return Program(sum(w * s.mean_image for w, s in zip(share, group)),
                   sum(w * s.variance_image for w, s in zip(share, group)), int(weights.sum()), halves,
                   (len(parts) // 2) * (first.images // max(1, len(parts))), group)


# --------------------------------------------------------------------------
# Where the light is
# --------------------------------------------------------------------------

def _gaussian(values: np.ndarray, width: float, axis: int) -> np.ndarray:
    """Gaussian smoothing of a copy along one axis, mirrored at the ends."""
    reach = min(int(3 * width), values.shape[axis] - 1)
    kernel = np.exp(-0.5 * (np.arange(-reach, reach + 1) / width) ** 2)
    padding = [(0, 0)] * values.ndim
    padding[axis] = (reach, reach)
    padded = np.pad(values, padding, mode="reflect")
    return np.apply_along_axis(lambda line: np.convolve(line, kernel / kernel.sum(), "valid"), axis, padded)


def _running_median(values: np.ndarray, size: int) -> np.ndarray:
    """Median over ``size`` neighbouring columns: removes hot pixels, keeps the harmonics."""
    reach = size // 2
    padded = np.pad(values, [(0, 0)] * (values.ndim - 1) + [(reach, reach)], mode="edge")
    return np.median(np.lib.stride_tricks.sliding_window_view(padded, size, axis=-1), axis=-1)


def _level_beside(profile: np.ndarray, widest: int) -> np.ndarray:
    """The level under a profile: follows slow changes, passes below anything narrower than ``widest`` columns."""
    reach = max(1, min(widest, len(profile) // 2) // 2)
    windows = np.lib.stride_tricks.sliding_window_view
    longer = np.pad(profile, 2 * reach, mode="reflect", reflect_type="odd")  # a slope goes on beyond the edge
    level = windows(windows(longer, 2 * reach + 1).min(axis=1), 2 * reach + 1).max(axis=1)
    return np.minimum(_gaussian(level, max(1.0, reach / 4), 0), profile)


def find_light(average: np.ndarray) -> list[tuple[int, int, int]]:
    """Columns with light as ``(first, end, peak)``, zero-based, ``end`` excluded.

    The rows are averaged and the level beside the harmonics is taken off (it
    changes slowly along x, also in a dark). Light must stand out by 6 times
    the ripple of the profile and by ``MIN_LIGHT_ADU``; a harmonic ends where
    it drops to 5 % of its peak or to twice the ripple.
    """
    width = average.shape[1]
    if width < 32:
        return []
    blur = min(SMOOTH_PX, 1 + width / 200)
    profile = _gaussian(_running_median(average, 5).mean(axis=0), blur, 0)
    signal = profile - _level_beside(profile, WIDEST_HARMONIC_PX)
    middle = float(np.median(signal))
    # The ripple of the background: from columns far enough apart to be independent, or from the darker half
    # of the columns if most of the picture is light.
    apart = math.ceil(4 * blur)
    darker = np.percentile(signal, [2.5, 25])
    ripple = max(min(_robust_std(profile[apart:] - profile[:-apart]) / math.sqrt(2),
                     1.4 * float(darker[1] - darker[0])), 1e-9)
    signal = signal - min(middle, float(darker[1]) + 0.67 * ripple)
    found: list[tuple[int, int, int]] = []
    free = np.ones(width, dtype=bool)
    while len(found) < 60:
        peak = int(np.argmax(np.where(free, signal, -np.inf)))
        if signal[peak] < max(6 * ripple, MIN_LIGHT_ADU) or not free[peak]:
            break
        level = max(0.05 * signal[peak], 2 * ripple)
        first, end = peak, peak + 1
        while first > 0 and free[first - 1] and signal[first - 1] > level:
            first -= 1
        while end < width and free[end] and signal[end] > level:
            end += 1
        free[first:end] = False
        if end - first >= 5 and first < peak < end - 1:  # not the flank of a neighbour
            found.append((first, end, peak))
    return sorted(found)


def _light_only(image: np.ndarray, windows: list[tuple[int, int, int]]) -> np.ndarray:
    """A copy with only the light: in every window a straight line between its two sides is taken off, row by row."""
    light = np.zeros_like(image, dtype=float)
    width = image.shape[1]
    for first, end, _ in windows:
        side = max(2, min(10, (end - first) // 6))
        left = image[:, first:first + side].mean(axis=1) if first > 0 else None
        right = image[:, end - side:end].mean(axis=1) if end < width else None
        left = right if left is None else left
        right = left if right is None else right
        if left is None:
            continue
        along = np.linspace(0.0, 1.0, end - first)
        light[:, first:end] = image[:, first:end] - (left[:, None] * (1 - along) + right[:, None] * along)
    return light


def _widened(windows: list[tuple[int, int, int]], width: int) -> list[tuple[int, int, int]]:
    """The windows with a margin for their faint sides, without overlaps."""
    margin = max(1, int(2 * min(SMOOTH_PX, 1 + width / 200)))
    wide = [[max(0, first - margin), min(width, end + margin), peak] for first, end, peak in windows]
    for before, after in zip(wide, wide[1:]):
        if before[1] > after[0]:
            before[1] = after[0] = (before[1] + after[0]) // 2
    return [(first, end, peak) for first, end, peak in wide]


# --------------------------------------------------------------------------
# Pixels, rows and regions
# --------------------------------------------------------------------------

def _against_noise(difference: np.ndarray, noise: np.ndarray, where: np.ndarray) -> dict[str, float]:
    """How the differences of the chosen pixels compare with their expected noise."""
    ratio = difference[where] / np.where(noise[where] > 0, noise[where], np.nan)
    ratio = ratio[np.isfinite(ratio)]
    if len(ratio) < 20:
        return {}
    typical = float(np.nanmedian(noise[where]))
    spread = _robust_std(ratio)
    offset = float(np.nanmedian(difference[where]))
    excess = typical * math.sqrt(max(spread ** 2 - 1, 0.0))
    return {**{f"within_{n}": float(100 * np.mean(np.abs(ratio) <= n)) for n in (1, 2, 3)},
            "beyond_4": float(100 * np.mean(np.abs(ratio) > 4)), "spread": spread, "noise_adu": typical,
            "offset_adu": offset, "excess_adu": math.hypot(excess, offset), "pixels": int(len(ratio))}


def _row_offsets(difference: np.ndarray, where: np.ndarray) -> np.ndarray:
    """Median difference of each row over the chosen pixels (0 where a row has too few)."""
    offsets = np.zeros(len(difference))
    for row, (values, chosen) in enumerate(zip(difference, where)):
        if chosen.sum() >= 10:
            offsets[row] = np.nanmedian(values[chosen])
    return offsets


def _mirror_correlation(offsets: np.ndarray, first_row: int | None) -> float:
    """Correlation of the row offsets with their mirror image about the middle of the sensor."""
    if first_row is None:
        return math.nan
    rows = {first_row + index: value for index, value in enumerate(offsets)}
    pairs = [(value, rows[SENSOR_ROWS - 1 - row]) for row, value in rows.items()
             if row < SENSOR_ROWS // 2 and SENSOR_ROWS - 1 - row in rows]
    return _pearson(*np.array(pairs).T) if len(pairs) >= 20 else math.nan


def _blocks(values: np.ndarray) -> np.ndarray:
    """Sums over blocks of ``BLOCK_ROWS`` x ``BLOCK_COLUMNS`` pixels; the last ones may be smaller."""
    down = np.add.reduceat(values, np.arange(0, values.shape[0], BLOCK_ROWS), axis=0)
    return np.add.reduceat(down, np.arange(0, values.shape[1], BLOCK_COLUMNS), axis=1)


def _clusters(flags: np.ndarray) -> list[list[tuple[int, int]]]:
    """Groups of touching ``True`` blocks, largest first."""
    left = set(zip(*(index.tolist() for index in np.nonzero(flags))))
    groups = []
    while left:
        group, edge = [], [left.pop()]
        while edge:
            row, column = edge.pop()
            group.append((row, column))
            for near in [(row + dy, column + dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1)]:
                if near in left:
                    left.remove(near)
                    edge.append(near)
        groups.append(sorted(group))
    return sorted(groups, key=len, reverse=True)


def _relative_light_error(program: Program, windows: list[tuple[int, int, int]]) -> float:
    """Standard error of a program's total light, relative, from the scatter between the parts of its recordings."""
    errors, totals = [], []
    for s in program.summaries:
        light = [float(_light_only(np.asarray(image, dtype=float), windows).sum()) for image in s.part_images]
        error, dof = _part_error(light)
        if dof < 1 or np.mean(light) <= 0:
            return 0.0
        errors.append(error)
        totals.append(np.mean(light))
    return math.sqrt(sum(e ** 2 for e in errors)) / sum(totals)


# --------------------------------------------------------------------------
# What changed in the light
# --------------------------------------------------------------------------

def _cause_terms(light: np.ndarray, windows: list[tuple[int, int, int]], stage: int) -> list[np.ndarray]:
    """Pictures that a small change of each kind would add to ``light``, for the first ``stage`` causes."""
    if stage == 1:
        return [light]
    slope = np.gradient(light, axis=1)
    height = np.linspace(-1.0, 1.0, light.shape[0])[:, None]  # -1 at the top, +1 at the bottom
    terms = []
    for first, end, _ in windows:
        inside = np.zeros_like(light)
        inside[:, first:end] = 1.0
        parts = [light]
        if stage >= 3:
            parts.append(-slope)
        if stage >= 4:
            parts += [-slope * height, light * height]
        if stage >= 5:
            parts += [np.gradient(slope, axis=1), -slope * height ** 2, light * height ** 2]
        terms += [inside * part for part in parts]
    return terms


def split_causes(difference: np.ndarray, light: np.ndarray, windows: list[tuple[int, int, int]],
                 usable: np.ndarray, block_error: np.ndarray) -> dict[str, Any] | None:
    """Fit the difference on the harmonics with one cause after the other.

    ``light`` is the smoothed light of LabVIEW, ``usable`` the pixels to use
    and ``block_error`` the standard error of each block average. Returns how
    much of the difference beyond noise each cause explains (%), what is left,
    and per harmonic the shift and tilt in pixels (tilt: bottom minus top
    row). None when the difference is not clearly more than noise.
    """
    counts = _blocks(usable.astype(float))
    inside = _columns(windows, difference.shape[1])
    chosen = (_blocks((usable & inside).astype(float)) > 0.5 * BLOCK_ROWS * BLOCK_COLUMNS) & (block_error > 0)
    weight = 1 / block_error[chosen]

    def averaged(picture: np.ndarray) -> np.ndarray:
        return (_blocks(np.where(usable, picture, 0.0))[chosen] / counts[chosen]) * weight

    target = averaged(difference)
    start = float(target @ target)
    beyond_noise = start - len(target)
    if len(target) < 10 * len(windows) or beyond_noise < 5 * math.sqrt(2 * len(target)):
        return None
    shares, before, shapes = [], start, []
    for stage in range(1, len(CAUSES) + 1):
        terms = np.array([averaged(term) for term in _cause_terms(light, windows, stage)]).T
        fit, *_ = np.linalg.lstsq(terms, target, rcond=None)
        rest = float(np.square(target - terms @ fit).sum())
        shares.append(max(0.0, 100 * (before - rest) / beyond_noise))
        before = rest
        if stage == 4:
            scale = max(1.0, rest / max(1, len(target) - len(fit)))
            error = np.sqrt(np.clip(np.diag(np.linalg.pinv(terms.T @ terms)) * scale, 0, None))
            for number in range(len(windows)):
                own, own_error = fit[4 * number:4 * number + 4], error[4 * number:4 * number + 4]
                brightness = max(1 + own[0], 0.1)
                shapes.append({"shift_px": float(own[1] / brightness), "shift_error": float(own_error[1] / brightness),
                               "tilt_px": float(2 * own[2] / brightness),
                               "tilt_error": float(2 * own_error[2] / brightness)})
    return {"shares": shares, "unexplained": max(0.0, 100 - sum(shares)), "shapes": shapes}


def light_per_harmonic(summary: BlockSummary, windows: list[tuple[int, int, int]]) -> list[tuple[float, float, int]]:
    """Light of each harmonic (ADU per image) as (value, standard error, degrees of freedom)."""
    parts = [_light_only(np.asarray(image, dtype=float), windows) for image in summary.part_images]
    whole = _light_only(summary.mean_image, windows)
    result = []
    for first, end, _ in windows:
        error, dof = _part_error([float(part[:, first:end].sum()) for part in parts])
        result.append((float(whole[:, first:end].sum()), error, dof))
    return result


def light_along(summary: BlockSummary, windows: list[tuple[int, int, int]], reference: np.ndarray) -> dict[str, np.ndarray]:
    """Total light and position of the brightest harmonic in ``GROUPS`` consecutive groups of images.

    ``reference``: LabVIEW's light spectrum. The position (px) is relative to it, up to a constant.
    """
    count = len(summary.spectra)
    groups = min(GROUPS, count // 2)
    if groups < 4:
        return {}
    index = np.arange(count) * groups // count
    spectra = np.stack([summary.spectra[index == g].mean(axis=0, dtype=float) for g in range(groups)])
    light = _light_only(spectra, windows)
    first, end, _ = max(windows, key=lambda w: reference[w[0]:w[1]].sum())
    model = np.stack([reference[first:end], -np.gradient(reference)[first:end], np.ones(end - first),
                      np.linspace(-1, 1, end - first)], axis=1)
    fits = np.linalg.lstsq(model, spectra[:, first:end].T, rcond=None)[0]
    with np.errstate(divide="ignore", invalid="ignore"):
        position = np.where(fits[0] > 0, fits[1] / fits[0], np.nan)
    return {"image": np.array([np.flatnonzero(index == g).mean() + 1 for g in range(groups)]),
            "light": light.sum(axis=1), "position": position}


def noise_against_light(program: Program, windows: list[tuple[int, int, int]],
                        beside: np.ndarray) -> dict[str, Any] | None:
    """Pixel variance in groups of pixels with similar light, and its slope (ADU² per ADU).

    Up to 30 ADU a straight line is fitted; with more light a square term is
    added, because a laser fluctuation of f adds (f x light)².
    """
    light = _gaussian(_gaussian(_running_median(_light_only(program.mean, windows), 5), 2.0, 0), 2.0, 1)
    inside = np.broadcast_to(_columns(windows, light.shape[1]), light.shape)
    top = float(np.percentile(light[inside], 99.5))
    if top < 1:
        return None
    groups = [beside]
    edges = np.geomspace(max(0.3, top / 100), top, 11)
    groups += [inside & (light >= low) & (light < high) for low, high in zip(edges, edges[1:])]
    points = []
    for group in groups:
        values = program.variance[group]
        if len(values) < 40:
            continue
        points.append((0.0 if group is beside else float(light[group].mean()), float(np.median(values)),
                       max(1.25 * _robust_std(values) / math.sqrt(len(values)), 1e-9)))
    if len(points) < 5:
        return None
    x, y, error = np.array(points).T
    terms = [np.ones_like(x), x] + ([x ** 2] if top > 30 else [])
    model = np.stack(terms, axis=1) / error[:, None]
    fit, *_ = np.linalg.lstsq(model, y / error, rcond=None)
    rest = float(np.square(y / error - model @ fit).sum())
    dof = len(x) - len(fit)
    scale = max(1.0, rest / max(1, dof))
    covariance = np.linalg.pinv(model.T @ model) * scale
    return {"light": x, "variance": y, "error": error, "slope": float(fit[1]),
            "slope_error": float(math.sqrt(covariance[1, 1])), "dof": dof,
            "fitted": np.stack(terms, axis=1) @ fit}


def _columns(windows: list[tuple[int, int, int]], width: int) -> np.ndarray:
    """True for the columns inside a window."""
    inside = np.zeros(width, dtype=bool)
    for first, end, _ in windows:
        inside[first:end] = True
    return inside


def _brings_noise(program: Program, windows: list[tuple[int, int, int]], usable: np.ndarray) -> bool:
    """Whether brighter columns are really light: photons add noise, the camera's fixed column pattern does not."""
    if not windows:
        return False
    found = noise_against_light(program, windows, usable & ~_columns(windows, usable.shape[1]))
    return found is not None and found["slope"] > 5 * found["slope_error"]


# --------------------------------------------------------------------------
# The comparison
# --------------------------------------------------------------------------

def compare_noise(summaries: list[BlockSummary], kind: str,
                  first_pixel_yx: tuple[int, int] | None = None) -> dict[str, Any] | None:
    """Everything above for the recordings of one kind; None if a program is missing or saved single images.

    ``first_pixel_yx``: zero-based sensor position of the first compared
    pixel, or None if it is not known.
    """
    groups = {software: _program([s for s in summaries if s.block.kind == kind and s.block.software == software])
              for software in (LABVIEW, NEW)}
    old, new = groups[LABVIEW], groups[NEW]
    if old is None or new is None or old.mean.shape != new.mean.shape:
        return None
    height, width = old.mean.shape
    difference = new.mean - old.mean
    noise = np.sqrt(old.variance_of_mean + new.variance_of_mean)
    usable = noise > 0
    usable[0, :14] = False  # the camera timestamp, if this is the first row of a picture
    windows = _widened(find_light((old.mean + new.mean) / 2), width)
    if kind == DARK and not any(_brings_noise(program, windows, usable) for program in groups.values()):
        windows = []
    lit = _columns(windows, width)
    if (~lit).sum() < max(20, width // 50):
        lit[:] = False  # nothing left to compare with: treat the whole picture alike
    beside = usable & ~lit

    result: dict[str, Any] = {"first_pixel_yx": first_pixel_yx, "windows": windows, "images": (old.images, new.images)}
    result["names"] = [f"X {_x(result, peak)}" for _, _, peak in windows]
    rows = _row_offsets(difference, beside)
    without_rows = difference - rows[:, None]
    table = {"New - LabVIEW": _against_noise(difference, noise, beside),
             "the same, without the offsets of whole rows": _against_noise(without_rows, noise, beside)}
    result["ratio_histogram"] = {"New - LabVIEW": (without_rows / np.where(usable, noise, np.nan))[beside]}
    row_noise = [math.nan]
    for software, program in groups.items():
        if program.halves is None or program.half_images < 2:
            continue
        half_noise = np.sqrt(2 * program.variance / program.half_images)
        name = f"{SOFTWARE_NAMES[software]}: second half - first half"
        table[name] = _against_noise(program.halves, half_noise, beside)
        half_rows = _row_offsets(program.halves, beside)
        row_noise.append(float(np.std(half_rows)) / math.sqrt(2))  # the halves have half the images
        result["ratio_histogram"][name] = (
            (program.halves - half_rows[:, None]) / np.where(usable & (half_noise > 0), half_noise, np.nan))[beside]
    result["pixels"] = {name: row for name, row in table.items() if row}
    single = {name: program.summaries[0].first_image for name, program in groups.items()}
    result["single_image"] = {
        "measured_adu": _robust_std((single[NEW] - single[LABVIEW])[beside]),
        "expected_adu": float(np.sqrt(np.median((old.variance + new.variance)[beside])))}
    order = np.argsort(-np.abs(rows))
    result["rows"] = {"offsets_adu": rows, "rms_adu": float(np.std(rows)), "within_program_rms_adu": np.nanmax(row_noise)
                      if np.isfinite(row_noise).any() else math.nan,
                      "largest": [(int(row), float(rows[row])) for row in order[:4]],
                      "mirror_r": _mirror_correlation(rows, first_pixel_yx[0] if first_pixel_yx else None)}

    # Regions: single odd pixels are counted on their own, not averaged into their block.
    odd = usable & (np.abs(without_rows - _running_median(without_rows, 5)) > 5 * noise)
    good = usable & ~odd
    counts = _blocks(good.astype(float))
    full = counts >= 0.5 * BLOCK_ROWS * BLOCK_COLUMNS
    safe = np.where(counts > 0, counts, 1)
    average = _blocks(np.where(good, without_rows, 0.0)) / safe
    error = np.sqrt(_blocks(np.where(good, noise ** 2, 0.0))) / safe
    dark_blocks = full & (_blocks(np.broadcast_to(lit, old.mean.shape).astype(float)) == 0)
    scale = max(1.0, _robust_std((average[dark_blocks] / error[dark_blocks]))) if dark_blocks.sum() >= 20 else 1.0
    error = error * scale
    fit_error = error.copy()
    template = None
    if windows:
        template = _gaussian(_gaussian(_running_median(_light_only(old.mean, windows), 7), min(4.0, height / 12), 0),
                             min(SMOOTH_PX, 1 + width / 200) / 1.5, 1)
        relative = math.hypot(*(_relative_light_error(program, windows) for program in groups.values()))
        error = np.hypot(error, relative * np.abs(_blocks(np.where(good, template, 0.0)) / safe))
    ratio = np.where(full, average / np.where(error > 0, error, np.inf), np.nan)
    limit = NormalDist().inv_cdf(1 - 0.025 / max(1, int(full.sum())))
    flagged = np.nan_to_num(np.abs(ratio)) > limit
    regions = []
    taken = np.zeros_like(flagged)
    for number, (first, end, peak) in enumerate(windows):
        columns = slice(first // BLOCK_COLUMNS, (end - 1) // BLOCK_COLUMNS + 1)
        here = np.zeros_like(flagged)
        here[:, columns] = flagged[:, columns] & ~taken[:, columns]
        taken |= here
        if here.any():
            regions.append({"harmonic": number, "blocks": int(here.sum()), "of": int(full[:, columns].sum()),
                            "x": (first, end), "y": (0, height), "average_adu": float(average[here].mean()),
                            "largest_ratio": float(np.abs(ratio[here]).max())})
    elsewhere = _clusters(flagged & ~taken)
    for group in elsewhere[:8]:
        down, across = np.array(group).T
        regions.append({"harmonic": None, "blocks": len(group), "of": None,
                        "x": (int(across.min()) * BLOCK_COLUMNS, min(width, (int(across.max()) + 1) * BLOCK_COLUMNS)),
                        "y": (int(down.min()) * BLOCK_ROWS, min(height, (int(down.max()) + 1) * BLOCK_ROWS)),
                        "average_adu": float(average[down, across].mean()),
                        "largest_ratio": float(np.abs(ratio[down, across]).max())})
    result["regions"] = {"ratio": ratio, "flagged": flagged, "limit": limit, "blocks": int(full.sum()),
                         "blocks_beyond_noise": int(flagged.sum()), "list": regions, "more": max(0, len(elsewhere) - 8),
                         "odd_pixels": int(odd.sum()), "odd_percent": float(100 * odd.sum() / usable.sum())}
    if windows:
        recordings = sorted((s for program in groups.values() for s in program.summaries), key=lambda s: s.block.order)
        result["light"] = [(s.block.order, s.block.software, light_per_harmonic(s, windows)) for s in recordings]
        result["causes"] = split_causes(np.where(good, without_rows, 0.0), template, windows, good, fit_error)
        spectrum = template[old.summaries[0].rows[0]:old.summaries[0].rows[1]].sum(axis=0)
        result["along"] = {s.block.order: (s.block.software, along) for s in recordings
                           if (along := light_along(s, windows, spectrum))}
        origin = next((along["position"] for _, (software, along) in sorted(result["along"].items())
                       if software == LABVIEW and np.isfinite(along["position"]).any()), np.zeros(1))
        for _, along in result["along"].values():
            along["position"] = along["position"] - np.nanmean(origin)
        result["gain"] = {software: found for software, program in groups.items()
                          if (found := noise_against_light(program, windows, beside)) is not None}
    return result


def noise_checks(result: dict[str, Any] | None, options: ParityOptions) -> list[dict[str, str]]:
    """The verdicts: raw pixels between the harmonics, regions beyond noise, camera gain."""
    if result is None or "New - LabVIEW" not in result["pixels"]:
        return []
    pixels = result["pixels"]["New - LabVIEW"]
    limit = options.tolerances["beyond_noise_adu"][1]
    single = result["single_image"]
    checks = [{"check": "Raw pixels within noise", "verdict": _limit_verdict(pixels["excess_adu"], options, "beyond_noise_adu"),
               "detail": f"beyond noise, the average pictures differ by {pixels['excess_adu']:.2f} ADU per pixel"
                         f"{' between the harmonics' if result['windows'] else ''} (limit {limit:g}; the noise of one "
                         f"image is {single['expected_adu'] / math.sqrt(2):.1f} ADU)"}]
    regions = result["regions"]
    on_light = sum(r["blocks"] for r in regions["list"] if r["harmonic"] is not None)
    share = 100 * regions["blocks_beyond_noise"] / max(1, regions["blocks"])
    checks.append({"check": "Regions beyond noise", "verdict": INFO, "detail": (
        f"{regions['blocks_beyond_noise']} of {regions['blocks']} areas of {BLOCK_COLUMNS} x {BLOCK_ROWS} pixels "
        f"({share:.1f} %)" + (f", {on_light} of them on the harmonics" if result["windows"] else "")
        + ". Where and why: section \"Raw difference against noise\"")})
    gain = result.get("gain", {})
    if len(gain) == 2:
        old, new = gain[LABVIEW], gain[NEW]
        if old["slope"] > 0 and new["slope"] > 0:
            ratio = new["slope"] / old["slope"]
            error = ratio * math.hypot(old["slope_error"] / old["slope"], new["slope_error"] / new["slope"])
            half = t_quantile_975(min(old["dof"], new["dof"])) * error
            tolerance = options.tolerances["gain_ratio"][1]
            verdict = PASS if abs(ratio - 1) + half <= tolerance else \
                DIFFERENT if abs(ratio - 1) - half > tolerance else INFO
            checks.append({"check": "Camera gain (noise against light)", "verdict": verdict, "detail": (
                f"new / LabVIEW = {ratio:.3f} ± {half:.3f} (limit 1 ± {tolerance:g})"
                + ("; too little light to decide" if verdict == INFO else ""))})
    return checks


def stored_noise(result: dict[str, Any]) -> dict[str, Any]:
    """The part of a result that goes into ``results.json``: numbers, without the pictures."""
    kept = {key: value for key, value in result.items() if key not in ("ratio_histogram", "regions")}
    kept["regions"] = {key: value for key, value in result["regions"].items() if key not in ("ratio", "flagged")}
    return kept


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def _x(result: dict[str, Any], column: float) -> int:
    return int(column) + 1 + (result["first_pixel_yx"][1] if result["first_pixel_yx"] else 0)


def _y(result: dict[str, Any], row: float) -> int:
    return int(row) + 1 + (result["first_pixel_yx"][0] if result["first_pixel_yx"] else 0)


def _plus_minus(value: float, error: float, digits: int = 1) -> str:
    return f"{value:+.{digits}f} ± {error:.{digits}f}" if math.isfinite(error) else f"{value:+.{digits}f}"


def _causes_text(result: dict[str, Any], region: dict[str, Any]) -> str:
    if region["harmonic"] is not None:
        return "the light of this harmonic (see below)"
    wide = result["regions"]["ratio"].shape[1] * BLOCK_COLUMNS
    if region["x"][0] == 0 or region["x"][1] >= wide - BLOCK_COLUMNS:
        return "edge of the compared picture"
    for first, end, peak in result["windows"]:
        if first - NEXT_TO_LIGHT_PX <= region["x"][0] and region["x"][1] <= end + NEXT_TO_LIGHT_PX:
            return f"faint side of the harmonic at X {_x(result, peak)}"
    return "not known: look at the map"


def noise_lines(result: dict[str, Any] | None, kind: str, figures: list[str]) -> list[str]:
    """The section "Raw difference against noise" of the report, as Markdown lines."""
    if result is None:
        return []
    windows = result["windows"]
    where = "between the harmonics" if windows else "in the whole picture"
    lines = [f"## Raw difference against noise ({'HHG' if kind == HHG else 'dark'})", ""]
    if windows and kind == DARK:
        lines += [f"**These recordings seem to contain light** (at X {', '.join(str(_x(result, w[2])) for w in windows)}), so "
                  "they may not be darks. The light is judged separately (\"Metric harmonic_light_adu\").", ""]
    lines += [f"Average pictures ({result['images'][0]} LabVIEW and {result['images'][1]} new images), pixel by pixel, "
              f"{where}. Pure noise gives the last line.", "",
              "| | within 1 x noise (%) | 2 x (%) | 3 x (%) | beyond noise (ADU) |", "| --- | --- | --- | --- | --- |"]
    for name, row in result["pixels"].items():
        lines.append(f"| {name} | {row['within_1']:.1f} | {row['within_2']:.1f} | {row['within_3']:.1f} | "
                     f"{row['excess_adu']:.2f} |")
    lines.append(f"| Pure noise | {PURE_NOISE[0]:.1f} | {PURE_NOISE[1]:.1f} | {PURE_NOISE[2]:.1f} | 0 |")
    single, rows, regions = result["single_image"], result["rows"], result["regions"]
    biggest = ", ".join(f"Y {_y(result, row)}: {value:+.2f}" for row, value in rows["largest"])
    lines += ["", f"- **Two single images** (the first of each program) differ by {single['measured_adu']:.2f} ADU per "
                  f"pixel; their noise alone gives {single['expected_adu']:.2f}.",
              f"- **Whole rows** are offset by {rows['rms_adu']:.2f} ADU on average (within one program "
              f"{_fmt(rows['within_program_rms_adu'], 2)}). Largest: {biggest} ADU."]
    if rows["mirror_r"] > 0.7:
        lines.append(f"  The offsets are mirrored about the middle of the sensor (r = {rows['mirror_r']:.2f}). The camera "
                     "reads its two halves that way, so this comes from the camera readout, not from saving.")
    lines += [f"- **Single odd pixels** (more than 5 x noise away from their neighbours): {regions['odd_pixels']} "
              f"({regions['odd_percent']:.2f} %), usually hot or unsteady pixels.", "",
              f"### Areas that differ by more than noise: {regions['blocks_beyond_noise']} of {regions['blocks']}", ""]
    if regions["list"]:
        lines += [f"Areas of {BLOCK_COLUMNS} x {BLOCK_ROWS} pixels, row offsets removed, more than "
                  f"{regions['limit']:.1f} x noise.", "",
                  "| Where | Areas | New - LabVIEW (ADU) | Largest (x noise) | What it is |", "| --- | --- | --- | --- | --- |"]
        for region in regions["list"]:
            place = f"harmonic at X {_x(result, windows[region['harmonic']][2])}" if region["harmonic"] is not None else \
                (f"X {_x(result, region['x'][0])} to {_x(result, region['x'][1] - 1)}, "
                 f"Y {_y(result, region['y'][0])} to {_y(result, region['y'][1] - 1)}")
            areas = f"{region['blocks']} of {region['of']}" if region["of"] else str(region["blocks"])
            lines.append(f"| {place} | {areas} | {region['average_adu']:+.2f} | {region['largest_ratio']:.0f} | "
                         f"{_causes_text(result, region)} |")
        if regions["more"]:
            lines.append(f"\n{regions['more']} more small place(s) are only on the map.")
        lines.append("")
    if windows:
        lines += _light_lines(result)
    return lines + [f"![{name}](figures/{name})" for name in figures] + [""]


def _light_lines(result: dict[str, Any]) -> list[str]:
    """Light per harmonic and recording, what kind of change it is, and the change along each recording."""
    windows, light = result["windows"], result["light"]
    reference_order, _, reference = next(item for item in light if item[1] == LABVIEW)
    others = [item for item in light if item[0] != reference_order][:6]
    causes = result.get("causes")
    header = [f"{SOFTWARE_NAMES[software]} #{order} (%)" for order, software, _ in others]
    lines = ["### Light of each harmonic", "",
             f"Change from the first LabVIEW recording (#{reference_order}), ± 95 %, from the scatter within the "
             "recordings. If LabVIEW was repeated, compare the columns: a repeat that changed as much as the new "
             "software did means drift.", "",
             "| Harmonic at X | " + " | ".join(header) + (" | Shift (px) | Tilt, bottom - top (px) |" if causes else " |"),
             "| --- |" + " --- |" * (len(header) + (2 if causes else 0))]
    for number, (_, _, peak) in enumerate(windows):
        base, base_error, base_dof = reference[number]
        cells = []
        for _, _, values in others:
            value, error, dof = values[number]
            if base <= 0:
                cells.append("-")
                continue
            both = value / base * math.hypot(error / value if value > 0 else math.inf, base_error / base)
            cells.append(_plus_minus(100 * (value / base - 1), 100 * t_quantile_975(min(dof, base_dof)) * both))
        if causes:
            shape = causes["shapes"][number]
            cells += [_plus_minus(shape["shift_px"], 2 * shape["shift_error"]),
                      _plus_minus(shape["tilt_px"], 2 * shape["tilt_error"])]
        lines.append(f"| {_x(result, peak)} | " + " | ".join(cells) + " |")
    lines.append("")
    if causes:
        lines += ["What the difference on the harmonics consists of (all recordings together):", "",
                  "| Part | Share (%) | Can exposure, gain or saving do this? |", "| --- | --- | --- |"]
        answers = ("yes, and so can a weaker laser", "no: the light changed", "no: the light moved, or the ROI differs",
                   "no: the light changed (beam pointing or focus)", "no: the light changed (focus)")
        lines += [f"| {name} | {share:.0f} | {answer} |" for name, share, answer in zip(CAUSES, causes["shares"], answers)]
        lines += [f"| not explained by these | {causes['unexplained']:.0f} | |", ""]
    else:
        lines += ["The difference on the harmonics is not clearly more than noise, so it is not split into causes.", ""]
    trends = []
    for order, (software, along) in sorted(result["along"].items()):
        middle = len(along["light"]) // 2
        early, late = along["light"][:middle], along["light"][middle:]
        if early.mean() > 0:
            error = math.hypot(early.std(ddof=1) / math.sqrt(len(early)), late.std(ddof=1) / math.sqrt(len(late)))
            trends.append(f"{SOFTWARE_NAMES[software]} #{order} "
                          f"{_plus_minus(100 * (late.mean() / early.mean() - 1), 200 * error / early.mean())} %")
    if trends:
        lines += [f"Total light, second half of a recording against its first half: {'; '.join(trends)}.", ""]
    return lines


def noise_graph_pairs(result: dict[str, Any]) -> list:
    """1D graphs of the light, LabVIEW next to the new software."""
    from .software_parity_raw import GraphPair  # it needs software_parity, like this module

    light = GraphPair("light of all harmonics along the recording", "image number", "light per image (ADU)", points=True,
                      one_after_the_other=True)
    position = GraphPair("position of the brightest harmonic along the recording", "image number",
                         "shift from the first LabVIEW recording (px)", points=True, one_after_the_other=True)
    start = {LABVIEW: 0.0, NEW: 0.0}
    for order, (software, along) in sorted(result.get("along", {}).items()):
        x = along["image"] + start[software]
        light.add(software, x, along["light"], f"#{order}")
        position.add(software, x, along["position"], f"#{order}")
        start[software] = float(x[-1] + along["image"][0])
    gain = GraphPair("noise against light", "light on the pixel (ADU)", "variance of the pixel (ADU²)",
                     points=True, fits=True)
    for software, found in result.get("gain", {}).items():
        gain.add(software, found["light"], found["variance"], "pixels")
        gain.add(software, found["light"], found["fitted"],
                 f"fit, slope {found['slope']:.2f} ± {2 * found['slope_error']:.2f}")
    return [pair for pair in (light, position, gain) if pair.curves]


def write_noise_figures(result: dict[str, Any] | None, kind: str, folder: Path) -> list[str]:
    """Write the graphs of this section as PNG; return their names in report order."""
    if result is None:
        return []
    from matplotlib.colors import LinearSegmentedColormap
    from matplotlib.figure import Figure  # no pyplot: works without a display

    from .software_parity_raw import _style, draw_graph_pairs

    folder.mkdir(parents=True, exist_ok=True)
    written = []

    def save(figure, name: str) -> None:
        figure.savefig(filesystem_path(folder / name), dpi=120)
        written.append(name)

    figure = Figure(figsize=(14, 4.6), constrained_layout=True)
    left, right = figure.subplots(1, 2)
    edges = np.arange(-8, 8.01, 0.25)
    middle = (edges[1:] + edges[:-1]) / 2
    looks = {"New - LabVIEW": ("0.15", "-", 1.8)}
    looks.update({f"{SOFTWARE_NAMES[s]}: second half - first half": (SOFTWARE_COLORS[s], "-", 1.2) for s in (LABVIEW, NEW)})
    for name, ratios in result["ratio_histogram"].items():
        ratios = ratios[np.isfinite(ratios)]
        share = np.histogram(ratios, edges)[0] / max(1, len(ratios)) / 0.25
        color, style, thickness = looks[name]
        left.step(middle, np.where(share > 0, share, np.nan), where="mid", color=color, ls=style, lw=thickness, label=name)
    left.plot(middle, np.exp(-middle ** 2 / 2) / math.sqrt(2 * math.pi), color="0.5", lw=1.4, ls="--", label="pure noise")
    left.set_yscale("log")
    left.set_ylim(1e-6, 1)
    left.set_xlabel("difference of one pixel / its noise (row offsets removed)")
    left.set_ylabel("share of pixels")
    left.set_title("Is the difference noise?", loc="left", fontsize=10)
    left.legend(frameon=False, fontsize=8)
    offsets = result["rows"]["offsets_adu"]
    typical = result["rows"]["within_program_rms_adu"]
    if math.isfinite(typical):
        right.axhspan(-2 * typical, 2 * typical, color="0.88", lw=0, label="± 2 x, within one program")
    right.plot(_y(result, 0) + np.arange(len(offsets)), offsets, color="0.15", lw=1.2, label="new - LabVIEW")
    right.set_xlabel("row Y (px)")
    right.set_ylabel("offset of the row (ADU)")
    right.set_title("Offsets of whole rows", loc="left", fontsize=10)
    right.legend(frameon=False, fontsize=8)
    for axis in (left, right):
        _style(axis)
    save(figure, f"noise_pixels_{kind}.png")

    regions = result["regions"]
    colors = LinearSegmentedColormap.from_list("difference", ["#0e3d7e", "#338ced", "#efefef", "#eb6263", "#8f1f20"])
    colors.set_bad("white")
    figure = Figure(figsize=(14, 6), constrained_layout=True)
    axes = figure.subplots(2, 1, sharex=True)
    down, across = regions["ratio"].shape
    extent = (_x(result, 0) - 0.5, _x(result, 0) - 0.5 + across * BLOCK_COLUMNS,
              _y(result, 0) - 0.5 + down * BLOCK_ROWS, _y(result, 0) - 0.5)
    for axis, picture, title in (
            (axes[0], regions["ratio"], f"New - LabVIEW in areas of {BLOCK_COLUMNS} x {BLOCK_ROWS} pixels, in units of the noise"),
            (axes[1], np.where(regions["flagged"], regions["ratio"], np.nan),
             f"Only the areas beyond noise: {regions['blocks_beyond_noise']} of {regions['blocks']}")):
        shown = axis.imshow(picture, cmap=colors, vmin=-15, vmax=15, aspect="auto", interpolation="nearest", extent=extent)
        axis.set_title(title, loc="left", fontsize=10)
        axis.set_ylabel("Y (px)")
    axes[1].set_xlabel("X (px)")
    figure.colorbar(shown, ax=axes, label="x noise (red: new is brighter)")
    save(figure, f"noise_map_{kind}.png")

    if result["windows"]:
        save(_light_figure(result), f"harmonic_light_{kind}.png")
        pairs = noise_graph_pairs(result)
        if pairs:
            save(draw_graph_pairs(pairs), f"harmonic_graphs_{kind}.png")
    return written


def _light_figure(result: dict[str, Any]):
    """Light per harmonic relative to the first LabVIEW recording, and the shares of the causes."""
    from matplotlib.figure import Figure

    from .software_parity_raw import _style

    causes = result.get("causes")
    figure = Figure(figsize=(14, 4.4), constrained_layout=True)
    axes = figure.subplots(1, 2, squeeze=False)[0] if causes else [figure.subplots()]
    axis = axes[0]
    reference_order, _, reference = next(item for item in result["light"] if item[1] == LABVIEW)
    drawn = result["light"][:7]
    positions = np.arange(len(result["windows"]))
    for number, (order, software, values) in enumerate(drawn):
        relative = [100 * value / base if base > 0 else math.nan for (value, _, _), (base, _, _) in zip(values, reference)]
        bars = [100 * t_quantile_975(dof) * error / base if base > 0 and dof else 0.0
                for (_, error, dof), (base, _, _) in zip(values, reference)]
        axis.errorbar(positions + 0.16 * (number - (len(drawn) - 1) / 2), relative, yerr=np.nan_to_num(bars),
                      fmt=("o", "s", "^", "D", "v", "P", "X")[number], ms=6, capsize=3, color=SOFTWARE_COLORS[software],
                      label=f"{SOFTWARE_NAMES[software]} #{order}")
    axis.axhline(100, color="0.6", lw=1)
    axis.set_xticks(positions, [str(_x(result, w[2])) for w in result["windows"]])
    axis.set_xlabel("harmonic at X (px)")
    axis.set_ylabel(f"light, % of LabVIEW #{reference_order}")
    axis.set_title("Light of each harmonic, ± 95 %", loc="left", fontsize=10)
    axis.legend(frameon=False, fontsize=8, ncols=2)
    _style(axis)
    if causes:
        axis = axes[1]
        names = ["same factor for all", "own factor per harmonic", "sideways shift", "tilt, slope with height",
                 "width, curvature", "not explained"]
        shares = [*causes["shares"], causes["unexplained"]]
        axis.barh(range(len(names)), shares, color=["#898781"] + ["#4a7ebb"] * 4 + ["#d0cec6"], height=0.6)
        for row, share in enumerate(shares):
            axis.annotate(f"{share:.0f} %", (share, row), xytext=(5, 0), textcoords="offset points", va="center", fontsize=9)
        axis.set_yticks(range(len(names)), names)
        axis.invert_yaxis()
        axis.set_xlim(0, max(max(shares) * 1.15, 1))
        axis.set_xlabel("share of the difference beyond noise (%)")
        axis.set_title("What the difference on the harmonics consists of", loc="left", fontsize=10)
        _style(axis)
    return figure
