"""The camera's background: taking it off under a harmonic, and telling its drift from a change of the pixels.

One dark per program is enough for this, because the drift of the lab's camera
has a simple form. Between recordings of equal settings (2026-12-24 to 31) the
dark changes by

* one level for the whole picture (up to 0.36 ADU),
* an offset per row that is the same in all columns, and a slow change along x
  (together up to 0.1 ADU),
* single pixels, independent of their neighbours (up to 0.14 ADU without the
  hot ones, whose height changes by about 3 %).

**Under a harmonic** the background is therefore taken from the columns without
light: the offset of every row from all of them, the level and its slope from
the nearest ones on both sides. Only single pixels are left.

**Between two darks** each of these parts is judged on its own. A program that
changes pixels also leaves a mark that drift does not: it makes the sensor's
fixed pattern weaker, mixes neighbouring pixels or moves the picture. In equal
darks the pattern keeps its strength within 0.4 % (1 ms) to 0.9 % (10 ms).

All functions work on derived copies; nothing is written. Pictures are
[row, x] in ADU, columns and rows count from 0, ``end`` is excluded.
"""

from __future__ import annotations

import math
import warnings
from typing import Any, Sequence

import numpy as np

SIDE_COLUMNS = 60  # columns without light on each side of a harmonic that give the level under it
FARTHEST_COLUMN = 200  # px from the harmonic; what is farther away says little about it
MIN_SIDE_COLUMNS = 10  # with fewer on a side, only the other side counts
MIN_FREE_COLUMNS = 100  # needed to give every row its own offset
LIGHT_SHARE = 0.05  # a harmonic's position and width use the pixels with more than this share of its peak
PATCH = 8  # px; the smooth part of a dark difference is averaged over patches of this size
HOT_ADU = 8.0  # pixels this far from the rest are judged on their own: they follow the sensor's temperature
PATTERN_PIXELS = 1_000_000  # more than this do not make the pattern's changes any clearer (whole sensor: 5.5 million)
HOT_CHANGE = 0.3  # share of its height; more than this few hot pixels change by themselves (equal darks: 1 in 500)
MIN_HOT_PIXELS = 30  # with fewer (small pictures) they are not judged on their own


# --------------------------------------------------------------------------
# Smoothing
# --------------------------------------------------------------------------

def gaussian(values: np.ndarray, width: float, axis: int) -> np.ndarray:
    """Gaussian smoothing of a copy along one axis (``width``: sigma in px), mirrored at the ends."""
    reach = min(int(3 * width), values.shape[axis] - 1)
    kernel = np.exp(-0.5 * (np.arange(-reach, reach + 1) / width) ** 2)
    padding = [(0, 0)] * values.ndim
    padding[axis] = (reach, reach)
    padded = np.pad(values, padding, mode="reflect")
    return np.apply_along_axis(lambda line: np.convolve(line, kernel / kernel.sum(), "valid"), axis, padded)


def running_median(values: np.ndarray, size: int) -> np.ndarray:
    """Median over ``size`` (an odd number) neighbouring columns: removes hot pixels, keeps the harmonics."""
    reach = size // 2
    padded = np.pad(values, [(0, 0)] * (values.ndim - 1) + [(reach, reach)], mode="edge")
    return np.median(np.lib.stride_tricks.sliding_window_view(padded, size, axis=-1), axis=-1)


# --------------------------------------------------------------------------
# Under a harmonic
# --------------------------------------------------------------------------

def free_columns(windows: Sequence[tuple[int, int]], width: int) -> np.ndarray:
    """True for the columns of a picture ``width`` px wide that lie in no harmonic window [first, end)."""
    free = np.ones(width, dtype=bool)
    for first, end in windows:
        free[max(0, first):max(0, end)] = False
    return free


