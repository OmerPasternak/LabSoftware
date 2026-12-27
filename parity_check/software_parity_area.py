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
* The assumption is checked with the camera's own pixel pattern: every pixel has
  its own small offset, so the average pictures fit together at one place only.
  That place is used, also when it differs from the assumption. Darks are used
  if both programs have one; otherwise the light, which is smooth, is removed first.
  This is done for every single recording, in case the ROI was changed in between.
* If the pattern shows nothing, only the user can tell. The window then asks for
  LabVIEW's first pixel (:class:`LabviewStartNeeded`); without the window the
  assumption is used and the check says NOT CHECKED.

LabVIEW can have the camera write the time into the picture as readable text
("binary & ascii" timestamp): 8 pixel high characters of 0 and 65535 in the top
left corner. Those are not measured pixels, so the rows with text are left out
for both programs. The new software only writes the "binary" timestamp, 14
pixels of the first row.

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
SENSOR_SIZE = (2560, 2160)  # pco.edge 5.5: columns, rows
SEARCH_PX = 8  # how far from the assumed place the pattern is searched
FAR_SEARCH_ROWS = 64  # and how many rows away if it is not found there
_PATTERN_ROWS = 160  # rows used for the search: plenty, and fast for full-sensor images
_TEXT_WHITE = 65535  # the camera writes its text as 0 and this value
_TEXT_MIN_COLUMNS = 64  # shortest text looked for (8 characters)
_TEXT_MAX_ROWS = 16  # the text is searched in this many rows at the top (it is 8 high)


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
    first_pixel_yx: tuple[int, int] | None = None  # sensor position (from 0) of the first compared pixel, if known
    places: dict[int, str] = field(default_factory=dict)  # recording (order) -> the camera pixels it saved


class LabviewStartNeeded(Exception):
    """The files do not show which camera pixels a LabVIEW recording holds, so the user has to say it."""

    def __init__(self, block: Block, width: int, height: int, guess: tuple[int, int]) -> None:
        super().__init__(f"{block.name}: which camera pixels it holds is not known. Give LabVIEW's first pixel (X, Y).")
        self.path, self.width, self.height = block.header or block.path, width, height
        self.guess = guess  # (x, y) of the first pixel, counted from 1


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


def time_text_rows(image: np.ndarray) -> int:
    """How many rows at the top of a saved LabVIEW picture hold the camera's readable time text (0: none).

    Text pixels are exactly 0 or 65535 (or whole multiples, in a sum of
    images). A run of columns with only such values, white ones among them,
    cannot be a measured picture.
    """
    top = np.asarray(image[:_TEXT_MAX_ROWS])
    if top.shape[0] < 8 or top.shape[1] < _TEXT_MIN_COLUMNS:
        return 0
    text_like = top % _TEXT_WHITE == 0
    columns = np.concatenate([[False], text_like[:8].all(axis=0), [False]])
    edges = np.flatnonzero(np.diff(columns.astype(np.int8)))
    starts, stops = edges[::2], edges[1::2]
    if not len(starts):
        return 0
    longest = int(np.argmax(stops - starts))
    start, stop = int(starts[longest]), int(stops[longest])
    text = top[:8, start:stop]
    if stop - start < _TEXT_MIN_COLUMNS or not (text > 0).any() or not (text == 0).any():
        return 0  # too short, or an empty or saturated patch
    rows = 8
    while rows < len(top) and text_like[rows, start:stop].all():
        rows += 1
    return rows


def _block_text_rows(block: Block, options: ParityOptions) -> int:
    """:func:`time_text_rows` of the first image of a LabVIEW recording."""
    for batch in _open_labview_block(block, options).batches:
        return time_text_rows(batch[0])
    return 0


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


def _pixel_pattern(image: np.ndarray, light: bool = False) -> np.ndarray:
    """What is special about each pixel: rows, columns and the timestamp row removed, hot pixels limited.

    ``light``: the picture shows harmonics, so also take off what neighbouring pixels have in common.
    """
    pattern = np.array(image, dtype=np.float64, copy=True)
    body = pattern[1:]
    if light:
        for axis in (0, 1):
            padded = np.pad(body, [(2, 2) if a == axis else (0, 0) for a in (0, 1)], mode="reflect")
            body -= np.median(np.lib.stride_tricks.sliding_window_view(padded, 5, axis=axis), axis=-1)
    body -= np.median(body, axis=0, keepdims=True)
    body -= np.median(body, axis=1, keepdims=True)
    limit = 6 * 1.4826 * float(np.median(np.abs(body))) or 1.0
    pattern[1:] = np.clip(body, -limit, limit)
    pattern[0] = 0.0
    return pattern


