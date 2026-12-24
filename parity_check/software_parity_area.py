"""Which camera pixels both programs saved, so that only those are compared.

The two programs need not read the same part of the sensor: LabVIEW may save
X 1 to 2500 while the new software saves all 2560 columns. This module finds
where each picture lies on the sensor and gives every block the part to
compare (``Block.crop``). The files are only read.

* New software: the ROI is stored in every file.
* LabVIEW: the header gives the size only. If the size equals the new
  software's, the same pixels are assumed. Otherwise X is assumed to start at
  camera pixel 1 and Y to be centred on the new software's rows (the camera's
  rows are symmetric about the sensor centre). ``--labview-start`` overrides.
* If both programs have a dark, the assumption is checked: every pixel has its
  own small offset, so the average darks fit together at one place only. That
  place is used, also when it differs from the assumption.

Pixel ranges in texts count from 1 and include the last pixel, as in LabVIEW
and the PCO SDK. Internally they are zero-based and half-open.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

from hhg_control.camera.analysis.hdf5_io import get_scan_metadata
from .software_parity import (
    DARK, FAIL, INFO, LABVIEW, NEW, NOT_CHECKED, PASS, Block, LabviewRecording, ParityOptions,
    _open_labview_block, _open_new_block, _plain, find_labview_recording, labview_image_size,
)

PATTERN_IMAGES = 64  # images averaged per program to see the pixel pattern
SEARCH_PX = 8  # how far from the assumed place the pattern is searched
_PATTERN_ROWS = 160  # rows used for the search: plenty, and fast for full-sensor images


@dataclass(frozen=True)
class Picture:
    """One recording's picture on the sensor, in zero-based camera pixels."""

    width: int
    height: int
    x: int = 0
    y: int = 0
    roi_known: bool = False


@dataclass
class SameArea:
    """The blocks with the part to compare, and what to say about it."""

    blocks: list[Block]
    checks: list[dict[str, str]] = field(default_factory=list)
    note: str = ""  # one sentence for the raw look when pictures were cut


def _new_picture(block: Block) -> Picture:
    files = list(block.files) or ([block.path] if block.path.is_file() else sorted(block.path.glob("*.h5")))
    if not files:
        raise FileNotFoundError(f"{block.name}: no completed .h5 files in {block.path}.")
    meta = get_scan_metadata(files[0])
    height, width = (int(value) for value in tuple(meta["dataset_shape"])[-2:])
    bounds = _plain(meta.get("roi_bounds"))
    if isinstance(bounds, list) and len(bounds) == 4 and (bounds[2] - bounds[0], bounds[3] - bounds[1]) == (width, height):
        return Picture(width, height, int(bounds[0]), int(bounds[1]), True)
    return Picture(width, height)


def _labview_size(block: Block, options: ParityOptions) -> tuple[int, int]:
    recording = LabviewRecording(block.path, block.header, block.files) if block.files \
        else find_labview_recording(block.path)
    return labview_image_size(recording, options)[:2]


# --------------------------------------------------------------------------
# The camera's pixel pattern
# --------------------------------------------------------------------------

def _average(block: Block, options: ParityOptions) -> np.ndarray:
    """Plain average of the first images of a recording, whole picture."""
    source = _open_new_block(block, options.batch_size) if block.software == NEW \
        else _open_labview_block(block, options)
    total, count = 0.0, 0
    for batch in source.batches:
        batch = batch[:PATTERN_IMAGES - count]
        total = total + batch.sum(axis=0, dtype=np.float64)
        count += len(batch)
        if count >= PATTERN_IMAGES:
            break
    return total / count


def _pixel_pattern(image: np.ndarray) -> np.ndarray:
    """What is special about each pixel: rows, columns and the timestamp row removed, hot pixels limited."""
    pattern = np.array(image, dtype=np.float64, copy=True)
    body = pattern[1:]
    body -= np.median(body, axis=0, keepdims=True)
    body -= np.median(body, axis=1, keepdims=True)
    limit = 6 * 1.4826 * float(np.median(np.abs(body))) or 1.0
    pattern[1:] = np.clip(body, -limit, limit)
    pattern[0] = 0.0
    return pattern


