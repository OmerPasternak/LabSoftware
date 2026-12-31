"""Was the camera's noise filter on? It must be off: it changes pixels before any program gets them.

The pco.edge can replace hot and unsteady pixels by the average of their
neighbours. The new software switches this off on every connect and writes the
setting into its files. LabVIEW's files do not say, so it is seen from the
pixels: a sensor always has some that stick out from all four neighbours in the
average picture, and with the filter on there are none.

The limits come from the lab's camera (18 average pictures of 2026-12-24 to 31,
1 to 10 ms, 128 to 2160 rows, darks and HHG). Per 100000 pixels, more than 90
stick out by 12 ADU without the filter and more than 30 by 30 ADU; with it, 0.7
and none.

Pixel values in ADU (camera counts). Everything is read-only.
"""

from __future__ import annotations

from typing import Any, Callable, Sequence

import numpy as np

from hhg_control.camera.drivers.camera_defaults import NOISE_FILTER_NOT_SUPPORTED
from .software_parity import FAIL, LABVIEW, NEW, NOT_CHECKED, PASS, SOFTWARE_NAMES, Block
from .software_parity_area import time_text_rows

ODD_ADU = 12.0  # an odd pixel is this much above the highest or below the lowest of its four neighbours
HIGHEST_LIMIT_ADU = 30.0  # bright or few images need a higher limit than ODD_ADU; above this nothing can be told
FILTERED_SHARE = 1e-4  # with fewer odd pixels than this the filter was on
MIN_PIXELS = 20_000  # a smaller picture holds too few odd pixels to tell

ADVICE = "Before recording with LabVIEW again, open the new software, press GO and close it: that switches the filter off."


def _beside(image: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """The inner pixels, and the highest, lowest and mean value of their four neighbours."""
    up, down, left, right = image[:-2, 1:-1], image[2:, 1:-1], image[1:-1, :-2], image[1:-1, 2:]
    return (image[1:-1, 1:-1], np.maximum(np.maximum(up, down), np.maximum(left, right)),
            np.minimum(np.minimum(up, down), np.minimum(left, right)), (up + down + left + right) / 4)


def _odd_pixels(image: np.ndarray, limit: float) -> int:
    """How many pixels stick out from all four neighbours by more than ``limit``."""
    inner, highest, lowest, _ = _beside(image)
    return int(np.count_nonzero(inner > highest + limit) + np.count_nonzero(inner < lowest - limit))


def _scatter(image: np.ndarray) -> float:
    """Typical (robust) difference between a pixel and the mean of its neighbours: noise and fixed pattern."""
    inner, _, _, mean = _beside(image)
    difference = inner - mean
    return 1.4826 * float(np.median(np.abs(difference - np.median(difference))))


def _measured_pixels(summary: Any) -> np.ndarray:
    """The average picture without the rows that hold LabVIEW's time text."""
    first = summary.block.compared_part(np.asarray(summary.first_frame)[np.newaxis])[0]
    return np.asarray(summary.mean_image, dtype=float)[time_text_rows(first):]


def _seen_in_pixels(summary: Any, others: Sequence[np.ndarray]) -> tuple[bool | None, str]:
    """Whether the filter was on (None: cannot be told) and why, for a recording whose files do not say.

    ``others`` are average pictures of the same camera from the new software. They show whether it has odd
    pixels at all, and how large one image is if LabVIEW saved sums.
    """
    image = _measured_pixels(summary)
    if min(image.shape) < 3 or image.size < MIN_PIXELS:
        return None, "the picture is too small to tell"
    level = float(np.median(image))
    scale = max([1.0, *(level / float(np.median(other)) for other in others if np.median(other) > 0)])
    limit = max(ODD_ADU * scale, 5 * _scatter(image))
    if limit > HIGHEST_LIMIT_ADU * scale:
        return None, "too much light or too few images to tell"
    found = _odd_pixels(image, limit)
    text = f"{found} of {image.size} pixels stick out from their neighbours"
    if found >= FILTERED_SHARE * image.size:
        return False, text
    if others:
        usual = max(_odd_pixels(other, limit / scale) / other.size for other in others)
        if usual < 3 * FILTERED_SHARE:
            return None, "this camera has too few odd pixels to tell"
        text += f", about {usual * image.size:.0f} in the new software's picture"
    return True, "only " + text


def _saved_setting(summary: Any) -> tuple[bool | None, str]:
    """Whether the filter was on, from the setting that the new software read back from the camera."""
    setting = str(summary.settings.get("camera_noise_filter", "unknown"))
    if setting == "unknown":
        return None, "the files do not say"
    return setting not in ("off", NOISE_FILTER_NOT_SUPPORTED), f"\"{setting}\" in the files"


def filter_checks(summaries: Sequence[Any],
                  name: Callable[[Block], str] = lambda block: block.name) -> tuple[list[dict[str, str]], list[str]]:
    """One check per program, and what to say at the top of the report (nothing if the filter was off).

    ``summaries`` are all recordings that the report uses, also darks that are only subtracted: they need
    ``block``, ``mean_image``, ``first_frame`` and ``settings``. ``name`` says how a recording is called.
    """
    others = [np.asarray(s.mean_image, dtype=float) for s in summaries if s.block.software == NEW]
    others = [image for image in others if min(image.shape) >= 3]
    checks, notes = [], []
    for software in (LABVIEW, NEW):
        found = [(name(s.block), *(_saved_setting(s) if software == NEW else _seen_in_pixels(s, others)))
                 for s in summaries if s.block.software == software]
        if not found:
            continue
        on = [(title, why) for title, state, why in found if state]
        unknown = [(title, why) for title, state, why in found if state is None]
        verdict = FAIL if on else NOT_CHECKED if unknown else PASS
        detail = "; ".join(f"{title}: {why}" for title, why in (on or unknown or [(t, w) for t, _, w in found]))
        if on:
            detail = f"the noise filter was on. {detail}"
            notes.append(f"The camera's noise filter was on in {', '.join(title for title, _ in on)}. It replaces hot and "
                         "unsteady pixels by the average of their neighbours, so these are not raw pixels and should not "
                         "be compared." + (f" {ADVICE}" if software == LABVIEW else ""))
        checks.append({"check": f"Noise filter off ({SOFTWARE_NAMES[software]})", "verdict": verdict, "detail": detail})
    return checks, notes