def _line_inside(values: np.ndarray, first: int, end: int) -> np.ndarray | None:
    """The level from the window's own 2 to 10 outermost columns, for harmonics without free columns beside them.

    None if the window is the whole picture, or so narrow (less than 6
    columns) that these would be most of it.
    """
    side = max(2, min(10, (end - first) // 6))
    if end - first < 3 * side:
        return None
    left = values[:, first:first + side].mean(axis=1) if first > 0 else None
    right = values[:, end - side:end].mean(axis=1) if end < values.shape[1] else None
    if left is None and right is None:
        return None
    left, right = right if left is None else left, left if right is None else right
    along = np.linspace(0.0, 1.0, end - first)
    return left[:, None] * (1 - along) + right[:, None] * along


def level_beneath(values: np.ndarray, first: int, end: int, free: np.ndarray) -> np.ndarray | None:
    """The level under a harmonic in columns [first, end), for every row of ``values`` [row or image, x] on its own.

    A straight line through the averages of the nearest free columns on both
    sides (``free`` from :func:`free_columns`); with one side only, its
    average. None if there is nothing to take it from.
    """
    sides = []
    start = max(0, first - FARTHEST_COLUMN)
    for columns in (start + np.flatnonzero(free[start:first])[-SIDE_COLUMNS:],
                    end + np.flatnonzero(free[end:end + FARTHEST_COLUMN])[:SIDE_COLUMNS]):
        if len(columns) >= MIN_SIDE_COLUMNS:
            sides.append((columns.mean(), values[:, columns].mean(axis=1)))
    if not sides:
        return _line_inside(values, first, end)
    if len(sides) == 1:
        return np.repeat(sides[0][1][:, None], end - first, axis=1)
    (left_x, left), (right_x, right) = sides
    along = (np.arange(first, end) - left_x) / (right_x - left_x)
    return left[:, None] * (1 - along) + right[:, None] * along


def light_in_window(values: np.ndarray, first: int, end: int, free: np.ndarray) -> np.ndarray:
    """A copy of columns [first, end) of ``values`` [image, x] minus the level beside the harmonic in every image.

    The camera's dark level changes from image to image and between a dark and
    the light recording. Summed over a weak harmonic that is up to 40 % of its
    light, so subtracting a dark is not enough.
    """
    level = level_beneath(values, first, end, free)
    return np.array(values[:, first:end], dtype=float) if level is None else values[:, first:end] - level


def without_row_offsets(picture: np.ndarray, free: np.ndarray) -> np.ndarray:
    """A copy of an average picture minus the mean of the free columns in every row (as it is with too few of them)."""
    picture = np.array(picture, dtype=float)
    return picture - picture[:, free].mean(axis=1, keepdims=True) if free.sum() >= MIN_FREE_COLUMNS else picture


def light_in_picture(picture: np.ndarray, first: int, end: int, free: np.ndarray) -> np.ndarray | None:
    """The light of a harmonic in an average picture [row, x]: columns [first, end) minus the background.

    ``picture`` must come from :func:`without_row_offsets`. The rows then share
    one level and slope, which are known better than each row's own. None if
    there is nothing to take the level from.
    """
    if free.sum() >= MIN_FREE_COLUMNS:
        level = level_beneath(picture.mean(axis=0, keepdims=True), first, end, free)
    else:
        level = level_beneath(picture, first, end, free)
    return None if level is None else picture[:, first:end] - level


def where_light(light: np.ndarray) -> np.ndarray | None:
    """The pixels of a harmonic [row, x] with more than ``LIGHT_SHARE`` of its peak, after smoothing; None if none do."""
    smooth = running_median(np.asarray(light, dtype=float), 5 if light.shape[1] >= 5 else 1)
    for axis, width in ((0, 4.0), (1, 3.0)):
        if smooth.shape[axis] > 6 * width:
            smooth = gaussian(smooth, width, axis)
    lit = smooth > LIGHT_SHARE * smooth.max()
    return lit if smooth.max() > 0 and lit.any() else None


def shape_of_light(light: np.ndarray, first_x: int = 0, first_y: int = 0,
                   where: np.ndarray | None = None) -> dict[str, float]:
    """Counts, centre and rms width (px, along x and y) of a harmonic.

    ``light``: its pixels [row, x] without the background. ``first_x`` and
    ``first_y``: column and row of the first one. ``where`` (from
    :func:`where_light`): the pixels that count for centre and width. The rest
    holds next to no light, but the noise there weighs most because it is
    farthest from the centre. Centre and width are NaN without light.
    """
    found = {"harmonic_yield_adu": float(light.sum())}
    if where is not None:
        light = np.where(where, light, 0.0)
    for axis, first, profile in (("x", first_x, light.sum(axis=0)), ("y", first_y, light.sum(axis=1))):
        weights, places = np.clip(profile, 0, None), first + np.arange(len(profile), dtype=float)
        total = weights.sum()
        centre = spread = math.nan
        if total > 0:
            centre = float((places * weights).sum() / total)
            spread = float(math.sqrt(max((np.square(places - centre) * weights).sum() / total, 0.0)))
        found[f"harmonic_centroid_{axis}_px"], found[f"harmonic_width_{axis}_px"] = centre, spread
    return found


# --------------------------------------------------------------------------
# Between two darks
# --------------------------------------------------------------------------

def split_difference(difference: np.ndarray, use: np.ndarray) -> tuple[float, np.ndarray, np.ndarray]:
    """A picture as (level, smooth background, single pixels), which add up to it on the pixels of ``use`` (0 elsewhere).

    The smooth background is an offset per row, one per column, and patches of
    ``PATCH`` x ``PATCH`` pixels.
    """
    weight = use.astype(float)
    level = float(difference[use].mean()) if use.any() else math.nan
    rest = np.where(use, difference, 0.0) - level * weight
    smooth = np.zeros_like(rest)
    for axis in (1, 0):
        offsets = rest.sum(axis=axis, keepdims=True) / np.maximum(weight.sum(axis=axis, keepdims=True), 1) * weight
        smooth, rest = smooth + offsets, rest - offsets
    edges = [np.arange(0, size, PATCH) for size in rest.shape]

    def summed(values: np.ndarray) -> np.ndarray:
        return np.add.reduceat(np.add.reduceat(values, edges[0], axis=0), edges[1], axis=1)

    patches = summed(rest) / np.maximum(summed(weight), 1)
    for axis, size in enumerate(rest.shape):
        patches = np.repeat(patches, PATCH, axis=axis).take(np.arange(size), axis=axis)
    return level, smooth + patches * weight, rest - patches * weight


def _pattern(picture: np.ndarray) -> np.ndarray:
    """How far every pixel stands out from its row and column (medians, so hot pixels do not count)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # a row or column without any measured pixel stays NaN
        rest = picture - np.nanmedian(picture, axis=1, keepdims=True)
        return rest - np.nanmedian(rest, axis=0, keepdims=True)


def _mean_square(values: np.ndarray, use: np.ndarray) -> float:
    return float(np.mean(np.square(values[use]))) if use.any() else math.nan


def compare_darks(old: Sequence[Sequence[np.ndarray]], new: Sequence[Sequence[np.ndarray]]) -> dict[str, Any] | None:
    """What two programs' darks differ by, part by part, with the noise taken off.

    ``old`` and ``new``: for every dark of a program, the average pictures of
    its consecutive parts (NaN: a pixel to leave out). Their scatter gives the
    noise. Returns in ADU ``level``, ``smooth`` and ``pixels`` (RMS beyond
    noise; ``*_at_least`` and ``*_at_most`` with the noise at the ends of its
    3 sigma range), and from :func:`pattern_changes` and the hot pixels
    ``changes``: name -> (relative change or px, standard error).
    ``hot_changed`` counts the hot or cold pixels whose height differs by more
    than ``HOT_CHANGE``: a program may alter only some of them. None if a recording has
    fewer than two parts or the pictures are too small.
    """
    parts = [part for recordings in (old, new) for recording in recordings for part in recording]
    if any(len(recording) < 2 for recording in (*old, *new)) or min(parts[0].shape) < 4:
        return None
    means = [np.mean([part for recording in recordings for part in recording], axis=0, dtype=float)
             for recordings in (old, new)]
    known = np.isfinite(means[0]) & np.isfinite(means[1])
    pattern = _pattern(np.where(known, (means[0] + means[1]) / 2, np.nan))
    hot = known & (np.abs(np.nan_to_num(pattern)) > HOT_ADU)
    if hot.sum() < MIN_HOT_PIXELS:
        hot[:] = False  # too few to be judged on their own, so they count with the others
    use = known & ~hot
    if use.sum() < 100:
        return None
    level, smooth, pixels = split_difference(np.where(known, means[1] - means[0], 0.0), use)
    noise = np.zeros(2)  # variance of the smooth part and of the single pixels in the difference of the means
    for recordings in (old, new):
        count = sum(len(recording) for recording in recordings)
        for recording in recordings:
            middle = np.mean(recording, axis=0, dtype=float)
            for part in recording:
                _, part_smooth, part_pixels = split_difference(np.where(known, part - middle, 0.0), use)
                share = len(recording) / (len(recording) - 1) / count ** 2
                noise += share * np.array([_mean_square(part_smooth, use), _mean_square(part_pixels, use)])
    height, width = use.shape
    result: dict[str, Any] = {"level": level, "hot_pixels": int(hot.sum()), "used_pixels": int(use.sum())}
    independent = (height + width + height * width / PATCH ** 2, float(use.sum()))
    for name, values, variance, count in zip(("smooth", "pixels"), (smooth, pixels), noise, independent):
        square = _mean_square(values, use)
        result[name] = math.sqrt(max(0.0, square - variance))
        for bound, sign in (("at_least", 1), ("at_most", -1)):
            result[f"{name}_{bound}"] = math.sqrt(max(0.0, square - variance * max(0.0, 1 + sign * 3 * math.sqrt(2 / count))))
    result["changes"], result["hot_changed"] = pattern_changes(old, new, use), 0
    if hot.any():
        heights = [_pattern(np.where(known, mean, np.nan))[hot] for mean in means]
        change = (heights[1] - heights[0]) / ((heights[0] + heights[1]) / 2)
        result["hot_changed"] = int(np.sum((np.abs(change) > HOT_CHANGE)
                                           & (np.abs(heights[1] - heights[0]) > 5 * math.sqrt(noise[1]))))
        spread = 1.4826 * float(np.median(np.abs(change - np.median(change))))
        result["changes"]["hot"] = (float(np.median(change)), 1.25 * spread / math.sqrt(len(change)))
    return result


def pattern_changes(old: Sequence[Sequence[np.ndarray]], new: Sequence[Sequence[np.ndarray]],
                    use: np.ndarray) -> dict[str, tuple[float, float]]:
    """What a program would do to the sensor's fixed pattern, from old to new: name -> (size, standard error).

    ``strength``: how much stronger (+) or weaker (-) the pattern is, as a
    share; ``neighbours``: share of the four neighbours that is mixed into a
    pixel; ``shift_x`` and ``shift_y``: the picture moved (px). All four are
    fitted together to the difference of the single pixels.

    The difference comes from one half of every recording and the pattern from
    the other. With both from the same pictures, their common noise would look
    like a change. Empty if the sensor shows no pattern above the noise.
    """
    inner = np.zeros_like(use)
    inner[1:-1, 1:-1] = (use[1:-1, 1:-1] & use[:-2, 1:-1] & use[2:, 1:-1] & use[1:-1, :-2] & use[1:-1, 2:])
    chosen = np.flatnonzero(inner)
    if len(chosen) < 100:
        return {}
    chosen = chosen[::len(chosen) // PATTERN_PIXELS + 1]
    halves = [[split_difference(np.nan_to_num(np.mean([part for recording in recordings for part in recording[half::2]],
                                                      axis=0, dtype=float)), use)[2]
               for half in (0, 1)] for recordings in (old, new)]

    def templates(half: int) -> np.ndarray:
        pattern = (halves[0][half] + halves[1][half]) / 2
        up, down, left, right = (np.roll(pattern, *step) for step in ((1, 0), (-1, 0), (1, 1), (-1, 1)))
        return np.stack([values.ravel()[chosen] for values in (pattern, (up + down + left + right) / 4,
                                                               (left - right) / 2, (up - down) / 2)])

    first, second = templates(0), templates(1)
    product = first[0] * second[0]
    if product.mean() < 5 * product.std() / math.sqrt(len(product)):
        return {}
    fits, errors = [], []
    for half, (seen, instrument) in enumerate(((first, second), (second, first))):
        target = (halves[1][half] - halves[0][half]).ravel()[chosen]
        try:
            inverse = np.linalg.inv(instrument @ seen.T)
        except np.linalg.LinAlgError:
            return {}
        fit = inverse @ (instrument @ target)
        rest = float(np.mean(np.square(target - fit @ seen)))
        fits.append(fit)
        errors.append(np.sqrt(np.clip(np.diag(inverse @ (instrument @ instrument.T) @ inverse.T) * rest, 0, None)))
    return {name: (float(size), float(error)) for name, size, error in
            zip(("strength", "neighbours", "shift_x", "shift_y"), np.mean(fits, axis=0), np.mean(errors, axis=0))}