def find_offset(labview: np.ndarray, new: np.ndarray, expected: tuple[int, int],
                reach: tuple[int, int] = (SEARCH_PX, SEARCH_PX)) -> tuple[int, int] | None:
    """``(dy, dx)`` with ``labview[y, x]`` the same camera pixel as ``new[y + dy, x + dx]``, or None.

    Correlates the pixel patterns of two average darks at every offset within
    ``reach`` of ``expected``. None when no single place stands out.
    """
    if min(labview.shape) < 8 or min(new.shape) < 8:
        return None
    first, second = _pixel_pattern(labview), _pixel_pattern(new)
    top = max(0, (first.shape[0] - _PATTERN_ROWS) // 2)
    first = first[top:top + _PATTERN_ROWS]
    found: list[tuple[float, int, int, int]] = []
    for dy in range(expected[0] - reach[0], expected[0] + reach[0] + 1):
        y0, y1 = max(0, -(dy + top)), min(first.shape[0], second.shape[0] - dy - top)
        for dx in range(expected[1] - reach[1], expected[1] + reach[1] + 1):
            x0, x1 = max(0, -dx), min(first.shape[1], second.shape[1] - dx)
            if y1 - y0 < first.shape[0] / 2 or x1 - x0 < first.shape[1] / 2:
                continue
            a = first[y0:y1, x0:x1]
            b = second[y0 + dy + top:y1 + dy + top, x0 + dx:x1 + dx]
            scale = math.sqrt(float(np.vdot(a, a)) * float(np.vdot(b, b)))
            if scale > 0:
                found.append((float(np.vdot(a, b)) / scale, dy, dx, a.size))
    if len(found) < 2:
        return None
    found.sort(reverse=True)
    best, runner_up = found[0], found[1]
    sigma = 1 / math.sqrt(best[3])
    if best[0] < max(0.05, 8 * sigma) or best[0] - runner_up[0] < 5 * sigma:
        return None
    return best[1], best[2]


# --------------------------------------------------------------------------
# The common part
# --------------------------------------------------------------------------

def _span(start: int, stop: int) -> str:
    return f"{start + 1} to {stop}"


def _sizes(pictures: list[Picture]) -> str:
    return " and ".join(sorted({f"{p.height} x {p.width}" for p in pictures}))


def match_areas(blocks: list[Block], options: ParityOptions, compared: list[Block], log=lambda text: None) -> SameArea:
    """Give every block the camera pixels that all ``compared`` blocks have.

    The other blocks (darks that are only subtracted) get the same pixels if
    they have them, and stay whole if not; the comparison then reports that
    they do not fit. With one program only, nothing is cut.
    """
    if {block.software for block in compared} != {LABVIEW, NEW}:
        return SameArea(blocks)
    pictures = {id(block): _new_picture(block) for block in blocks if block.software == NEW}
    reference = next(pictures[id(block)] for block in compared if block.software == NEW)
    given_x, given_y = options.labview_start or (None, None)
    sizes = {id(block): _labview_size(block, options) for block in blocks if block.software == LABVIEW}
    states: dict[tuple[int, int], str] = {}  # LabVIEW size -> how its place is known
    notes: list[str] = []
    moved = False  # same size, but not the same pixels
    contradicts = False  # not where the user said
    for width, height in dict.fromkeys(sizes.values()):
        x = given_x - 1 if given_x is not None else reference.x if width == reference.width else 0
        y = given_y - 1 if given_y is not None else reference.y + (reference.height - height) // 2
        dark = {software: next((block for block in blocks if block.kind == DARK and block.software == software
                                and (software == NEW or sizes[id(block)] == (width, height))), None)
                for software in (LABVIEW, NEW)}
        state = "assumed"
        if all(dark.values()):
            log("Finding the same camera pixels in both programs ...")
            place = pictures[id(dark[NEW])]
            expected = (y - place.y, x - place.x)
            rows = max(SEARCH_PX, abs(reference.height - height) // 2 + SEARCH_PX)
            offset = find_offset(_average(dark[LABVIEW], options), _average(dark[NEW], options), expected,
                                 (rows, SEARCH_PX))
            if offset == expected:
                state = "confirmed"
            elif offset is not None:
                state = "found"
                x, y = place.x + offset[1], place.y + offset[0]
                moved |= (width, height) == (reference.width, reference.height)
                contradicts |= options.labview_start is not None
        states[(width, height)] = state
        for block in blocks:
            if block.software == LABVIEW and sizes[id(block)] == (width, height):
                pictures[id(block)] = Picture(width, height, x, y, reference.roi_known)

    chosen = [pictures[id(block)] for block in compared]
    x0, x1 = max(p.x for p in chosen), min(p.x + p.width for p in chosen)
    y0, y1 = max(p.y for p in chosen), min(p.y + p.height for p in chosen)
    if x1 - x0 < 2 or y1 - y0 < 2:
        raise ValueError("The LabVIEW and new-software pictures have no camera pixels in common. Use overlapping ROIs, "
                         "or give LabVIEW's first pixel with --labview-start X Y (counted from 1).")
    result = []
    for block in blocks:
        p = pictures[id(block)]
        crop = (y0 - p.y, y1 - p.y, x0 - p.x, x1 - p.x)
        covers = crop[0] >= 0 and crop[2] >= 0 and crop[1] <= p.height and crop[3] <= p.width
        result.append(replace(block, crop=crop if covers and crop != (0, p.height, 0, p.width) else None))

    labview = [pictures[id(block)] for block in compared if block.software == LABVIEW]
    new = [pictures[id(block)] for block in compared if block.software == NEW]
    area = f"X {_span(x0, x1)}, Y {_span(y0, y1)}"
    counted = "camera pixels, counted from 1" if reference.roi_known else "pixels of the new software's picture, from 1"
    same_size = len({(p.width, p.height) for p in chosen}) == 1
    checks = []
    if same_size:
        checks.append({"check": "Image size", "verdict": PASS,
                       "detail": f"both programs saved {chosen[0].height} x {chosen[0].width} (rows x columns)"})
    else:
        checks.append({"check": "Image size", "verdict": INFO,
                       "detail": f"LabVIEW {_sizes(labview)}, new software {_sizes(new)} (rows x columns). Compared: "
                                 f"the {y1 - y0} x {x1 - x0} pixels both programs saved, {area} ({counted})"})
    used = {states[sizes[id(block)]] for block in compared if block.software == LABVIEW}
    first = next(pictures[id(block)] for block in compared if block.software == LABVIEW)
    place = f"X {_span(first.x, first.x + first.width)}, Y {_span(first.y, first.y + first.height)}"
    if moved or contradicts:
        verdict, detail = FAIL, (
            f"LabVIEW's picture is {place} ({counted}), but the new software's is "
            f"X {_span(reference.x, reference.x + reference.width)}, Y {_span(reference.y, reference.y + reference.height)}"
            + (" and --labview-start says otherwise" if contradicts else "")
            + ". Set the same ROI in both programs. The checks below use the pixels both have")
    elif used == {"confirmed"}:
        verdict, detail = PASS, f"the camera's own pixel pattern fits: LabVIEW's picture is {place} ({counted})"
    elif "assumed" not in used:
        verdict, detail = INFO, (f"found with the camera's own pixel pattern: LabVIEW's picture is {place} ({counted}). "
                                 "Check that this is the ROI set in LabVIEW")
    else:
        why = "the dark pixel patterns fit nowhere near there (weak pattern, mirrored picture or another ROI)" if {b.software for b in blocks if b.kind == DARK} \
            == {LABVIEW, NEW} else "this needs a dark from each program"
        verdict, detail = NOT_CHECKED, f"LabVIEW's picture is taken as {place} ({counted}); {why}"
    checks.append({"check": "Same camera pixels", "verdict": verdict, "detail": detail})
    if any(block.crop is not None for block in result):
        notes.append(f"The programs saved different parts of the sensor. Everything below shows only the pixels both "
                     f"have: {area} ({counted}).")
    return SameArea(result, checks, " ".join(notes))