def find_offset(labview: np.ndarray, new: np.ndarray, expected: tuple[int, int],
                reach: tuple[int, int] = (SEARCH_PX, SEARCH_PX), light: bool = False) -> tuple[int, int] | None:
    """``(dy, dx)`` with ``labview[y, x]`` the same camera pixel as ``new[y + dy, x + dx]``, or None.

    Correlates the pixel patterns of two average pictures at every offset within
    ``reach`` of ``expected``. None when no single place stands out.
    """
    if min(labview.shape) < 8 or min(new.shape) < 8:
        return None
    first, second = _pixel_pattern(labview, light), _pixel_pattern(new, light)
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


def _place_labview(blocks: list[Block], pictures: dict[int, Picture], reference: Picture,
                   options: ParityOptions, log=lambda text: None) -> dict[int, str]:
    """Find where every single LabVIEW recording lies on the sensor and add it to ``pictures`` (by ``id``).

    Returns how each place is known: "confirmed" (the pixel pattern fits where
    it was assumed), "found" (it fits elsewhere), "given" (entered by the
    user; the pattern shows nothing) or "assumed". Raises
    :class:`LabviewStartNeeded` instead of assuming if
    ``options.ask_labview_start`` is set and the user was not asked yet.
    """
    averages: dict[int, np.ndarray] = {}

    def average(block: Block) -> np.ndarray:
        if id(block) not in averages:
            averages[id(block)] = _average(block, options)
        return averages[id(block)]

    states: dict[int, str] = {}
    known: dict[tuple[int, int], Picture] = {}  # LabVIEW size -> place of the first recording that was found
    for block in sorted((b for b in blocks if b.software == LABVIEW), key=lambda b: b.kind != DARK):  # darks show it best
        log(f"Finding the camera pixels of {block.name} ...")
        width, height = size = _labview_size(block, options)
        start = options.labview_starts.get(size) or options.labview_start
        x = start[0] - 1 if start else reference.x if width == reference.width else 0
        y = start[1] - 1 if start else reference.y + (reference.height - height) // 2
        assumed = Picture(width, height, x, y, reference.roi_known)
        near = known.get(size, assumed)
        news = [b for b in blocks if b.software == NEW]
        partner = next((b for b in news if (b.kind == DARK) == (block.kind == DARK)), news[0])
        light = block.kind != DARK or partner.kind != DARK
        place = pictures[id(partner)]
        expected = (near.y - place.y, near.x - place.x)
        rows = SEARCH_PX + (0 if size in known else abs(reference.height - height) // 2)
        offset = None
        for reach in dict.fromkeys((rows, max(rows, min(height // 2, FAR_SEARCH_ROWS)))):  # close by first
            offset = find_offset(average(block), average(partner), expected, (reach, SEARCH_PX), light=light)
            if offset is not None:
                break
        if offset is not None:
            found = replace(assumed, x=place.x + offset[1], y=place.y + offset[0])
            known.setdefault(size, found)
            states[id(block)] = "confirmed" if found == assumed else "found"
        elif start:
            found, states[id(block)] = assumed, "given"
        elif options.ask_labview_start and size not in options.labview_starts:
            raise LabviewStartNeeded(block, width, height, (near.x + 1, near.y + 1))
        else:
            found, states[id(block)] = near, "assumed"
        pictures[id(block)] = found
    return states


def match_areas(blocks: list[Block], options: ParityOptions, compared: list[Block], log=lambda text: None) -> SameArea:
    """Give every block the camera pixels that all ``compared`` blocks have, without LabVIEW's time text.

    The other blocks (darks that are only subtracted) get the same pixels if
    they have them all. If not, they get a smaller part, so the comparison
    reports that they do not fit and does not subtract them. With one program
    only, nothing is cut.
    """
    text_rows = {id(block): _block_text_rows(block, options) for block in blocks if block.software == LABVIEW}
    text_height = max(text_rows.values(), default=0)
    if {block.software for block in compared} != {LABVIEW, NEW}:
        return SameArea(blocks, note=(
            f"The top {text_height} rows of LabVIEW's pictures hold the time as text (values 0 and 65535), so the "
            "darkest and brightest pixel below are that text.") if text_height else "")
    pictures = {id(block): _new_picture(block) for block in blocks if block.software == NEW}
    reference = next(pictures[id(block)] for block in compared if block.software == NEW)
    states = _place_labview(blocks, pictures, reference, options, log)
    notes: list[str] = []
    chosen = [pictures[id(block)] for block in compared]
    x0, x1 = max(p.x for p in chosen), min(p.x + p.width for p in chosen)
    y0, y1 = max(p.y for p in chosen), min(p.y + p.height for p in chosen)
    below_text = max(pictures[id(block)].y + text_rows[id(block)] for block in blocks if text_rows.get(id(block), 0)) \
        if text_height else 0
    both_from = y0
    cut = any((p.x, p.x + p.width, p.y, p.y + p.height) != (x0, x1, y0, y1) for p in pictures.values())
    without_text = text_height > 0 and below_text > y0
    if without_text:
        y0 = below_text
    if x1 - x0 < 2 or y1 - y0 < 2:
        raise ValueError("The LabVIEW and new-software pictures have no camera pixels in common. Use overlapping ROIs, "
                         "or give LabVIEW's first pixel with --labview-start X Y (counted from 1).")
    result = []
    for block in blocks:
        p = pictures[id(block)]
        crop = (y0 - p.y, y1 - p.y, x0 - p.x, x1 - p.x)
        crop = (max(crop[0], 0), min(crop[1], p.height), max(crop[2], 0), min(crop[3], p.width))
        if crop[1] - crop[0] < 2 or crop[3] - crop[2] < 2:
            raise ValueError(f"{block.name} holds none of the camera pixels that are compared. Take it off the list.")
        result.append(replace(block, crop=crop if crop != (0, p.height, 0, p.width) else None))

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
                                 f"the {y1 - y0} x {x1 - x0} pixels both programs saved, {area} ({counted})"
                                 + (", without LabVIEW's time text" if without_text else "")})
    recordings = [block for block in blocks if block.software == LABVIEW]
    used = {states[id(block)] for block in recordings}
    first = next(pictures[id(block)] for block in compared if block.software == LABVIEW)

    def where(picture: Picture) -> str:
        return f"X {_span(picture.x, picture.x + picture.width)}, Y {_span(picture.y, picture.y + picture.height)}"

    def names(chosen_blocks: list[Block]) -> str:
        return ", ".join(block.name for block in chosen_blocks)

    place = where(first)
    common = "The checks below use only the pixels all compared recordings have"
    changed = [block for block in recordings if (pictures[id(block)].width, pictures[id(block)].height)
               == (first.width, first.height) and pictures[id(block)] != first]
    contradicts = [block for block in recordings if options.labview_start is not None and states[id(block)] == "found"]
    unknown = [block for block in recordings if states[id(block)] == "assumed"]
    entered = [block for block in recordings if states[id(block)] == "given"]
    if changed:
        verdict, detail = FAIL, (
            f"{names(changed)} shows other camera pixels ({where(pictures[id(changed[0])])}) than the first LabVIEW "
            f"recording ({place}; {counted}): the ROI was changed in between. {common}")
    elif contradicts or ((first.width, first.height) == (reference.width, reference.height)
                         and (first.x, first.y) != (reference.x, reference.y)):
        verdict, detail = FAIL, (
            f"LabVIEW's picture is {place} ({counted}), but the new software's is {where(reference)}"
            + (" and --labview-start says otherwise" if contradicts else "")
            + f". Set the same ROI in both programs. {common}")
    elif unknown:
        verdict, detail = NOT_CHECKED, (
            f"{names(unknown)} is taken as {where(pictures[id(unknown[0])])} ({counted}); the pixel patterns fit nowhere "
            "near there (weak pattern, mirrored picture or another ROI)"
            + ("" if {b.software for b in blocks if b.kind == DARK} == {LABVIEW, NEW}
               else ". A dark from each program would show it more clearly"))
    elif entered:
        verdict, detail = INFO, (f"{names(entered)} is {where(pictures[id(entered[0])])} ({counted}), as you entered it; "
                                 "the pixel pattern is too weak to confirm it")
    elif used == {"confirmed"}:
        verdict, detail = PASS, f"the camera's own pixel pattern fits: LabVIEW's picture is {place} ({counted})"
    else:
        verdict, detail = INFO, (f"found with the camera's own pixel pattern: LabVIEW's picture is {place} ({counted}). "
                                 "Check that this is the ROI set in LabVIEW")
    checks.append({"check": "Same camera pixels", "verdict": verdict, "detail": detail})
    if without_text:
        notes.append(f"LabVIEW writes the time as text over the top {text_height} rows of its pictures. Those rows are "
                     f"left out for both programs: Y {_span(both_from, y0)}.")
    if cut:
        notes.append(f"The programs saved different parts of the sensor. Everything below shows only the pixels both "
                     f"have: {area} ({counted}).")
    elif without_text:
        notes.append(f"Everything below shows {area} ({counted}).")
    return SameArea(result, checks, " ".join(notes), (y0, x0) if reference.roi_known else None,
                    {block.order: where(pictures[id(block)]) for block in blocks})
