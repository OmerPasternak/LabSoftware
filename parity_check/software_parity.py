"""Compare plain-HHG output of the legacy LabVIEW program with the new software.

Before the new acquisition software replaces LabVIEW for plain HHG, the same
light is recorded with both programs in interleaved blocks (LabVIEW, new, new,
LabVIEW, ...). This module reads both file formats and checks that the outputs
agree to within the block-to-block scatter of the source. The lab procedure,
the manifest format and how to read the verdicts are in
``parity_check/software_parity_verification.md``.

Everything here is read-only analysis. Saved files are only read; all
arithmetic (dark subtraction, sums over harmonic windows, flips used to line
the two programs up) happens on float64 copies, never on the raw data.

Inputs
------
* New software: completed schema-2.0 ``.h5`` step files (``/images`` uint16
  ``[frame, y, x]``), one block = one file or one measurement folder.
* LabVIEW: the legacy formats the lab-PC ShowScanGUI reads: ``.bin`` images
  with a ``.txt`` (or, for TC scans, ``.tcs``) header that gives the image
  size, or ``.pic`` images each with a ``.txt`` header. The file names only
  matter for telling several recordings in one folder apart, and for the
  image order. Pixels are big-endian uint32, x fastest
  (MATLAB ``fread(fid, [width height], 'uint32', 0, 'b')``). The values are
  kept as uint32 here; values above 65535, which ShowScanGUI would saturate,
  are counted and reported.

Units: pixel values in ADU (camera counts), positions and widths in pixels
(zero-based, new-software image coordinates), fluctuation fractions and
correlations dimensionless, frame intervals in microseconds.
"""

from __future__ import annotations

import csv
import html
import json
import math
import os
import re
import warnings
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import h5py
import numpy as np

from hhg_control.safe_io import filesystem_path, unique_output
from hhg_control.camera.drivers.pco_timestamp import TIMESTAMP_PIXELS, decode_bcd_timestamp
from hhg_control.camera.analysis.hdf5_io import get_scan_metadata, iter_scan_step_frames
from hhg_control.camera.analysis.spectral import load_harmonic_regions

from .single_file import add_single_file
from .software_parity_background import (
    HOT_CHANGE, compare_darks, free_columns, light_in_picture, light_in_window, shape_of_light, where_light,
    without_row_offsets,
)

LABVIEW = "labview"
NEW = "new"
SOFTWARE_NAMES = {LABVIEW: "LabVIEW", NEW: "New software"}
SOFTWARE_COLORS = {LABVIEW: "#f47230", NEW: "#257de0"}  # colour-blind-safe pair, used in every figure
DARK = "dark"
HHG = "hhg"

PASS = "PASS"
DIFFERENT = "DIFFERENT"
FAIL = "FAIL"
INCONCLUSIVE = "INCONCLUSIVE"
NOT_CHECKED = "NOT CHECKED"
INFO = "INFO"
NOT_COMPARED = "NOT COMPARED"  # overall verdict when only one program's data were given

# Each recording is also split into this many consecutive parts. With too few
# recordings for a drift fit, the scatter between the parts is the error bar.
RECORDING_PARTS = 4

_SOFTWARE_ALIASES = {"labview": LABVIEW, "lv": LABVIEW, "old": LABVIEW, "new": NEW, "python": NEW}
_KIND_ALIASES = {"dark": DARK, "background": DARK, "bg": DARK, "hhg": HHG, "signal": HHG}
MANIFEST_COLUMNS = ("order", "software", "kind", "path", "expected_frames", "notes")

# Suggested acceptance limits. They are scientific choices: agree on them
# before the measurement and override them with --tolerances (JSON).
#   ("abs", v): the 95 % interval of new - LabVIEW must lie within +-v (metric units)
#   ("rel", v): the same, with v times the LabVIEW mean
#   ("max", v) / ("min", v): a ratio or overlap that must stay below / above v
DEFAULT_TOLERANCES: dict[str, tuple[str, float]] = {
    "dark_mean_adu": ("abs", 0.5),
    "dark_noise_adu": ("rel", 0.05),
    "harmonic_yield_adu": ("rel", 0.05),
    "total_yield_adu": ("rel", 0.05),
    "harmonic_centroid_x_px": ("abs", 0.2),
    "harmonic_width_x_px": ("abs", 0.3),
    "harmonic_centroid_y_px": ("abs", 0.5),
    "harmonic_width_y_px": ("abs", 0.5),
    "harmonic_rel_fluctuation": ("rel", 0.10),
    "total_rel_fluctuation": ("rel", 0.10),
    # One 3000-image recording fixes a lag-1 correlation only to about +-0.02 (1 sigma), so a
    # tighter limit could never pass. 0.15 is what mixing 13 % of a neighbouring frame gives.
    "harmonic_lag1_autocorrelation": ("abs", 0.15),
    "total_lag1_autocorrelation": ("abs", 0.15),
    "harmonics_above_noise": ("abs", 1.0),
    "saturated_pixel_fraction": ("abs", 1e-4),
    # TC scan (software_parity_tc.py): one value per harmonic, from a cosine fit.
    "tc_period_um": ("rel", 0.02),
    "tc_depth": ("abs", 0.05),
    "tc_shift_um": ("abs", 0.5),
    # The difference of the average darks, part by part (software_parity_background.py). Equal darks of the lab's
    # camera (2026-12-27 to 31) gave up to 0.1 for the smooth part and 0.14 for single pixels at 1 ms, 0.4 % for the
    # pattern at 1 ms and 0.9 % at 10 ms, 0.0004 px and 3 % for the hot pixels. The noise filter gave 18 % and 0.6 ADU.
    "dark_smooth_adu": ("max", 0.25),
    "dark_pixels_adu": ("max", 0.25),
    "dark_pattern_share": ("max", 0.02),
    "dark_pattern_shift_px": ("max", 0.02),
    "dark_hot_share": ("max", 0.10),
    "dark_hot_changed_share": ("max", 0.01),  # equal darks: 0.002 at 1 ms, 0.004 at 10 ms
    "pearson_matrix_ratio": ("max", 1.5),
    "hot_pixel_jaccard": ("min", 0.5),
    "lsb_fraction_difference": ("max", 0.1),
    # Raw difference against noise (software_parity_noise.py), between the harmonics.
    "beyond_noise_adu": ("max", 0.5),
    "harmonic_light_adu": ("rel", 0.05),
    "gain_ratio": ("abs", 0.1),
}

METRIC_UNITS = {
    "dark_mean_adu": "ADU",
    "dark_noise_adu": "ADU",
    "harmonic_yield_adu": "ADU/image",
    "harmonic_light_adu": "ADU/image",
    "total_yield_adu": "ADU/image",
    "harmonic_centroid_x_px": "px",
    "harmonic_width_x_px": "px",
    "harmonic_centroid_y_px": "px",
    "harmonic_width_y_px": "px",
    "harmonic_rel_fluctuation": "std/mean",
    "total_rel_fluctuation": "std/mean",
    "harmonic_lag1_autocorrelation": "r",
    "total_lag1_autocorrelation": "r",
    "harmonics_above_noise": "count",
    "saturated_pixel_fraction": "fraction",
    "tc_period_um": "µm",
    "tc_depth": "amplitude/mean",
    "tc_shift_um": "µm",
}

# Two-sided 95 % Student-t quantiles; a degree of freedom between table
# entries uses the next smaller one (a slightly wider, conservative interval).
_T975 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306,
         9: 2.262, 10: 2.228, 12: 2.179, 15: 2.131, 20: 2.086, 25: 2.060, 30: 2.042,
         40: 2.021, 60: 2.000, 120: 1.980}


# --------------------------------------------------------------------------
# Options and manifest
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class LabviewImageKind:
    """What one LabVIEW image holds: one camera frame, or the sum or mean of N.

    For ``sum``/``mean`` the new-software frames are summed/averaged in
    consecutive groups of N (on copies) so that like is compared with like.
    """

    mode: str = "single"
    frames: int = 1

    @classmethod
    def parse(cls, text: str) -> "LabviewImageKind":
        """Parse ``single``, ``sum:N`` or ``mean:N`` (N >= 2)."""
        value = str(text).strip().lower()
        if value == "single":
            return cls("single", 1)
        match = re.fullmatch(r"(sum|mean):(\d+)", value)
        if not match or int(match.group(2)) < 2:
            raise ValueError("LabVIEW image kind must be 'single', 'sum:N' or 'mean:N' with N >= 2.")
        return cls(match.group(1), int(match.group(2)))

    def describe(self) -> str:
        if self.mode == "single":
            return "one camera frame per LabVIEW image"
        return f"each LabVIEW image is the {self.mode} of {self.frames} frames"


@dataclass(frozen=True)
class ParityOptions:
    """Settings of one comparison run (see the CLI help for each)."""

    labview_image: LabviewImageKind = LabviewImageKind()
    labview_shape: tuple[int, int] | None = None  # (width, height) override
    fallback_shape: tuple[int, int] | None = None  # (width, height) if no LabVIEW header gives the size
    labview_start: tuple[int, int] | None = None  # LabVIEW's first camera pixel (x, y), counted from 1; None: found
    # The user's answers, by LabVIEW picture size (width, height): first pixel, or None for "not sure".
    labview_starts: dict[tuple[int, int], tuple[int, int] | None] = field(default_factory=dict)
    ask_labview_start: bool = False  # raise LabviewStartNeeded instead of assuming the first pixel
    trigger_rate_hz: float | None = None  # judge the image times against this external trigger; None: do not
    rows: tuple[int, int] | None = None  # zero-based half-open y range for spectra
    harmonics_path: Path | None = None
    saturation_adu: float = 65535.0
    tolerances: dict[str, tuple[str, float]] = field(default_factory=lambda: dict(DEFAULT_TOLERANCES))
    drift_model: bool = True
    batch_size: int = 16
    make_figures: bool = True
    focus: str | None = None  # "dark" or "hhg": report on that kind only (darks still get subtracted)


@dataclass(frozen=True)
class Block:
    """One measurement block: a single recording made with one program."""

    order: int
    software: str
    kind: str
    path: Path
    expected_frames: int | None = None
    notes: str = ""
    files: tuple[Path, ...] = ()  # the recording's data files, if known; else found from ``path``
    header: Path | None = None  # LabVIEW .txt/.tcs header, if known
    crop: tuple[int, int, int, int] | None = None  # (y0, y1, x0, x1) of the saved picture to compare; None: all

    @property
    def name(self) -> str:
        return f"#{self.order} {SOFTWARE_NAMES[self.software]} {self.kind}"

    @property
    def origin(self) -> tuple[int, int]:
        """(y, x) of the first compared pixel in the saved picture."""
        return (self.crop[0], self.crop[2]) if self.crop is not None else (0, 0)

    def compared_part(self, images: np.ndarray) -> np.ndarray:
        """The compared pixels of saved images ``[image, y, x]`` (a view; the input is not changed)."""
        if self.crop is None:
            return images
        y0, y1, x0, x1 = self.crop
        return images[:, y0:y1, x0:x1]

    @property
    def data_folder(self) -> Path:
        return self.path if self.path.is_dir() else self.path.parent


def read_manifest(manifest_path: str | Path) -> list[Block]:
    """Read the block list (CSV) and return the blocks in recording order.

    Columns: ``order, software, kind, path`` and optionally ``expected_frames``
    and ``notes``. Lines starting with ``#`` are comments. Relative paths start
    at the manifest's folder. At least one block of each program is required.
    """
    manifest = Path(manifest_path)
    with open(filesystem_path(manifest), newline="", encoding="utf-8-sig") as handle:
        lines = [line for line in handle if line.strip() and not line.lstrip().startswith("#")]
    reader = csv.DictReader(lines)
    columns = {str(name).strip().lower() for name in (reader.fieldnames or [])}
    missing = [name for name in ("order", "software", "kind", "path") if name not in columns]
    if missing:
        raise ValueError(f"Manifest {manifest} lacks the column(s): {', '.join(missing)}.")
    blocks: list[Block] = []
    for line_number, raw in enumerate(reader, start=2):
        row = {str(key).strip().lower(): (value or "").strip() for key, value in raw.items() if key}
        where = f"{manifest.name}, data row {line_number - 1}"
        try:
            order = int(row["order"])
        except ValueError:
            raise ValueError(f"{where}: order must be an integer, got {row['order']!r}.") from None
        software = _SOFTWARE_ALIASES.get(row["software"].lower())
        if software is None:
            raise ValueError(f"{where}: software must be 'labview' or 'new', got {row['software']!r}.")
        kind = _KIND_ALIASES.get(row["kind"].lower())
        if kind is None:
            raise ValueError(f"{where}: kind must be 'dark' or 'hhg', got {row['kind']!r}.")
        if not row["path"]:
            raise ValueError(f"{where}: path is empty.")
        path = Path(row["path"])
        if not path.is_absolute():
            path = manifest.parent / path
        if not filesystem_path(path).exists():
            raise FileNotFoundError(f"{where}: {path} does not exist.")
        expected_text = row.get("expected_frames", "")
        expected = None
        if expected_text:
            try:
                expected = int(expected_text)
            except ValueError:
                raise ValueError(f"{where}: expected_frames must be an integer.") from None
        blocks.append(Block(order, software, kind, path, expected, row.get("notes", "")))
    orders = [block.order for block in blocks]
    if len(set(orders)) != len(orders):
        raise ValueError(f"Manifest {manifest}: every block needs its own order number.")
    if not any(b.software == LABVIEW for b in blocks) or not any(b.software == NEW for b in blocks):
        raise ValueError("The manifest needs at least one LabVIEW block and one new-software block.")
    return sorted(blocks, key=lambda block: block.order)


def write_manifest_template(path: str | Path) -> Path:
    """Write an example manifest (never overwrites); return its path."""
    target = unique_output(Path(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = [("1", "labview", "dark"), ("2", "new", "dark"), ("3", "new", "dark"), ("4", "labview", "dark")]
    software_cycle = ["labview", "new", "new", "labview"]
    for index in range(8):
        rows.append((str(5 + index), software_cycle[index % 4], "hhg"))
    text = [
        "# Software parity manifest: one row per block, in the order the blocks were recorded.",
        "# software: labview or new.  kind: dark (laser blocked) or hhg (plain HHG).",
        "# path: the block's folder (LabVIEW: a folder, .txt header or .pic; new software: a",
        "#   measurement folder or .h5 file). Relative paths start at this file's folder.",
        "# expected_frames: images you asked the program to save (optional; checked exactly).",
        ",".join(MANIFEST_COLUMNS),
    ]
    for order, software, kind in rows:
        text.append(f"{order},{software},{kind},{kind}_{int(order):02d}_{software},3000,")
    with open(filesystem_path(target), "x", encoding="utf-8", newline="") as handle:
        handle.write("\n".join(text) + "\n")
    return target


# --------------------------------------------------------------------------
# LabVIEW legacy files
# --------------------------------------------------------------------------

_NUMBER = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")


def parse_labview_shape(text_path: str | Path, image_bytes: int | None = None) -> tuple[int, int]:
    """Return ``(width, height)`` in pixels from a LabVIEW ``.txt`` or ``.tcs`` header.

    Follows ShowScanGUI (``importdata(file, '_')``): the one line made only of
    2 or 3 numbers separated by ``_``; with 2 numbers they are width and
    height, with 3 the last two are. ``image_bytes`` (the size of one of the
    recording's ``.bin`` files) decides between several such lines: the size
    must fit the file. Without any such line, two neighbouring numbers that
    give exactly one image of that size are taken. Anything still ambiguous is
    an error, so pass ``labview_shape`` explicitly in that case.
    """
    path = Path(text_path)
    with open(filesystem_path(path), encoding="latin-1") as handle:
        lines = handle.read().splitlines()
    candidates = []
    for line in lines:
        fields = [item.strip() for item in line.strip().split("_")]
        if len(fields) in (2, 3) and all(_NUMBER.match(item) for item in fields):
            candidates.append(fields)
    if len(candidates) > 1 and image_bytes:
        sizes = {tuple(float(item) for item in fields[-2:]) for fields in candidates}
        fitting = [size for size in sizes if min(size) >= 1 and image_bytes % (size[0] * size[1] * 4) == 0]
        if len(fitting) == 1:
            candidates = [[f"{value:g}" for value in fitting[0]]]
    if not candidates and image_bytes:
        pairs = set()
        for line in lines:
            numbers = [int(float(text)) for text in re.findall(r"(?<![\d.])\d+(?:\.0*)?(?![\d.])", line)]
            pairs |= {pair for pair in zip(numbers, numbers[1:]) if pair[0] * pair[1] * 4 == image_bytes}
        if len(pairs) == 1:
            candidates = [[str(value) for value in pairs.pop()]]
    if len(candidates) != 1:
        raise ValueError(
            f"{path.name}: expected exactly one 'width_height' line, found {len(candidates)}; "
            "give the image size with --labview-shape WIDTH HEIGHT."
        )
    width, height = (float(item) for item in candidates[0][-2:])
    if width != int(width) or height != int(height) or width < 1 or height < 1:
        raise ValueError(f"{path.name}: image size {width} x {height} is not two positive integers.")
    return int(width), int(height)


def _natural_key(path: Path) -> list[Any]:
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", path.name)]


LABVIEW_HEADERS = (".txt", ".tcs")  # .tcs: two-colour (TC) scans


@dataclass(frozen=True)
class LabviewRecording:
    """The files of one LabVIEW recording: its images in order and its header, if any."""

    path: Path  # the folder if it holds nothing else, otherwise the header or first image
    header: Path | None
    images: tuple[Path, ...]


def _image_order(images: list[Path], stem: str) -> list[Path]:
    """Images by the number after the header's name; by natural name order if that is not a number."""
    numbers = [image.stem[len(stem):].lstrip("_") for image in images]
    if all(_NUMBER.match(number) for number in numbers) and len({float(n) for n in numbers}) == len(images):
        return [image for _, image in sorted(zip(map(float, numbers), images))]
    return sorted(images, key=_natural_key)


def _gives_size(header: Path, image: Path) -> bool:
    try:
        parse_labview_shape(header, os.path.getsize(filesystem_path(image)))
    except (OSError, ValueError):
        return False
    return True


def labview_recordings(folder: str | Path) -> list[LabviewRecording]:
    """Every LabVIEW recording directly inside ``folder``, whatever the files are called.

    ``.bin`` files named ``<header>_...`` belong to that header (the longest
    header name wins, so ``scan_2_1.bin`` belongs to ``scan_2.txt`` and
    ``scan_2.bin`` to ``scan.txt``); without such a header, any header whose
    name they start with. ``.bin`` files that match no header form one recording
    together. All ``.pic`` images form one recording.
    """
    folder = Path(folder)
    files = sorted((path for path in folder.iterdir() if path.is_file()), key=_natural_key)
    headers = [path for path in files if path.suffix.lower() in LABVIEW_HEADERS]
    claimed: dict[Path, list[Path]] = {}
    loose: list[Path] = []
    for image in (path for path in files if path.suffix.lower() == ".bin"):
        owners = [header for header in headers if image.stem.startswith(f"{header.stem}_")] \
            or [header for header in headers if image.stem.startswith(header.stem)]
        if owners:
            claimed.setdefault(max(owners, key=lambda h: (len(h.stem), h.suffix.lower() == ".tcs")), []).append(image)
        else:
            loose.append(image)
    groups: list[tuple[Path | None, list[Path]]] = [
        (header, _image_order(images, header.stem)) for header, images in claimed.items()]
    if loose:
        free = [header for header in headers if header not in claimed and _gives_size(header, loose[0])]
        groups.append((free[0] if len(free) == 1 else None, loose))
    pictures = [path for path in files if path.suffix.lower() == ".pic"]
    if pictures:
        groups.append((None, pictures))
    if len(groups) == 1:
        return [LabviewRecording(folder, groups[0][0], tuple(groups[0][1]))]
    return [LabviewRecording(header or images[0], header, tuple(images)) for header, images in groups]


def find_labview_recording(path: str | Path) -> LabviewRecording:
    """The one recording at ``path``: a folder holding just one, its header, or any of its images."""
    target = Path(path)
    if target.is_dir():
        found = labview_recordings(target)
        if not found:
            raise FileNotFoundError(f"No LabVIEW images (.bin or .pic files) in {target}.")
        if len(found) > 1:
            raise ValueError(f"{target} holds {len(found)} recordings; choose the header (.txt or .tcs) "
                             "or an image of one of them.")
        return found[0]
    if target.suffix.lower() not in (*LABVIEW_HEADERS, ".bin", ".pic"):
        raise ValueError(f"{target.name} is not a LabVIEW header (.txt, .tcs) or image (.bin, .pic).")
    recordings = labview_recordings(target.parent)
    for recording in recordings:
        if target == recording.header or target in recording.images:
            return recording
    for recording in recordings:  # scan.txt next to scan.tcs: the images belong to either
        if recording.header is not None and target.suffix.lower() in LABVIEW_HEADERS \
                and recording.header.stem.lower() == target.stem.lower():
            return replace(recording, path=target if recording.path.is_file() else recording.path, header=target)
    raise FileNotFoundError(f"No .bin files belong to {target.name}. They must be in the same folder and their names "
                            f"must start with \"{target.stem}\".")


def labview_image_size(recording: LabviewRecording, options: ParityOptions) -> tuple[int, int, str]:
    """``(width, height, note)`` in pixels: the user's size, else the header's, else the new software's."""
    if options.labview_shape is not None:
        return (*options.labview_shape, "")
    headers = [recording.header] if recording.header is not None else [
        image.with_suffix(".txt") for image in recording.images if image.suffix.lower() == ".pic"]
    problem = "it has no header"
    shapes = set()
    image_bytes = os.path.getsize(filesystem_path(recording.images[0]))
    for header in headers:
        try:
            shapes.add(parse_labview_shape(header, image_bytes))
        except (OSError, ValueError) as exc:
            problem = str(exc)
    if len(shapes) == 1:
        return (*shapes.pop(), "")
    if len(shapes) > 1:
        raise ValueError(f"{recording.path.name}: the headers give different image sizes {sorted(shapes)}.")
    if options.fallback_shape is not None:
        width, height = options.fallback_shape
        return width, height, f"image size {width} x {height} taken from the new software ({problem})"
    raise ValueError(f"{recording.path.name}: LabVIEW image size unknown ({problem}). "
                     "Give it with --labview-shape WIDTH HEIGHT.")


def check_labview_files(recording: LabviewRecording, width: int, height: int) -> int:
    """Check that every image file holds whole ``width`` x ``height`` images; return how many images there are."""
    image_bytes = width * height * 4
    total = 0
    for image in recording.images:
        size = os.path.getsize(filesystem_path(image))
        if size == 0 or size % image_bytes:
            source = recording.header.name if recording.header is not None else "the image size"
            raise ValueError(f"{image.name} does not fit {source}: {width} x {height} pixels need {image_bytes} bytes "
                             f"per image, but the file has {size}.")
        total += size // image_bytes
    return total


def read_labview_file(path: str | Path, width: int, height: int) -> np.ndarray:
    """Read one LabVIEW image file as uint32 ``[image, y, x]`` (values unchanged).

    A file normally holds one image; a whole multiple of the image size is read
    as that many images in file order. Any other size is an error.
    """
    source = Path(path)
    image_bytes = int(width) * int(height) * 4
    size = os.path.getsize(filesystem_path(source))
    if size == 0 or size % image_bytes:
        hint = " (that matches uint16 pixels)" if size == image_bytes // 2 else ""
        raise ValueError(
            f"{source.name}: {size} bytes is not a whole number of {width} x {height} "
            f"big-endian uint32 images ({image_bytes} bytes each){hint}."
        )
    raw = np.fromfile(filesystem_path(source), dtype=">u4")
    return raw.reshape(-1, int(height), int(width)).astype(np.uint32)


# --------------------------------------------------------------------------
# Reading one block
# --------------------------------------------------------------------------

@dataclass
class _Source:
    batches: Iterator[np.ndarray]
    native_single: bool
    settings: dict[str, Any]
    header_text: str
    files: list[str]
    frame_ids: list[int] | None
    problems: list[str]
    warnings: list[str]
    total_images: int  # images in the files, before any grouping into sums/means
    restarts: list[int] = field(default_factory=list)  # images at which the camera was started again
    counters_continuous: bool = True  # False: one image per motor position, so no frame-order check


_NEW_SETTINGS = ("exposure_time_s", "exposure_time_requested_s", "roi_bounds", "readout_mode",
                 "trigger_mode", "camera_model", "camera_serial", "camera_pixel_rate_hz",
                 "camera_timestamp_mode", "camera_noise_filter", "storage_compression")


def _plain(value: Any) -> Any:
    """JSON-friendly copy of an HDF5 attribute or numpy value."""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, np.ndarray):
        return [_plain(item) for item in value.tolist()]
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, np.generic):
        return value.item()
    return value


def _saved_trigger_delay(meta: dict[str, Any]) -> float | None:
    """Delay from trigger to exposure start (s) in the camera readback the new software saves, or None."""
    try:
        return float(json.loads(_plain(meta["camera_configuration_json"]))["delay time"])
    except (KeyError, TypeError, ValueError):
        return None


def interrupted_files(block: Block, files: list[Path]) -> list[Path]:
    """The ``.h5.partial`` files of this recording; in a folder shared by several runs, only those of its run."""
    runs = {path.name.split("_step_")[0] for path in files}  # <experiment>_<run id>
    return [path for path in sorted(block.data_folder.glob("*.h5.partial"))
            if block.path.is_dir() or path.name.split("_step_")[0] in runs]


def _open_new_block(block: Block, batch_size: int) -> _Source:
    files = list(block.files) or ([block.path] if block.path.is_file() else sorted(block.path.glob("*.h5")))
    if not files:
        raise FileNotFoundError(f"{block.name}: no completed .h5 files in {block.path}.")
    problems: list[str] = []
    partials = interrupted_files(block, files)
    if partials:
        problems.append(f"{len(partials)} interrupted .h5.partial file(s) in the folder")
    metas = [(path, get_scan_metadata(path)) for path in files]
    metas.sort(key=lambda item: (int(item[1].get("scan_step_index", 0)), item[0].name))
    settings: dict[str, Any] = {}
    frame_ids: list[int] = []
    ids_complete = True
    total_images = 0
    restarts: list[int] = []
    for path, meta in metas:
        shape = tuple(meta.get("dataset_shape", ()))
        if len(shape) != 3:
            raise ValueError(f"{path.name}: /images is not [frame, y, x].")
        if total_images:
            restarts.append(total_images)
        total_images += int(shape[0])
        if meta.get("dataset_dtype") != "uint16":
            problems.append(f"{path.name}: /images dtype is {meta.get('dataset_dtype')}, not uint16")
        if "complete" in meta and not bool(meta["complete"]):
            problems.append(f"{path.name}: marked incomplete")
        if "frames_written" in meta and int(meta["frames_written"]) != shape[0]:
            problems.append(f"{path.name}: frames_written {int(meta['frames_written'])} != {shape[0]} saved")
        for key in _NEW_SETTINGS:
            if key in meta:
                value = _plain(meta[key])
                if key in settings and settings[key] != value:
                    problems.append(f"setting {key} differs between the block's files")
                settings.setdefault(key, value)
        delay = _saved_trigger_delay(meta)
        if delay is not None:
            if settings.setdefault("trigger_delay_s", delay) != delay:
                problems.append("setting trigger_delay_s differs between the block's files")
        with h5py.File(filesystem_path(path), "r") as h5:
            records = h5["frame_metadata/json"][:] if "frame_metadata/json" in h5 else []
        if len(records) != shape[0]:
            ids_complete = False
            continue
        for record in records:
            text = record.decode("utf-8") if isinstance(record, bytes) else str(record)
            try:
                frame_ids.append(int(json.loads(text)["frame_id"]))
            except (ValueError, KeyError, TypeError):
                ids_complete = False
    ordered = [path for path, _ in metas]

    def batches() -> Iterator[np.ndarray]:
        for path in ordered:
            yield from iter_scan_step_frames(path, batch_size=batch_size)

    return _Source(batches(), True, settings, "", [str(path) for path in ordered],
                   frame_ids if ids_complete else None, problems, [], total_images, restarts)


def _open_labview_block(block: Block, options: ParityOptions) -> _Source:
    recording = LabviewRecording(block.path, block.header, block.files) if block.files \
        else find_labview_recording(block.path)
    images = recording.images
    width, height, size_note = labview_image_size(recording, options)
    header = recording.header or images[0].with_suffix(".txt")
    header_text = ""
    if filesystem_path(header).exists():
        with open(filesystem_path(header), encoding="latin-1") as handle:
            header_text = "\n".join(handle.read().splitlines()[:40])
    settings = {"image_width_px": width, "image_height_px": height,
                "header_file": str(header) if header_text else "none", "image_files": len(images)}
    notes = [size_note] if size_note else []
    endings = [re.search(r"(\d+)$", image.stem) for image in images]
    if header.suffix.lower() != ".tcs" and len({int(e.group(1)) for e in endings if e}) < len(images):
        notes.append("the file names do not end in different numbers, so the image order (drift, correlation of "
                     "consecutive images) is only the order of the names")
    total_images = check_labview_files(recording, width, height)
    settings["images"] = total_images

    def batches() -> Iterator[np.ndarray]:
        for image in images:
            yield read_labview_file(image, width, height)

    return _Source(batches(), options.labview_image.mode == "single", settings, header_text,
                   [str(image) for image in images], None, [], notes, total_images,
                   counters_continuous=header.suffix.lower() != ".tcs")


def _part_index(images: np.ndarray, total: int) -> np.ndarray:
    """Which consecutive part (0 .. RECORDING_PARTS-1) of a ``total``-image recording each image is in."""
    parts = min(RECORDING_PARTS, max(1, total))
    return np.minimum(images * parts // max(1, total), parts - 1)


class _PartMeans:
    """Mean image of each consecutive part of a recording (float64 sums, float32 result)."""

    def __init__(self, total: int) -> None:
        self.total = total
        self.seen = 0
        self.sums: dict[int, np.ndarray] = {}
        self.counts: dict[int, int] = {}

    def add(self, images: np.ndarray) -> None:
        index = _part_index(np.arange(self.seen, self.seen + len(images)), self.total)
        self.seen += len(images)
        for part in np.unique(index).tolist():
            chosen = images[index == part]
            self.sums[part] = self.sums.get(part, 0.0) + chosen.sum(axis=0)
            self.counts[part] = self.counts.get(part, 0) + len(chosen)

    def means(self) -> list[np.ndarray]:
        return [(self.sums[part] / self.counts[part]).astype(np.float32) for part in sorted(self.sums)]


class _Moments:
    """Per-pixel mean and sample variance, accumulated around the first image."""

    def __init__(self) -> None:
        self.count = 0
        self.shift: np.ndarray | None = None
        self.s1: np.ndarray | None = None
        self.s2: np.ndarray | None = None

    def add(self, images: np.ndarray) -> None:
        if not len(images):
            return
        if self.shift is None:
            self.shift = images[0].copy()
            self.s1 = np.zeros_like(self.shift)
            self.s2 = np.zeros_like(self.shift)
        delta = images - self.shift
        self.s1 += delta.sum(axis=0)
        self.s2 += np.square(delta).sum(axis=0)
        self.count += len(images)

    def mean(self) -> np.ndarray:
        return self.shift + self.s1 / self.count

    def variance(self) -> np.ndarray | None:
        if self.count < 2:
            return None
        return np.maximum((self.s2 - np.square(self.s1) / self.count) / (self.count - 1), 0.0)


@dataclass
class BlockSummary:
    """What one block contributes to the comparison (all values derived copies)."""

    block: Block
    native_frames: int | None
    images: int
    image_shape: tuple[int, int]
    rows: tuple[int, int]
    mean_image: np.ndarray
    variance_image: np.ndarray | None
    spectra: np.ndarray
    max_value: float
    values_above_uint16: int
    saturated_fraction: float | None
    histogram: np.ndarray | None
    integrity: dict[str, Any]
    settings: dict[str, Any]
    header_text: str
    files: list[str]
    problems: list[str]
    warnings: list[str]
    first_frame: np.ndarray  # first image in the first file, exactly as saved
    first_image: np.ndarray  # first image compared (a sum/mean of N frames when LabVIEW saves those)
    min_value: float
    part_images: list[np.ndarray]  # mean image of each consecutive part of the recording
    saved_shape: tuple[int, int]  # rows x columns in the file; ``image_shape`` is the compared part of it


def _resolve_rows(rows: tuple[int, int] | None, height: int) -> tuple[int, int]:
    if rows is None:
        return (1, height) if height > 1 else (0, height)
    start, stop = int(rows[0]), int(rows[1])
    if not 0 <= start < stop <= height:
        raise ValueError(f"Rows [{start}, {stop}) do not fit an image {height} rows high.")
    return start, stop


def _frame_integrity(counters: list[int], times_us: list[int], frames: int,
                     frame_ids: list[int] | None, restarts: list[int] | None = None) -> dict[str, Any]:
    """Gaps, repeats and reordering in the camera counter and the saved frame ids.

    Steps across ``restarts`` (the camera was started again, for example at
    the next motor position) are left out: the counter may jump there.
    """
    result: dict[str, Any] = {"frames": frames, "timestamps_decoded": len(counters)}
    result["timestamps_available"] = frames > 0 and len(counters) == frames
    inside = np.ones(max(frames - 1, 0), dtype=bool)
    inside[[start - 1 for start in restarts or []]] = False
    if result["timestamps_available"] and inside.any():
        steps = np.diff(np.asarray(counters, dtype=np.int64))[inside]
        result["counter_gaps"] = int(np.sum(steps > 1))
        result["missing_frames"] = int(np.sum(steps[steps > 1] - 1))
        result["duplicated_frames"] = int(np.sum(steps == 0))
        result["backward_steps"] = int(np.sum(steps < 0))
        intervals = np.diff(np.asarray(times_us, dtype=np.int64))[inside].astype(float)
        median = float(np.median(intervals))
        result["interval_median_us"] = median
        result["interval_max_us"] = float(np.max(intervals))
        result["interval_min_us"] = float(np.min(intervals))
        result["long_intervals"] = int(np.sum(intervals > 1.5 * median)) if median > 0 else None
        result["intervals_us"] = intervals
        result["counter_steps"] = steps
    if frame_ids is not None and len(frame_ids) == frames and frames > 1:
        id_steps = np.diff(np.asarray(frame_ids, dtype=np.int64))[inside]
        result["metadata_frame_id_irregular_steps"] = int(np.sum(id_steps != 1))
        if result["timestamps_available"]:
            offsets = np.asarray(frame_ids, dtype=np.int64) - np.asarray(counters, dtype=np.int64)
            result["metadata_matches_image_counter"] = bool(np.all(np.diff(offsets)[inside] == 0))
    return result


_PER_IMAGE = ("intervals_us", "counter_steps")  # integrity entries with one value per image, kept out of the tables

_WORKING_PIXELS = 8_000_000  # float64 working copy of at most about 64 MB at a time


def _working_chunks(batches: Iterator[np.ndarray]) -> Iterator[np.ndarray]:
    """Split read batches so a float64 copy of one piece stays small (full-sensor frames)."""
    for batch in batches:
        step = max(1, _WORKING_PIXELS // max(1, int(batch.shape[1]) * int(batch.shape[2])))
        for start in range(0, len(batch), step):
            yield batch[start:start + step]


def summarize_block(block: Block, options: ParityOptions) -> BlockSummary:
    """Read one block once and keep the derived quantities the comparison needs.

    Per-image x spectra (rows summed over ``options.rows``), the per-pixel mean
    and variance, value histogram, saturation and the camera timestamps of
    every frame are collected from copies of the saved data.
    """
    source = _open_new_block(block, options.batch_size) if block.software == NEW \
        else _open_labview_block(block, options)
    group = options.labview_image if block.software == NEW and options.labview_image.mode != "single" else None
    moments = _Moments()
    part_means = _PartMeans(source.total_images // (group.frames if group else 1))
    spectra: list[np.ndarray] = []
    first_frame: np.ndarray | None = None
    first_image: np.ndarray | None = None
    min_value = math.inf
    counters: list[int] = []
    times_us: list[int] = []
    histogram = np.zeros(0, dtype=np.int64)
    histogram_ok = source.native_single
    native = 0
    saturated = 0
    native_pixels = 0
    above_uint16 = 0
    max_value = -math.inf
    saved_shape: tuple[int, int] | None = None
    shape: tuple[int, int] | None = None
    rows: tuple[int, int] | None = None
    accumulator: np.ndarray | None = None
    in_group = 0

    def add_images(images: np.ndarray) -> None:
        nonlocal first_image
        if first_image is None:
            first_image = images[0].copy()
        moments.add(images)
        part_means.add(images)
        spectra.append(images[:, rows[0]:rows[1], :].sum(axis=1).astype(np.float32))

    for saved in _working_chunks(source.batches):
        batch = block.compared_part(saved)
        if shape is None:
            saved_shape = (int(saved.shape[1]), int(saved.shape[2]))
            shape = (int(batch.shape[1]), int(batch.shape[2]))
            rows = _resolve_rows(options.rows, shape[0])
        elif (int(saved.shape[1]), int(saved.shape[2])) != saved_shape:
            raise ValueError(f"{block.name}: image size changes inside the block.")
        if first_frame is None:
            first_frame = np.array(saved[0], copy=True)
        picture = batch[:, 1:, :] if shape[0] > 1 else batch  # row 0 holds the camera timestamp
        max_value = max(max_value, float(picture.max()))
        min_value = min(min_value, float(picture.min()))
        above_uint16 += int(np.count_nonzero(batch > 65535))
        if source.native_single:
            native += len(batch)
            native_pixels += batch.size
            saturated += int(np.count_nonzero(batch >= options.saturation_adu))
            if saved_shape[1] >= TIMESTAMP_PIXELS and source.counters_continuous:
                for frame in saved:
                    decoded = decode_bcd_timestamp(frame[0, :TIMESTAMP_PIXELS])
                    if decoded is not None:
                        counters.append(decoded[0])
                        times_us.append(decoded[1])
            if histogram_ok:
                top = int(picture.max())
                if top >= 2 ** 20:
                    histogram_ok = False
                else:
                    counts = np.bincount(picture.ravel(), minlength=top + 1)
                    if len(counts) > len(histogram):
                        counts[:len(histogram)] += histogram
                        histogram = counts
                    else:
                        histogram[:len(counts)] += counts
        frames = batch.astype(np.float64)
        if group is None:
            add_images(frames)
            continue
        for frame in frames:
            accumulator = frame.copy() if accumulator is None else accumulator + frame
            in_group += 1
            if in_group == group.frames:
                image = accumulator / group.frames if group.mode == "mean" else accumulator
                add_images(image[np.newaxis])
                accumulator, in_group = None, 0
    if shape is None or moments.count == 0:
        raise ValueError(f"{block.name}: no complete images to analyse.")
    notes = list(source.warnings)
    if in_group:
        notes.append(f"{in_group} trailing frame(s) did not fill a group of {group.frames} and were "
                        "left out of the image comparison (they are still in the saved file)")
    if above_uint16:
        notes.append(f"{above_uint16} pixel value(s) above 65535 (ShowScanGUI's reader would saturate them)")
    integrity = _frame_integrity(counters, times_us, native, source.frame_ids, source.restarts) \
        if source.native_single \
        else {"frames": None, "timestamps_available": False,
              "note": "LabVIEW images are sums/means; single-frame checks do not apply"}
    expected = block.expected_frames
    counted = native if source.native_single else moments.count
    integrity["expected_frames"] = expected
    integrity["count_matches_expected"] = None if expected is None else counted == expected
    return BlockSummary(
        block=block, native_frames=native if source.native_single else None, images=moments.count,
        image_shape=shape, rows=rows, mean_image=moments.mean(), variance_image=moments.variance(),
        spectra=np.concatenate(spectra, axis=0), max_value=max_value, values_above_uint16=above_uint16,
        saturated_fraction=(saturated / native_pixels) if source.native_single and native_pixels else None,
        histogram=histogram if histogram_ok and len(histogram) else None, integrity=integrity,
        settings=source.settings, header_text=source.header_text, files=source.files,
        problems=source.problems, warnings=notes, first_frame=first_frame, first_image=first_image,
        min_value=min_value, part_images=part_means.means(), saved_shape=saved_shape,
    )


# --------------------------------------------------------------------------
# Statistics helpers
# --------------------------------------------------------------------------

def t_quantile_975(dof: int) -> float:
    """Two-sided 95 % Student-t quantile, conservative between table entries."""
    if dof < 1:
        return math.inf
    keys = [key for key in _T975 if key <= dof]
    return _T975[max(keys)] if dof <= 120 else 1.96


def estimate_difference(orders: np.ndarray, is_new: np.ndarray, values: np.ndarray,
                        drift_model: bool = True) -> dict[str, Any]:
    """Estimate new - LabVIEW for a per-block value, removing a linear drift.

    Model (least squares over blocks): ``value = a + b * order + delta * is_new``.
    The drift term ``b`` absorbs slow laser or gas drift during the session; it
    needs at least 4 blocks. With fewer, or with ``drift_model=False``, the
    model is ``value = a + delta * is_new``. Returns delta, its standard error,
    the degrees of freedom and the model used. NaN values are left out.
    """
    orders, is_new, values = (np.asarray(item, dtype=float) for item in (orders, is_new, values))
    keep = np.isfinite(values)
    orders, is_new, values = orders[keep], is_new[keep], values[keep]
    result = {"delta": math.nan, "se": math.nan, "dof": 0, "model": "none",
              "n_labview": int(np.sum(is_new == 0)), "n_new": int(np.sum(is_new == 1))}
    if result["n_labview"] < 1 or result["n_new"] < 1:
        return result
    designs = []
    if drift_model and len(values) >= 4:
        designs.append(("linear drift", np.column_stack([np.ones_like(values), orders - orders.mean(), is_new])))
    designs.append(("no drift", np.column_stack([np.ones_like(values), is_new])))
    for name, design in designs:
        if np.linalg.matrix_rank(design) < design.shape[1]:
            continue
        coefficients, _, _, _ = np.linalg.lstsq(design, values, rcond=None)
        dof = len(values) - design.shape[1]
        result.update(delta=float(coefficients[-1]), model=name, dof=int(dof))
        if dof >= 1:
            residual = values - design @ coefficients
            sigma2 = float(residual @ residual) / dof
            covariance = sigma2 * np.linalg.inv(design.T @ design)
            result["se"] = float(math.sqrt(max(covariance[-1, -1], 0.0)))
        return result
    return result


def judge_difference(delta: float, se: float, dof: int, tolerance: float,
                     leftover: float = 0.0) -> tuple[str, float, float]:
    """Verdict for a difference: PASS, DIFFERENT or INCONCLUSIVE, plus its 95 % interval.

    ``leftover`` is what the camera alone can add (:func:`leftover_of_the_dark`); it widens the interval.

    PASS: the whole 95 % interval lies inside +-tolerance (equivalence).
    DIFFERENT: the interval excludes zero and the estimate exceeds the tolerance plus ``leftover``.
    INCONCLUSIVE: anything else (too few blocks, or too much scatter to decide).
    """
    if not math.isfinite(delta) or dof < 1 or not math.isfinite(se) or not math.isfinite(tolerance):
        return INCONCLUSIVE, math.nan, math.nan
    half = math.hypot(t_quantile_975(dof) * se, leftover)
    low, high = delta - half, delta + half
    if -tolerance <= low and high <= tolerance:
        return PASS, low, high
    if (low > 0 or high < 0) and abs(delta) > tolerance + leftover:
        return DIFFERENT, low, high
    return INCONCLUSIVE, low, high


def _part_error(values: list[float]) -> tuple[float, int]:
    """Standard error of a recording's value from its consecutive parts, and its degrees of freedom."""
    array = np.asarray([value for value in values if math.isfinite(value)], dtype=float)
    if len(array) < 2 or len(array) < len(values):
        return math.nan, 0
    return float(array.std(ddof=1) / math.sqrt(len(array))), len(array) - 1


def judge_few_recordings(values: np.ndarray, is_new: np.ndarray, errors: list[tuple[float, int]],
                         tolerance: float, drift_excluded: bool, leftover: float = 0.0) -> dict[str, Any]:
    """Compare the programs when there are too few recordings for a drift fit.

    ``delta`` is the plain difference of the program means. Its 95 % interval
    has two parts: the scatter inside each recording (``errors``: standard
    error and degrees of freedom per recording), plus half the largest
    difference between repeats of the same program. ``leftover`` counts as in
    :func:`judge_difference`. One recording per program
    says nothing about drift between recordings, so a difference beyond the
    tolerance only counts as DIFFERENT when ``drift_excluded`` is true (dark
    data, or one program recorded before and after the other).
    """
    result: dict[str, Any] = {"delta": math.nan, "ci95_low": math.nan, "ci95_high": math.nan, "dof": 0,
                              "model": "scatter inside each recording", "verdict": INCONCLUSIVE, "reason": ""}
    variance, dof, repeat, means = 0.0, 0, 0.0, []
    for flag in (0, 1):
        chosen = np.flatnonzero((is_new == flag) & np.isfinite(values))
        if not len(chosen):
            return result
        means.append(float(values[chosen].mean()))
        variance += sum(errors[i][0] ** 2 for i in chosen) / len(chosen) ** 2
        dof += sum(errors[i][1] for i in chosen)
        repeat = max(repeat, float(np.ptp(values[chosen])) / 2)
    delta = means[1] - means[0]
    result.update(delta=delta, dof=dof)
    if not math.isfinite(variance) or dof < 1 or not math.isfinite(tolerance):
        return result
    half = math.hypot(t_quantile_975(dof) * math.sqrt(variance), leftover) + repeat
    low, high = delta - half, delta + half
    result.update(ci95_low=low, ci95_high=high)
    if -tolerance <= low and high <= tolerance:
        result["verdict"] = PASS
    elif (low > 0 or high < 0) and abs(delta) > tolerance + leftover:
        if drift_excluded:
            result["verdict"] = DIFFERENT
        else:
            result["reason"] = "differs, but laser drift between the recordings could explain it"
    return result


def _quiet_nanmean(arrays: list[np.ndarray]) -> np.ndarray:
    """Element-wise mean ignoring NaN; all-NaN elements stay NaN without a warning."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.nanmean(np.stack(arrays), axis=0)


def _lag1(series: np.ndarray) -> float:
    series = np.asarray(series, dtype=float)
    if len(series) < 3 or np.std(series) == 0:
        return math.nan
    centred = series - series.mean()
    return float(np.dot(centred[:-1], centred[1:]) / np.dot(centred, centred))


def _pearson(a: np.ndarray, b: np.ndarray) -> float:
    a, b = np.ravel(a).astype(float), np.ravel(b).astype(float)
    keep = np.isfinite(a) & np.isfinite(b)
    a, b = a[keep], b[keep]
    if len(a) < 3 or np.std(a) == 0 or np.std(b) == 0:
        return math.nan
    return float(np.corrcoef(a, b)[0, 1])


def align_profiles(reference: np.ndarray, other: np.ndarray, min_overlap: float = 0.5) -> dict[str, Any]:
    """Find the flip and integer shift that best line ``other`` up with ``reference``.

    ``other`` (reversed if ``flipped``) at index j corresponds to
    ``reference`` at j + shift. The match is the Pearson correlation over the
    overlap, which must cover ``min_overlap`` of the shorter profile.
    ``identity_r`` is the correlation without flip or shift (NaN if lengths differ).
    """
    reference = np.asarray(reference, dtype=float)
    other = np.asarray(other, dtype=float)
    need = max(3, int(math.ceil(min_overlap * min(len(reference), len(other)))))
    best = {"flipped": False, "shift": 0, "r": -math.inf}
    for flipped in (False, True):
        candidate = other[::-1] if flipped else other
        for shift in range(-(len(candidate) - 1), len(reference)):
            start = max(0, shift)
            stop = min(len(reference), shift + len(candidate))
            if stop - start < need:
                continue
            r = _pearson(reference[start:stop], candidate[start - shift:stop - shift])
            if math.isfinite(r) and r > best["r"] + 1e-12:
                best = {"flipped": flipped, "shift": shift, "r": r}
    identity = _pearson(reference, other) if len(reference) == len(other) else math.nan
    best["identity_r"] = identity
    if not math.isfinite(best["r"]):
        best["r"] = math.nan
    return best


def detect_harmonic_windows(spectrum: np.ndarray, *, min_separation_px: int = 8,
                            max_harmonics: int = 40, threshold_fraction: float = 0.05) -> list[dict[str, Any]]:
    """Find harmonic peaks in a mean x spectrum and return ``[x_start, x_stop)`` windows.

    A convenience for a first look: a 5-pixel moving average (on a copy) is
    searched for local maxima above the baseline by more than 5 robust noise
    widths and ``threshold_fraction`` of the tallest peak. Windows end at the
    minimum between neighbouring peaks. For the final verification, use
    windows reviewed with ``scripts/mark_harmonic_limits.py`` instead.
    """
    values = np.asarray(spectrum, dtype=float)
    width = len(values)
    if width < 5:
        return []
    smooth = np.convolve(values, np.ones(5) / 5.0, mode="same")
    baseline = float(np.median(smooth))
    noise = 1.4826 * float(np.median(np.abs(smooth - baseline)))
    height = float(smooth.max()) - baseline
    if height <= 0:
        return []
    threshold = baseline + max(5.0 * noise, threshold_fraction * height)
    candidates = [i for i in range(1, width - 1)
                  if smooth[i] >= smooth[i - 1] and smooth[i] > smooth[i + 1] and smooth[i] > threshold]
    chosen: list[int] = []
    for index in sorted(candidates, key=lambda i: smooth[i], reverse=True):
        if all(abs(index - other) >= min_separation_px for other in chosen):
            chosen.append(index)
        if len(chosen) == max_harmonics:
            break
    peaks = sorted(chosen)
    if not peaks:
        return []
    bounds = [int(peaks[i] + np.argmin(smooth[peaks[i]:peaks[i + 1] + 1])) for i in range(len(peaks) - 1)]
    windows = []
    for number, peak in enumerate(peaks):
        left = bounds[number - 1] if number > 0 else None
        right = bounds[number] if number < len(bounds) else None  # the minimum starts the next window
        if left is None or right is None:
            level = baseline + 0.05 * (smooth[peak] - baseline)
            reach = (right - peak) if right is not None else (peak - left if left is not None else 25)
            reach = max(int(reach), 3)
            if left is None:
                left = peak
                while left > 0 and peak - left < reach and smooth[left - 1] > level:
                    left -= 1
            if right is None:
                right = peak + 1
                while right < width and right - 1 - peak < reach and smooth[right] > level:
                    right += 1
        windows.append({"label": f"P{number + 1:02d}", "x_start": int(left), "x_stop": int(right),
                        "peak_x": int(peak)})
    return windows


# --------------------------------------------------------------------------
# Comparison
# --------------------------------------------------------------------------

def _tolerance_value(options: ParityOptions, key: str, labview_mean: float) -> float:
    kind, value = options.tolerances[key]
    if kind == "rel":
        return abs(value * labview_mean) if math.isfinite(labview_mean) else math.nan
    return float(value)


def places_with_light(old: np.ndarray, new: np.ndarray, windows: list[tuple[int, int]]) -> list[np.ndarray | None]:
    """The pixels of every harmonic that hold light, from the average of both programs' pictures: the same for both."""
    free = free_columns(windows, old.shape[1])
    flat = without_row_offsets((old + new) / 2, free)
    lights = [light_in_picture(flat, first, end, free) for first, end in windows]
    return [None if light is None else where_light(light) for light in lights]


def leftover_of_the_dark(old: np.ndarray, new: np.ndarray, windows: list[tuple[int, int]],
                         where: list[np.ndarray | None]) -> list[dict[str, float]]:
    """How much the camera alone can change each harmonic from one program to the other: half of a 95 % interval.

    ``old`` and ``new`` are the programs' average pictures [row, x], each minus
    its dark; ``where`` comes from :func:`places_with_light`. Beside the
    harmonics their difference holds everything that is not light: the noise
    of all pictures, and what the camera's pixels have changed. Each harmonic
    of ``old`` is put on top of that difference at every place without light,
    and the RMS change of its counts, centre and width gives the interval.
    Recording more often does not make it smaller, because all recordings of a
    program share one dark. Places whose counts stick out from the others
    (5 sigma) are left out: they hold a harmonic too faint to be found, or
    something else that is not under this one. Empty for a harmonic with fewer
    than 5 places: then light fills the picture.
    """
    free = free_columns(windows, old.shape[1])
    flat, difference = without_row_offsets(old, free), without_row_offsets(new - old, free)
    result = []
    for (first, end), lit in zip(windows, where):
        width, changes = end - first, []
        light = light_in_picture(flat, first, end, free)
        alone = {} if light is None else shape_of_light(light, where=lit)
        for place in range(1, old.shape[1] - width, max(1, width // 2)) if alone else ():
            if not free[place:place + width].all():
                continue
            beside = free.copy()
            beside[place:place + width] = False
            camera = light_in_picture(difference, place, place + width, beside)
            if camera is not None:
                moved = shape_of_light(light + camera, where=lit)
                changes.append([moved[key] - alone[key] for key in alone])
        if changes:
            counts = np.abs(np.array(changes)[:, list(alone).index("harmonic_yield_adu")])
            usual = 1.4826 * float(np.median(counts))
            changes = [change for change, size in zip(changes, counts) if size <= 5 * usual]
        found = {}
        if len(changes) >= 5:
            half = t_quantile_975(len(changes) // 2) * np.sqrt(np.mean(np.square(changes), axis=0))  # they overlap by half
            found = {key: float(value) for key, value in zip(alone, half) if math.isfinite(value)}
        result.append(found)
    return result


def spectrum_as_drawn(mean: np.ndarray, windows: list[tuple[int, int]]) -> np.ndarray:
    """A mean x spectrum for the graph: minus the level beside the harmonics, divided by the light of all harmonics.

    Divided by the sum of the whole spectrum, equal harmonics would look different whenever the dark has drifted.
    """
    inside = [(max(0, first), min(len(mean), end)) for first, end in windows]
    beside = free_columns(inside, len(mean))
    light = sum(float(light_in_window(mean[np.newaxis], first, end, beside).sum()) for first, end in inside if first < end)
    if windows and beside.any():
        mean = mean - np.median(mean[beside])
    return mean / (light if light > 0 else np.abs(mean).sum() or 1.0)


def _programs_alternate(blocks: list[BlockSummary]) -> bool:
    """True when one program was recorded before and after the other, so drift can be told apart."""
    order = [s.block.software for s in sorted(blocks, key=lambda s: s.block.order)]
    return sum(1 for before, after in zip(order, order[1:]) if before != after) >= 2


def _parts(summary: BlockSummary) -> list[BlockSummary]:
    """The recording split into consecutive parts, each with its own spectra and mean image."""
    index = _part_index(np.arange(len(summary.spectra)), len(summary.spectra))
    return [replace(summary, spectra=summary.spectra[index == part], mean_image=image)
            for part, image in enumerate(summary.part_images)]


def _compare_metric(blocks: list[BlockSummary], values: list[float], key: str, label: str,
                    options: ParityOptions, errors: list[tuple[float, int]] | None = None,
                    drift_excluded: bool | None = None, leftover: float = 0.0) -> dict[str, Any]:
    """Compare one per-recording value between the programs and judge the difference.

    ``errors``: standard error and degrees of freedom of each value from inside
    its recording, used when there are too few recordings for a drift fit.
    ``drift_excluded``: whether laser drift can be ruled out as the cause of a
    difference (default: for darks, or when one program was recorded before
    and after the other). ``leftover``: what the camera alone can add, from
    :func:`leftover_of_the_dark`. If that fills the tolerance, the value can
    only be DIFFERENT or NOT CHECKED: it is not measured well enough to pass.
    """
    orders = np.array([summary.block.order for summary in blocks], dtype=float)
    is_new = np.array([summary.block.software == NEW for summary in blocks], dtype=float)
    array = np.asarray(values, dtype=float)
    estimate = estimate_difference(orders, is_new, array, options.drift_model)
    lv_values = array[(is_new == 0) & np.isfinite(array)]
    new_values = array[(is_new == 1) & np.isfinite(array)]
    lv_mean = float(lv_values.mean()) if len(lv_values) else math.nan
    tolerance = _tolerance_value(options, key, lv_mean)
    verdict, low, high = judge_difference(estimate["delta"], estimate["se"], estimate["dof"], tolerance, leftover)
    reason = ""
    if estimate["dof"] < 2 and errors is not None:
        if drift_excluded is None:
            drift_excluded = blocks[0].block.kind == DARK or _programs_alternate(blocks)
        few = judge_few_recordings(array, is_new, errors, tolerance, drift_excluded, leftover)
        estimate.update(delta=few["delta"], model=few["model"], dof=few["dof"])
        verdict, low, high, reason = few["verdict"], few["ci95_low"], few["ci95_high"], few["reason"]
    if verdict == INCONCLUSIVE and leftover >= tolerance > 0 and math.isfinite(low):
        verdict, reason = NOT_CHECKED, ""
    return {
        "metric": key, "label": label, "unit": METRIC_UNITS.get(key, ""),
        "labview_mean": lv_mean, "new_mean": float(new_values.mean()) if len(new_values) else math.nan,
        "delta": estimate["delta"], "ci95_low": low, "ci95_high": high, "tolerance": tolerance,
        "leftover_of_the_dark": leftover,
        "model": estimate["model"], "dof": estimate["dof"], "n_labview": estimate["n_labview"],
        "n_new": estimate["n_new"], "verdict": verdict, "reason": reason,
        "per_block": {str(summary.block.order): float(value) for summary, value in zip(blocks, array)},
    }


def _labview_sum_hint(dark_mean_row: dict[str, Any], options: ParityOptions) -> str:
    """A hint when LabVIEW's dark level is a whole multiple (>= 2) of the new one.

    That usually means each LabVIEW image is a sum of N frames while the run
    assumed single frames. Returns "" when nothing points that way.
    """
    if options.labview_image.mode != "single":
        return ""
    labview, new = dark_mean_row.get("labview_mean", math.nan), dark_mean_row.get("new_mean", math.nan)
    if not (math.isfinite(labview) and math.isfinite(new)) or new <= 0:
        return ""
    ratio = labview / new
    frames = round(ratio)
    if frames < 2 or abs(ratio - frames) > 0.05 * frames:
        return ""
    return (f"the LabVIEW dark level is {ratio:.2f} times the new one: each LabVIEW image is probably the sum "
            f"of {frames} frames. Rerun with --labview-image sum:{frames}.")


def _pooled_mean_image(summaries: list[BlockSummary]) -> np.ndarray | None:
    if not summaries:
        return None
    if len({summary.image_shape for summary in summaries}) != 1:
        return None
    weights = np.array([summary.images for summary in summaries], dtype=float)
    stack = np.stack([summary.mean_image for summary in summaries])
    return np.tensordot(weights / weights.sum(), stack, axes=1)


def _masked(image: np.ndarray) -> np.ndarray:
    """Copy with the camera timestamp pixels (row 0, columns 0-13) set to NaN."""
    copy = np.array(image, dtype=float, copy=True)
    copy[0, :TIMESTAMP_PIXELS] = np.nan
    return copy


def _pair_ratio(items: list[tuple[str, Any]], distance) -> dict[str, Any]:
    """Median distance between blocks of different programs over that of the same program."""
    between, within = [], []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            value = distance(items[i][1], items[j][1])
            if not math.isfinite(value):
                continue
            (between if items[i][0] != items[j][0] else within).append(value)
    result = {"between_median": float(np.median(between)) if between else math.nan,
              "within_median": float(np.median(within)) if within else math.nan,
              "between_pairs": len(between), "within_pairs": len(within)}
    if within and between and result["within_median"] > 0:
        result["ratio"] = result["between_median"] / result["within_median"]
    elif within and between and result["between_median"] == 0:
        result["ratio"] = 1.0
    else:
        result["ratio"] = math.nan
    return result


def _limit_verdict(value: float, options: ParityOptions, key: str) -> str:
    kind, limit = options.tolerances[key]
    if not math.isfinite(value):
        return INCONCLUSIVE
    if kind == "max":
        return PASS if value <= limit else DIFFERENT
    return PASS if value >= limit else DIFFERENT


def _hot_pixels(image: np.ndarray) -> set[tuple[int, int]]:
    finite = image[np.isfinite(image)]
    median = float(np.median(finite))
    sigma = 1.4826 * float(np.median(np.abs(finite - median)))
    limit = median + max(10.0 * sigma, 1.0)
    ys, xs = np.nonzero(np.nan_to_num(image, nan=-math.inf) > limit)
    return set(zip(ys.tolist(), xs.tolist()))


def _histogram_traits(histogram: np.ndarray) -> dict[str, float]:
    counts = np.asarray(histogram, dtype=float)
    total = counts.sum()
    cumulative = np.cumsum(counts) / total
    low = int(np.searchsorted(cumulative, 0.01))
    high = int(np.searchsorted(cumulative, 0.99))
    window = counts[low:high + 1]
    odd = counts[1::2].sum() / total
    return {"odd_value_fraction": float(odd), "p1_adu": low, "p99_adu": high,
            "unused_code_fraction": float(np.mean(window == 0)) if len(window) else math.nan}


def _apply_x_alignment(summary: BlockSummary, alignment: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, int]:
    """LabVIEW spectra and mean image flipped as found; returns (spectra, image, shift)."""
    spectra, image = summary.spectra.astype(np.float64), summary.mean_image
    if summary.block.software == LABVIEW and alignment.get("flipped"):
        spectra, image = spectra[:, ::-1], image[:, ::-1]
    shift = int(alignment.get("shift", 0)) if summary.block.software == LABVIEW else 0
    return spectra, image, shift


def _harmonic_block_metrics(summary: BlockSummary, windows: list[dict[str, Any]], dark: dict[str, Any],
                            alignment: dict[str, Any],
                            where: list[np.ndarray | None]) -> tuple[dict[tuple[str, str], float], np.ndarray]:
    """Every value of one recording that is compared, by (metric, window label), and the yields [image, window].

    ``where``: the pixels with light of every window, from :func:`places_with_light`.
    """
    spectra, image, shift = _apply_x_alignment(summary, alignment)
    flipped = summary.block.software == LABVIEW and bool(alignment.get("flipped"))
    dark_entry = dark.get(summary.block.software)
    if dark_entry is not None and dark_entry["image"].shape == summary.mean_image.shape:
        dark_image = dark_entry["image"][:, ::-1] if flipped else dark_entry["image"]
        dark_spectrum = dark_image[summary.rows[0]:summary.rows[1]].sum(axis=0)
        spectra = spectra - dark_spectrum
        image = image - dark_image
    width = spectra.shape[1]
    metrics: dict[tuple[str, str], float] = {}
    yields = np.full((len(spectra), len(windows)), np.nan)
    rows = slice(summary.rows[0], summary.rows[1])
    free = free_columns([(window["x_start"] - shift, window["x_stop"] - shift) for window in windows], width)
    flat = without_row_offsets(image[rows], free)
    for column, (window, lit) in enumerate(zip(windows, where)):
        start, stop = window["x_start"] - shift, window["x_stop"] - shift
        label = window["label"]
        if start < 0 or stop > width:
            for key in ("harmonic_yield_adu", "harmonic_centroid_x_px", "harmonic_width_x_px",
                        "harmonic_centroid_y_px", "harmonic_width_y_px", "harmonic_rel_fluctuation",
                        "harmonic_lag1_autocorrelation"):
                metrics[(key, label)] = math.nan
            continue
        per_image = light_in_window(spectra, start, stop, free).sum(axis=1)
        yields[:, column] = per_image
        mean_yield = float(per_image.mean())
        light = light_in_picture(flat, start, stop, free)
        shape = shape_of_light(flat[:, start:stop] if light is None else light, start + shift, summary.rows[0], lit)
        metrics.update({(key, label): value for key, value in shape.items()})
        metrics[("harmonic_yield_adu", label)] = mean_yield
        std = float(per_image.std(ddof=1)) if len(per_image) > 1 else math.nan
        metrics[("harmonic_rel_fluctuation", label)] = std / mean_yield if mean_yield > 0 else math.nan
        metrics[("harmonic_lag1_autocorrelation", label)] = _lag1(per_image)
    usable = np.all(np.isfinite(yields), axis=0)
    total_series = yields[:, usable].sum(axis=1) if usable.any() else np.full(len(spectra), np.nan)
    total_mean = float(np.mean(total_series))
    metrics[("total_yield_adu", "all windows")] = total_mean
    total_std = float(np.std(total_series, ddof=1)) if len(total_series) > 1 else math.nan
    metrics[("total_rel_fluctuation", "all windows")] = total_std / total_mean if total_mean > 0 else math.nan
    metrics[("total_lag1_autocorrelation", "all windows")] = _lag1(total_series)
    noise = dark_entry["window_noise"] if dark_entry is not None else None
    if noise is not None:
        count = 0
        for column, window in enumerate(windows):
            value = metrics.get(("harmonic_yield_adu", window["label"]), math.nan)
            sigma = noise.get(window["label"], math.nan)
            if math.isfinite(value) and math.isfinite(sigma) and value > 5 * max(sigma, 1e-12):
                count += 1
        metrics[("harmonics_above_noise", "count")] = float(count)
    metrics[("saturated_pixel_fraction", "all pixels")] = (
        summary.saturated_fraction if summary.saturated_fraction is not None else math.nan)
    return metrics, yields


def _leftover_by_metric(blocks: list[BlockSummary], windows: list[dict[str, Any]], dark: dict[str, Any],
                        alignment: dict[str, Any]) -> tuple[dict[tuple[str, str], float], list[np.ndarray | None]]:
    """:func:`leftover_of_the_dark` by (metric, window label), also for the total yield, and :func:`places_with_light`.

    Empty, and None for every window, if the programs' pictures do not lie on top of each other.
    """
    if len({(s.image_shape, s.rows) for s in blocks}) != 1 or alignment.get("flipped") or alignment.get("shift"):
        return {}, [None] * len(windows)
    rows = slice(*blocks[0].rows)
    old, new = (np.mean([s.mean_image[rows] for s in blocks if s.block.software == software], axis=0, dtype=float)
                - (dark[software]["image"][rows] if software in dark else 0.0) for software in (LABVIEW, NEW))
    places = [(window["x_start"], window["x_stop"]) for window in windows]
    where = places_with_light(old, new, places)
    leftover = leftover_of_the_dark(old, new, places, where)
    found = {(key, window["label"]): value for window, one in zip(windows, leftover) for key, value in one.items()}
    found[("total_yield_adu", "all windows")] = math.hypot(*(one.get("harmonic_yield_adu", 0.0) for one in leftover))
    return found, where


def dark_checks(found: dict[str, Any] | None, options: ParityOptions) -> list[dict[str, str]]:
    """Two verdicts on the difference of the darks (``found`` from ``compare_darks``): what drifts, and the pixel pattern."""
    names = ("Dark map, pixel by pixel", "Sensor pattern unchanged (darks)")
    if found is None:
        return [{"check": name, "verdict": INCONCLUSIVE, "detail": "too few images or pixels to tell"} for name in names]
    verdicts, texts = [], []
    for part, title in (("pixels", "single pixels"), ("smooth", "rows, columns and patches")):
        limit = options.tolerances[f"dark_{part}_adu"][1]
        verdicts.append(DIFFERENT if found[f"{part}_at_least"] > limit else
                        PASS if found[f"{part}_at_most"] <= limit else INCONCLUSIVE)
        texts.append(f"{title} {found[part]:.2f} (limit {limit:g})")
    checks = [{"check": names[0], "verdict": _worst(verdicts),
               "detail": f"new - LabVIEW beyond noise (ADU, RMS): {', '.join(texts)}. The whole level is "
                         f"{found['level']:+.2f}, judged as dark_mean_adu; {found['hot_pixels']} hot or cold pixels are "
                         "judged below"}]
    verdicts, texts, unknown = [], [], []
    for change, title, key, unit in (("strength", "strength", "dark_pattern_share", "%"),
                                     ("neighbours", "mixed with neighbours", "dark_pattern_share", "%"),
                                     ("shift_x", "moved in x", "dark_pattern_shift_px", "px"),
                                     ("shift_y", "moved in y", "dark_pattern_shift_px", "px"),
                                     ("hot", "height of the hot pixels", "dark_hot_share", "%")):
        if change not in found["changes"]:
            if change != "hot":
                unknown.append(title)
            continue
        size, error = found["changes"][change]
        limit = options.tolerances[key][1]
        if abs(size) - 2 * error > limit:
            verdicts.append(DIFFERENT)
        elif abs(size) + 2 * error <= limit:
            verdicts.append(PASS)
        elif abs(size) <= limit and error > limit / 4:
            unknown.append(title)  # the pattern is too weak, or the images too few
            continue
        else:
            verdicts.append(INCONCLUSIVE)
        texts.append(f"{title} {100 * size:+.1f} % (limit {100 * limit:g})" if unit == "%" else
                     f"{title} {size:+.3f} px (limit {limit:g})")
    if found["hot_pixels"]:
        limit = options.tolerances["dark_hot_changed_share"][1]
        changed, allowed = found["hot_changed"], max(3, round(limit * found["hot_pixels"]))
        verdicts.append(PASS if changed <= allowed else DIFFERENT)
        texts.append(f"{changed} of {found['hot_pixels']} hot or cold pixels changed by more than "
                     f"{100 * HOT_CHANGE:.0f} % (limit {allowed})")
    verdict = _worst(verdicts)
    if unknown:
        verdict = verdict if verdict != PASS else NOT_CHECKED
        texts.append(f"cannot be told (weak pattern or too few images): {', '.join(unknown)}")
    checks.append({"check": names[1], "verdict": verdict, "detail": "new against LabVIEW: " + ", ".join(texts)})
    return checks


def _worst(verdicts: list[str]) -> str:
    return next((verdict for verdict in (DIFFERENT, INCONCLUSIVE) if verdict in verdicts), PASS)


def _psd(series: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    """Averaged periodogram of a per-image series, frequency in cycles per image."""
    values = np.asarray(series, dtype=float)
    values = values[np.isfinite(values)]
    if len(values) < 16:
        return None
    length = min(256, (len(values) // 2) // 2 * 2)
    if length < 8:
        return None
    window = np.hanning(length)
    powers = []
    for start in range(0, len(values) - length + 1, length // 2):
        segment = values[start:start + length]
        segment = (segment - segment.mean()) * window
        powers.append(np.abs(np.fft.rfft(segment)) ** 2)
    power = np.mean(powers, axis=0)
    total = power[1:].sum()
    if total > 0:
        power = power / total
    return np.fft.rfftfreq(length), power


def focused(summaries: list[BlockSummary], options: ParityOptions) -> list[BlockSummary]:
    """The recordings the report is about: all of them, or only those of ``options.focus``."""
    return [s for s in summaries if options.focus in (None, s.block.kind)]


_DARK_MUST_MATCH = {"exposure_time_s": "exposure", "roi_bounds": "ROI", "camera_pixel_rate_hz": "pixel rate",
                    "readout_mode": "readout mode", "camera_noise_filter": "noise filter"}


def subtracted_dark_problems(darks: list[BlockSummary], light: list[Any]) -> list[str]:
    """Why the darks do not fit the light recordings of the same program (empty: they do).

    Checks the darks' own files and frame order, the image size, and, for the
    new software, exposure, ROI, pixel rate, readout mode and noise filter. ``light`` items
    need ``block``, ``saved_shape`` and ``settings``.
    """
    problems = []
    for dark in darks:
        info = dark.integrity
        found = list(dark.problems)
        lost = info.get("missing_frames", 0) + info.get("duplicated_frames", 0) + info.get("backward_steps", 0)
        if lost:
            found.append(f"{lost} missing, repeated or reordered image(s)")
        elif info.get("metadata_frame_id_irregular_steps"):  # the camera timestamp may be off
            found.append(f"{info['metadata_frame_id_irregular_steps']} irregular frame_id step(s)")
        if info.get("metadata_matches_image_counter") is False:
            found.append("frame metadata ids disagree with the in-image counter")
        if info.get("count_matches_expected") is False:
            found.append("not all requested images were saved")
        for other in (item for item in light if item.block.software == dark.block.software):
            if other.saved_shape != dark.saved_shape:
                found.append(f"image size {dark.saved_shape} instead of {other.saved_shape} (rows, columns)")
            elif other.image_shape != dark.image_shape:
                found.append("it does not hold all the camera pixels that are compared, so it is not subtracted")
            for key, label in _DARK_MUST_MATCH.items():
                mine, theirs = dark.settings.get(key), other.settings.get(key)
                same = mine == theirs or (isinstance(mine, float) and isinstance(theirs, float)
                                          and math.isclose(mine, theirs, rel_tol=1e-3))
                if mine is not None and theirs is not None and not same:
                    found.append(f"{label} {mine} instead of {theirs}")
        problems += [f"{dark.block.name}: {text}" for text in dict.fromkeys(found)]
    return problems


def unconfirmed_pixels(checks: list[dict[str, Any]]) -> str:
    """What to add to the overall verdict when nothing shows that both programs' camera pixels are the same."""
    return "camera pixels not confirmed" if any(
        check["check"] == "Same camera pixels" and check["verdict"] == NOT_CHECKED for check in checks) else ""


def labview_files_check(items: list[Any]) -> dict[str, str] | None:
    """What was read for each LabVIEW recording: its header, the image size it gives, and the image files.

    The files were already checked against that size while reading (see
    :func:`check_labview_files`). ``items`` need ``block`` and ``settings``.
    """
    labview = [item for item in items if item.block.software == LABVIEW]
    if not labview:
        return None
    without = [item for item in labview if item.settings["header_file"] == "none"]
    texts = [f"{'no header' if item in without else Path(item.settings['header_file']).name}: "
             f"{item.settings['image_width_px']} x {item.settings['image_height_px']} px, "
             f"{item.settings['image_files']} image file(s) of that size, {item.settings['images']} image(s)"
             for item in labview]
    return {"check": "LabVIEW header and image files", "verdict": INFO if without else PASS, "detail": "; ".join(texts)}


def compare_blocks(summaries: list[BlockSummary], options: ParityOptions,
                   area_checks: list[dict[str, str]] | None = None,
                   noise_results: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run every comparison on summarized blocks; return a JSON-friendly result.

    ``area_checks`` say which camera pixels are compared, from
    ``software_parity_area.match_areas``; ``noise_results`` are those of
    ``software_parity_noise.compare_noise`` per kind.
    """
    from .software_parity_filter import filter_checks  # it imports this module

    checks: list[dict[str, Any]] = []
    results: dict[str, Any] = {"checks": checks}
    by_kind = {kind: [s for s in summaries if s.block.kind == kind] for kind in (DARK, HHG)}
    filter_rows, results["filter_notes"] = filter_checks(summaries)  # also of darks that are only subtracted
    summaries = focused(summaries, options)
    programs = {s.block.software for s in summaries}

    def add_check(name: str, verdict: str, detail: str) -> None:
        checks.append({"check": name, "verdict": verdict, "detail": detail})

    # 1. Geometry --------------------------------------------------------
    shapes = {software: sorted({s.image_shape for s in summaries if s.block.software == software})
              for software in (LABVIEW, NEW)}
    geometry: dict[str, Any] = {"shapes_yx": {k: [list(v) for v in vals] for k, vals in shapes.items()}}
    same_shape = len(shapes[LABVIEW]) == 1 and shapes[LABVIEW] == shapes[NEW]
    files_check = labview_files_check(summaries)
    if files_check is not None:
        checks.append(files_check)
    if len(programs) < 2:
        add_check("Image size", NOT_CHECKED, "needs both programs")
    elif area_checks:
        checks.extend(area_checks)
    elif same_shape:
        add_check("Image size", PASS, f"both programs saved {shapes[NEW][0][0]} x {shapes[NEW][0][1]} (rows x columns)")
    else:
        add_check("Image size", FAIL, f"LabVIEW {shapes[LABVIEW]} vs new {shapes[NEW]} (rows x columns); "
                                      "set the same ROI in both programs")
    alignment = {"flipped": False, "shift": 0}
    hhg_new = [s for s in by_kind[HHG] if s.block.software == NEW]
    hhg_lv = [s for s in by_kind[HHG] if s.block.software == LABVIEW]
    if hhg_new and hhg_lv:
        profile = {}
        for software, group in ((NEW, hhg_new), (LABVIEW, hhg_lv)):
            stacks = [s.spectra.mean(axis=0) for s in group]
            profile[software] = np.mean(stacks, axis=0) if len({len(p) for p in stacks}) == 1 else stacks[0]
        found_x = align_profiles(profile[NEW], profile[LABVIEW])
        y_profiles = {}
        for software, group in ((NEW, hhg_new), (LABVIEW, hhg_lv)):
            y_profiles[software] = group[0].mean_image.sum(axis=1)
        found_y = align_profiles(y_profiles[NEW], y_profiles[LABVIEW])
        geometry["x_alignment"] = found_x
        geometry["y_alignment"] = found_y
        identity_x = (not found_x["flipped"] and found_x["shift"] == 0) or (
            math.isfinite(found_x["identity_r"]) and found_x["identity_r"] >= found_x["r"] - 0.01)
        identity_y = (not found_y["flipped"] and found_y["shift"] == 0) or (
            math.isfinite(found_y["identity_r"]) and found_y["identity_r"] >= found_y["r"] - 0.01)
        if identity_x:
            alignment = {"flipped": False, "shift": 0}
        else:
            alignment = {"flipped": bool(found_x["flipped"]), "shift": int(found_x["shift"])}
        if identity_x and identity_y and same_shape:
            add_check("Orientation and position (HHG spectra)", PASS,
                      f"spectra line up without flip or shift (x r = {found_x['identity_r']:.4f})")
        else:
            add_check("Orientation and position (HHG spectra)", FAIL,
                      f"best x match: flipped={found_x['flipped']}, shift={found_x['shift']} px "
                      f"(r = {found_x['r']:.4f}); best y match: flipped={found_y['flipped']}, "
                      f"shift={found_y['shift']} px. The harmonic comparisons below use the x match.")
    elif options.focus != DARK:
        add_check("Orientation and position (HHG spectra)", NOT_CHECKED, "needs HHG recordings from both programs")
    geometry["applied_x_alignment"] = alignment
    results["geometry"] = geometry

    # 2. Frame counts and integrity ----------------------------------------
    integrity_rows = []
    for software in (LABVIEW, NEW):
        group = [s for s in summaries if s.block.software == software]
        if not group:
            continue
        problems = []
        checked = 0
        for s in group:
            info = s.integrity
            integrity_rows.append({"block": s.block.name, **{k: v for k, v in info.items() if k not in _PER_IMAGE}})
            if info.get("count_matches_expected") is False:
                counted = s.native_frames if s.native_frames is not None else s.images
                problems.append(f"{s.block.name}: {counted} images saved, {info['expected_frames']} expected")
            problems.extend(f"{s.block.name}: {p}" for p in s.problems)
            if info.get("timestamps_available"):
                checked += 1
                bad = info.get("missing_frames", 0) + info.get("duplicated_frames", 0) + info.get("backward_steps", 0)
                if bad:
                    problems.append(f"{s.block.name}: {info.get('missing_frames', 0)} missing, "
                                    f"{info.get('duplicated_frames', 0)} duplicated, "
                                    f"{info.get('backward_steps', 0)} out-of-order frame(s) by camera counter")
            elif info.get("metadata_frame_id_irregular_steps") is not None:
                checked += 1  # timestamp off: the saved frame_id sequence is still checked
            if info.get("metadata_frame_id_irregular_steps"):
                problems.append(f"{s.block.name}: {info['metadata_frame_id_irregular_steps']} irregular "
                                "frame_id step(s) in the frame metadata")
            if info.get("metadata_matches_image_counter") is False:
                problems.append(f"{s.block.name}: frame metadata ids disagree with the in-image counter")
        name = f"Frame count and order ({SOFTWARE_NAMES[software]})"
        if problems:
            add_check(name, FAIL, "; ".join(problems))
        elif checked == len(group):
            add_check(name, PASS, f"all {len(group)} block(s): counts as expected, frame counter steps by 1")
        else:
            add_check(name, NOT_CHECKED if checked == 0 else PASS,
                      f"frame counter (camera timestamp or frame_id) available in {checked} of {len(group)} block(s); "
                      "without them missing or repeated frames cannot be seen"
                      + ("" if checked == 0 else "; no problem in the decoded ones"))
    results["integrity"] = integrity_rows

    if options.trigger_rate_hz is not None:
        from .software_parity_trigger import trigger_checks  # it imports this module

        found, results["trigger"] = trigger_checks(summaries, options.trigger_rate_hz)
        checks.extend(found)

    # 3. Settings of the new software --------------------------------------
    new_settings = [s.settings for s in summaries if s.block.software == NEW]
    differing = sorted({key for settings in new_settings for key in settings
                        if any(other.get(key) != settings.get(key) for other in new_settings)})
    results["settings"] = {
        "new": {s.block.name: s.settings for s in summaries if s.block.software == NEW},
        "labview": {s.block.name: {**s.settings, "header_text": s.header_text}
                    for s in summaries if s.block.software == LABVIEW},
    }
    if not new_settings:
        pass  # no new-software data in this session
    elif differing:
        add_check("New-software settings constant", FAIL, "differ between blocks: " + ", ".join(differing))
    else:
        add_check("New-software settings constant", PASS, "exposure, ROI, readout and timestamp mode identical in every block")
    checks.extend(filter_rows)
    above = sum(s.values_above_uint16 for s in summaries if s.block.software == LABVIEW)
    if above:
        add_check("LabVIEW values fit 16 bits", INFO, f"{above} value(s) above 65535 (sums?); "
                  "ShowScanGUI's reader saturates them, this tool keeps them")

    # 4. Dark frames --------------------------------------------------------
    metric_rows: list[dict[str, Any]] = []
    dark_info: dict[str, Any] = {}
    darks = by_kind[DARK]
    dark_entries: dict[str, Any] = {}
    for software in (LABVIEW, NEW):
        group = [s for s in darks if s.block.software == software]
        pooled = _pooled_mean_image(group)
        if pooled is None:
            continue
        noise_by_label: dict[str, float] = {}
        dark_entries[software] = {"image": pooled, "blocks": group, "window_noise": noise_by_label}
    dark_difference = None
    if set(dark_entries) == {LABVIEW, NEW} and dark_entries[LABVIEW]["image"].shape == dark_entries[NEW]["image"].shape:
        # Columns with light are judged as light: in the external trigger part, these recordings may be HHG.
        lit = ~free_columns([(first, end) for first, end, _ in ((noise_results or {}).get(DARK) or {}).get("windows", [])],
                            dark_entries[NEW]["image"].shape[1])
        dark_difference = compare_darks(*(
            [[np.where(lit, np.nan, _masked(part)).astype(np.float32) for part in s.part_images]
             for s in dark_entries[software]["blocks"]] for software in (LABVIEW, NEW)))
        dark_info["difference"] = dark_difference
    if options.focus == HHG:
        pass  # the darks have their own part; here they are only subtracted
    elif {s.block.software for s in darks} == {LABVIEW, NEW}:
        dark_values = {"dark_mean_adu": [], "dark_noise_adu": []}
        dark_errors: dict[str, list[tuple[float, int]]] = {"dark_mean_adu": [], "dark_noise_adu": []}
        for s in darks:
            masked = _masked(s.mean_image)
            dark_values["dark_mean_adu"].append(float(np.nanmean(masked)))
            noise = _masked(np.sqrt(s.variance_image)) if s.variance_image is not None else None
            dark_values["dark_noise_adu"].append(float(np.nanmedian(noise)) if noise is not None else math.nan)
            dark_errors["dark_mean_adu"].append(_part_error([float(np.nanmean(_masked(i))) for i in s.part_images]))
            # Sampling error of a median over many pixels, each a standard deviation of N images.
            dark_errors["dark_noise_adu"].append(
                (1.25 * dark_values["dark_noise_adu"][-1] / math.sqrt(2 * (s.images - 1) * masked.size),
                 s.images - 1) if s.images > 1 else (math.nan, 0))
        for key, values in dark_values.items():
            metric_rows.append(_compare_metric(darks, values, key, "whole image", options, dark_errors[key]))
        hint = _labview_sum_hint(metric_rows[-2], options)
        if hint:
            add_check("LabVIEW image kind", INFO, hint)
        if LABVIEW in dark_entries and NEW in dark_entries:
            lv_map, new_map = _masked(dark_entries[LABVIEW]["image"]), _masked(dark_entries[NEW]["image"])
            if lv_map.shape == new_map.shape:
                orientations = {"as saved": lv_map, "flip x": lv_map[:, ::-1], "flip y": lv_map[::-1, :],
                                "rotate 180": lv_map[::-1, ::-1]}
                correlations = {name: _pearson(new_map, image) for name, image in orientations.items()}
                dark_info["fixed_pattern_r"] = correlations
                identity = correlations["as saved"]
                others = [v for k, v in correlations.items() if k != "as saved" and math.isfinite(v)]
                best_other = max(others) if others else math.nan
                if math.isfinite(identity) and (not others or identity >= best_other + 0.05):
                    add_check("Orientation (dark fixed pattern)", PASS,
                              f"pixel pattern matches as saved (r = {identity:.3f}; best other {best_other:.3f})")
                elif math.isfinite(identity) and others and best_other >= identity + 0.05:
                    winner = max((k for k in correlations if k != "as saved"), key=lambda k: correlations[k])
                    add_check("Orientation (dark fixed pattern)", FAIL,
                              f"the LabVIEW pattern matches best after '{winner}' (r = {best_other:.3f} vs {identity:.3f})")
                else:
                    add_check("Orientation (dark fixed pattern)", INCONCLUSIVE,
                              "the dark pixel pattern is too weak to tell orientations apart")
                hot = {software: _hot_pixels(_masked(dark_entries[software]["image"])) for software in (LABVIEW, NEW)}
                union = hot[LABVIEW] | hot[NEW]
                jaccard = len(hot[LABVIEW] & hot[NEW]) / len(union) if union else math.nan
                dark_info["hot_pixels"] = {"labview": len(hot[LABVIEW]), "new": len(hot[NEW]), "jaccard": jaccard}
                if union:
                    add_check("Hot pixels at the same places", _limit_verdict(jaccard, options, "hot_pixel_jaccard"),
                              f"LabVIEW {len(hot[LABVIEW])}, new {len(hot[NEW])}, overlap (Jaccard) {jaccard:.2f}")
                else:
                    add_check("Hot pixels at the same places", INFO, "no hot pixels found in either program")
                checks.extend(dark_checks(dark_difference, options))
            histograms = {}
            for software in (LABVIEW, NEW):
                group = [s.histogram for s in darks if s.block.software == software]
                if group and all(h is not None for h in group):
                    size = max(len(h) for h in group)
                    total = np.zeros(size, dtype=np.int64)
                    for h in group:
                        total[:len(h)] += h
                    histograms[software] = total
            if len(histograms) == 2:
                traits = {software: _histogram_traits(h) for software, h in histograms.items()}
                dark_info["histogram_traits"] = traits
                difference = max(abs(traits[LABVIEW]["odd_value_fraction"] - traits[NEW]["odd_value_fraction"]),
                                 abs(traits[LABVIEW]["unused_code_fraction"] - traits[NEW]["unused_code_fraction"]))
                add_check("Bit depth (dark value histogram)", _limit_verdict(difference, options, "lsb_fraction_difference"),
                          f"odd values {traits[LABVIEW]['odd_value_fraction']:.3f} vs {traits[NEW]['odd_value_fraction']:.3f}, "
                          f"unused codes {traits[LABVIEW]['unused_code_fraction']:.3f} vs "
                          f"{traits[NEW]['unused_code_fraction']:.3f} (LabVIEW vs new)")
            else:
                add_check("Bit depth (dark value histogram)", NOT_CHECKED, "needs single-frame dark blocks from both programs")
            results["dark_histograms"] = {k: v for k, v in histograms.items()}
    else:
        add_check("Dark frames", NOT_CHECKED, "needs darks from both programs")
    results["dark"] = dark_info

    # 5. Raw difference against noise --------------------------------------
    from .software_parity_noise import harmonics_in, noise_checks  # it imports this module

    for kind, found in (noise_results or {}).items():
        both = len(noise_results) > 1
        for check in noise_checks(found, options):
            checks.append({**check, "check": check["check"] + (f" ({kind})" if both else "")})

    # 6. HHG ----------------------------------------------------------------
    hhg = by_kind[HHG]
    windows: list[dict[str, Any]] = []
    hhg_info: dict[str, Any] = {}
    if hhg_new and hhg_lv:
        reference_shape = hhg_new[0].image_shape
        reference = np.mean([s.spectra.mean(axis=0) for s in hhg_new if s.image_shape == reference_shape], axis=0)
        if NEW in dark_entries and dark_entries[NEW]["image"].shape == reference_shape:
            rows = hhg_new[0].rows
            reference = reference - dark_entries[NEW]["image"][rows[0]:rows[1]].sum(axis=0)
        if options.harmonics_path is not None:
            # The windows are columns of the new software's saved picture.
            payload = load_harmonic_regions(options.harmonics_path, image_shape_yx=hhg_new[0].saved_shape)
            left = hhg_new[0].block.origin[1]
            windows = [{"label": w["label"], "x_start": w["x_start"] - left, "x_stop": w["x_stop"] - left}
                       for w in payload["harmonics"]]
            outside = [w["label"] for w in windows if w["x_start"] < 0 or w["x_stop"] > reference_shape[1]]
            if outside:
                add_check("Harmonic windows inside both pictures", INFO,
                          f"left out, because LabVIEW did not save these columns: {', '.join(outside)}")
                windows = [w for w in windows if w["label"] not in outside]
            hhg_info["windows_source"] = str(options.harmonics_path)
        else:
            # The search in the average pictures copes with a sloping dark level; the one in the spectrum with
            # harmonics that fill the picture.
            lit = (noise_results or {}).get(HHG, {}).get("windows", [])
            if not lit and dark_difference is not None and not (alignment.get("flipped") or alignment.get("shift")) \
                    and {s.image_shape for s in hhg} == {dark_entries[NEW]["image"].shape}:
                # Harmonics fainter than the sensor's fixed pattern show once the darks are subtracted.
                lit = harmonics_in(np.mean([np.mean([s.mean_image for s in group], axis=0, dtype=float)
                                            - dark_entries[group[0].block.software]["image"]
                                            for group in (hhg_lv, hhg_new)], axis=0))
            left = hhg_new[0].block.origin[1]
            windows = [{"label": f"X {left + peak + 1}", "x_start": first, "x_stop": end, "peak_x": peak}
                       for first, end, peak in lit] or detect_harmonic_windows(reference)
            hhg_info["windows_source"] = "detected automatically on the average picture"
        hhg_info["windows"] = windows
        hhg_info["windows_first_column"] = hhg_new[0].block.origin[1]
        hhg_info["reference_spectrum"] = reference
        # Subtract darks from both programs or from neither, so yields compare like with like.
        hhg_darks = dark_entries if set(dark_entries) == {LABVIEW, NEW} else {}
        if hhg_darks:
            unfit = subtracted_dark_problems(darks, hhg)
            if any(s.image_shape != dark_entries[s.block.software]["image"].shape for s in hhg):
                hhg_darks = {}  # from both programs or from neither
            detail = "; ".join(unfit) if unfit else "complete, same image size and camera settings"
            if hhg_darks and not unfit and not (alignment.get("flipped") or alignment.get("shift")) \
                    and {check["verdict"] for check in dark_checks(dark_difference, options)} <= {PASS, NOT_CHECKED}:
                # The same camera pixels in both: with the same dark, its noise and drift cancel between the programs.
                shared = (dark_entries[LABVIEW]["image"] + dark_entries[NEW]["image"]) / 2
                hhg_darks = {software: {**entry, "image": shared} for software, entry in hhg_darks.items()}
                hhg_info["dark_shared"] = True
                detail += ". The two darks agree pixel by pixel, so their average is subtracted from both programs"
            add_check("Darks fit the HHG recordings", FAIL if unfit else PASS, detail)
        hhg_info["dark_subtracted"] = bool(hhg_darks)
        if not hhg_darks:
            add_check("Dark subtraction of HHG data", INFO,
                      "not applied: usable darks are missing for one or both programs. The level beside each harmonic "
                      "is taken off all the same, but not the camera's fixed pattern under it")
        for software, entry in hhg_darks.items():
            # Noise of each window sum in single dark images, for "above noise".
            spectra = []
            for s in entry["blocks"]:
                aligned, _, shift = _apply_x_alignment(s, alignment)
                spectra.append((aligned, shift))
            for window in windows:
                sums = []
                for aligned, shift in spectra:
                    start, stop = window["x_start"] - shift, window["x_stop"] - shift
                    if 0 <= start and stop <= aligned.shape[1]:
                        free = free_columns([(w["x_start"] - shift, w["x_stop"] - shift) for w in windows], aligned.shape[1])
                        values = light_in_window(aligned, start, stop, free).sum(axis=1)
                        sums.append(values - values.mean())
                values = np.concatenate(sums) if sums else np.array([])
                entry["window_noise"][window["label"]] = float(np.std(values, ddof=1)) if len(values) > 1 else math.nan
        if windows:
            leftover, where = _leftover_by_metric(hhg, windows, hhg_darks, alignment)
            per_block: list[dict[tuple[str, str], float]] = []
            yields_by_block: list[np.ndarray] = []
            for s in hhg:
                metrics, yields = _harmonic_block_metrics(s, windows, hhg_darks, alignment, where)
                per_block.append(metrics)
                yields_by_block.append(yields)
            # Few recordings: the scatter between the parts of each one gives the error bars.
            part_metrics = None
            if len(hhg) < 5:
                part_metrics = [[_harmonic_block_metrics(part, windows, hhg_darks, alignment, where)[0]
                                 for part in _parts(s)] for s in hhg]
            for (key, label), size in list(leftover.items()):  # a fluctuation is std / mean yield: it changes with the yield
                if key.endswith("_yield_adu"):
                    fluctuation = (key.replace("yield_adu", "rel_fluctuation"), label)
                    leftover[fluctuation] = size * float(np.mean([
                        m[fluctuation] / m[(key, label)] if m[(key, label)] else math.nan for m in per_block]))
            keys = sorted({key for metrics in per_block for key in metrics},
                          key=lambda item: (item[0], [w["label"] for w in windows].index(item[1])
                                            if item[1] in [w["label"] for w in windows] else -1))
            for key, label in keys:
                values = [metrics.get((key, label), math.nan) for metrics in per_block]
                measured = {s.block.software for s, v in zip(hhg, values) if math.isfinite(v)}
                if measured != {LABVIEW, NEW}:
                    continue  # e.g. saturation, unknown for LabVIEW sums
                errors = None
                if part_metrics is not None:
                    errors = [_part_error([part.get((key, label), math.nan) for part in parts])
                              for parts in part_metrics]
                metric_rows.append(_compare_metric(hhg, values, key, label, options, errors,
                                                   leftover=leftover.get((key, label), 0.0)))

            def correlation_matrix(yields: np.ndarray) -> np.ndarray | None:
                usable = np.all(np.isfinite(yields), axis=0)
                if usable.sum() < 2 or len(yields) < 3:
                    return None
                with np.errstate(invalid="ignore", divide="ignore"):
                    matrix = np.full((len(windows), len(windows)), np.nan)
                    index = np.flatnonzero(usable)
                    matrix[np.ix_(index, index)] = np.corrcoef(yields[:, usable].T)
                return matrix

            matrices = [(s.block.software, matrix) for s, yields in zip(hhg, yields_by_block)
                        if (matrix := correlation_matrix(yields)) is not None]
            if matrices:
                def matrix_distance(a, b):
                    off = ~np.eye(a.shape[0], dtype=bool)
                    return float(np.nanmean(np.abs(a[off] - b[off])))
                ratio = _pair_ratio(matrices, matrix_distance)
                images = min(len(yields) for yields in yields_by_block)
                if not ratio["within_pairs"]:  # one recording per program: compare parts of the recordings
                    images //= RECORDING_PARTS
                    pieces = [(s.block.software, matrix) for s, yields in zip(hhg, yields_by_block)
                              for part in range(RECORDING_PARTS)
                              if (matrix := correlation_matrix(
                                  yields[_part_index(np.arange(len(yields)), len(yields)) == part])) is not None]
                    ratio = _pair_ratio(pieces, matrix_distance)
                # So much do two correlations r from this many images differ by chance, on average: less if r is close to 1.
                middle = _quiet_nanmean([matrix for _, matrix in matrices])
                room = 1 - np.square(middle[~np.eye(len(middle), dtype=bool)])
                chance = math.sqrt(4 / (math.pi * max(1, images))) * float(np.nanmean(room)) if np.isfinite(room).any() else 0.0
                hhg_info["pearson_matrix"] = {**ratio, "by_chance": chance}
                hhg_info["pearson_mean"] = {
                    software: _quiet_nanmean([m for sw, m in matrices if sw == software])
                    for software in (LABVIEW, NEW) if any(sw == software for sw, _ in matrices)}
                verdict = _limit_verdict(ratio["ratio"], options, "pearson_matrix_ratio")
                detail = (f"mean absolute difference in r between programs {ratio['between_median']:.4f} vs within one "
                          f"program {ratio['within_median']:.4f} (ratio {ratio['ratio']:.2f})")
                if verdict == DIFFERENT and ratio["between_median"] <= 3 * chance:
                    verdict = PASS if ratio["between_median"] <= 1.5 * chance else INCONCLUSIVE
                    detail += f"; with {images} images, chance alone gives {chance:.3f} on average, and up to {3 * chance:.3f}"
                add_check("Harmonic-harmonic correlations", verdict, detail)
            psd = {}
            for software in (LABVIEW, NEW):
                curves = []
                for s, yields in zip(hhg, yields_by_block):
                    if s.block.software != software:
                        continue
                    usable = np.all(np.isfinite(yields), axis=0)
                    if usable.any():
                        found = _psd(yields[:, usable].sum(axis=1))
                        if found is not None:
                            curves.append(found)
                lengths = {len(f) for f, _ in curves}
                if curves and len(lengths) == 1:
                    frequency = curves[0][0]
                    power = np.mean([p for _, p in curves], axis=0)
                    peak = int(np.argmax(power[1:]) + 1) if len(power) > 1 else 0
                    psd[software] = {"frequency_cycles_per_image": frequency, "power": power,
                                     "peak_frequency": float(frequency[peak])}
            hhg_info["psd"] = psd
            if len(psd) == 2:
                add_check("Fluctuation spectrum (total yield)", INFO,
                          f"strongest component at {psd[LABVIEW]['peak_frequency']:.4f} (LabVIEW) and "
                          f"{psd[NEW]['peak_frequency']:.4f} (new) cycles per image. Compare the curves in psd.png: "
                          "a sharp line in only one program points to a timing or frame-order problem")
            hhg_info["block_metrics"] = [
                {"block": s.block.name, **{f"{k}|{label}": v for (k, label), v in metrics.items()}}
                for s, metrics in zip(hhg, per_block)]
        else:
            add_check("Harmonic windows", FAIL, "no harmonics found; pass reviewed windows with --harmonics")
    elif options.focus != DARK:
        add_check("HHG comparison", NOT_CHECKED, "needs HHG recordings from both programs")
    results["hhg"] = hhg_info

    # Light of each harmonic, background taken off; also when a "dark" turns out to contain light.
    for kind, found in (noise_results or {}).items():
        lights = {order: values for order, _, values in found.get("light", [])}
        blocks = [s for s in by_kind[kind] if s.block.order in lights]
        named = [{"label": name, "x_start": first, "x_stop": end}
                 for name, (first, end, _) in zip(found["names"], found["windows"])]
        leftover = _leftover_by_metric(blocks, named, {}, {})[0] if blocks else {}  # this light has no dark subtracted
        for number, name in enumerate(found["names"] if blocks else []):
            values = [lights[s.block.order][number] for s in blocks]
            metric_rows.append(_compare_metric(
                blocks, [value for value, _, _ in values], "harmonic_light_adu", name, options,
                [(error, dof) for _, error, dof in values], drift_excluded=_programs_alternate(blocks),
                leftover=leftover.get(("harmonic_yield_adu", name), 0.0)))

    # Metric verdicts -------------------------------------------------------
    results["metrics"] = metric_rows
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in metric_rows:
        groups.setdefault(row["metric"], []).append(row)
    for metric, rows in groups.items():
        # A value that cannot be measured well enough here is named, but does not decide.
        verdicts = [row["verdict"] for row in rows if row["verdict"] != NOT_CHECKED]
        faint = [row["label"] for row in rows if row["verdict"] == NOT_CHECKED]
        if DIFFERENT in verdicts:
            verdict = DIFFERENT
        elif verdicts and all(v == PASS for v in verdicts):
            verdict = PASS
        else:
            verdict = INCONCLUSIVE
        labels = [f"{row['label']} ({row['verdict']})" for row in rows if row["verdict"] not in (PASS, NOT_CHECKED)]
        detail = f"{len(rows)} value(s); " + (
            "not passing: " + ", ".join(labels[:8]) if labels else "none can be measured well enough" if not verdicts
            else f"{len(verdicts)} within tolerance" if faint else "all within tolerance")
        if faint:
            detail += f"; too faint for this limit, so not checked: {', '.join(faint[:8])}"
        reasons = sorted({row["reason"] for row in rows if row["reason"]})
        if reasons:
            detail += ". " + "; ".join(reasons)
        add_check(f"Metric {metric}", verdict, detail)

    verdicts = [check["verdict"] for check in checks]
    compared = [kind for kind in (DARK, HHG) if options.focus in (None, kind)
                and {s.block.software for s in by_kind[kind]} == {LABVIEW, NEW}]
    results["scope"] = "" if options.focus is not None else {
        (DARK, HHG): "", (DARK,): "darks only, HHG not compared yet",
        (HHG,): "HHG only, no darks from both programs"}.get(
            tuple(compared), "no dark or HHG recordings from both programs to compare")
    unchecked = [software for software, row in results.get("trigger", {}).items() if row.get("follows") is None]
    if unchecked and not results["scope"]:
        results["scope"] = "trigger timing not checked for " + " and ".join(SOFTWARE_NAMES[s] for s in unchecked)
    results["scope"] = "; ".join(filter(None, (results["scope"], unconfirmed_pixels(checks))))
    if FAIL in verdicts or DIFFERENT in verdicts:
        overall = DIFFERENT if len(programs) == 2 else FAIL
    elif not compared:
        overall = NOT_COMPARED
    elif INCONCLUSIVE in verdicts:
        overall = INCONCLUSIVE
    else:
        overall = PASS
    results["overall"] = overall
    return results


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def _json_ready(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_ready(item) for item in value]
    if isinstance(value, np.ndarray):
        return _json_ready(value.tolist())
    if isinstance(value, np.generic):
        return _json_ready(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, Path):
        return str(value)
    return value


def _fmt(value: Any, digits: int = 4) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        if not math.isfinite(value):
            return "-"
        return f"{value:.{digits}g}"
    return str(value)


def _write_figures(summaries: list[BlockSummary], results: dict[str, Any], folder: Path,
                   options: ParityOptions) -> list[str]:
    from matplotlib.figure import Figure  # no pyplot: works without a display

    folder.mkdir(parents=True, exist_ok=True)
    colors = SOFTWARE_COLORS
    written: list[str] = []

    def save(figure, name):
        path = folder / name
        figure.savefig(filesystem_path(path), dpi=120)
        written.append(name)

    darks = [s for s in summaries if s.block.kind == DARK]
    maps = {software: _pooled_mean_image([s for s in darks if s.block.software == software]) for software in (LABVIEW, NEW)}
    if options.focus != HHG and maps[LABVIEW] is not None and maps[NEW] is not None \
            and maps[LABVIEW].shape == maps[NEW].shape:
        figure = Figure(figsize=(14, 4), constrained_layout=True)
        axes = figure.subplots(1, 3)
        lv, new = _masked(maps[LABVIEW]), _masked(maps[NEW])
        low, high = np.nanpercentile(np.concatenate([lv.ravel(), new.ravel()]), [1, 99])
        for axis, image, title in ((axes[0], lv, "LabVIEW dark mean"), (axes[1], new, "New dark mean")):
            shown = axis.imshow(image, origin="upper", aspect="auto", vmin=low, vmax=high, interpolation="nearest")
            axis.set_title(title)
            figure.colorbar(shown, ax=axis, label="ADU")
        difference = new - lv
        limit = float(np.nanpercentile(np.abs(difference), 99)) or 1.0
        shown = axes[2].imshow(difference, origin="upper", aspect="auto", cmap="coolwarm", vmin=-limit, vmax=limit,
                               interpolation="nearest")
        axes[2].set_title("New - LabVIEW")
        figure.colorbar(shown, ax=axes[2], label="ADU")
        for axis in axes:
            axis.set_xlabel("x (px)")
            axis.set_ylabel("y (px)")
        save(figure, "dark_maps.png")
    histograms = results.get("dark_histograms", {})
    if histograms:
        figure = Figure(figsize=(8, 4), constrained_layout=True)
        axis = figure.subplots()
        for software, histogram in histograms.items():
            counts = np.asarray(histogram, dtype=float)
            traits = _histogram_traits(counts)
            low, high = max(0, traits["p1_adu"] - 10), traits["p99_adu"] + 10
            axis.step(np.arange(low, min(high, len(counts))), counts[low:min(high, len(counts))] / counts.sum(),
                      where="mid", color=colors[software], label=SOFTWARE_NAMES[software])
        axis.set_xlabel("pixel value (ADU)")
        axis.set_ylabel("fraction of pixels")
        axis.set_title("Dark value histogram")
        axis.legend()
        save(figure, "dark_histograms.png")
    hhg = results.get("hhg", {})
    if hhg.get("dark_shared"):
        maps = dict.fromkeys(maps, (maps[LABVIEW] + maps[NEW]) / 2)
    windows = hhg.get("windows", [])
    hhg_blocks = [s for s in summaries if s.block.kind == HHG]
    alignment = results.get("geometry", {}).get("applied_x_alignment", {})
    if hhg_blocks:
        figure = Figure(figsize=(11, 4.5), constrained_layout=True)
        axis = figure.subplots()
        for s in hhg_blocks:
            spectra, _, shift = _apply_x_alignment(s, alignment)
            mean = spectra.mean(axis=0)
            dark_map = maps.get(s.block.software)
            if hhg.get("dark_subtracted") and dark_map is not None and dark_map.shape == s.mean_image.shape:
                if s.block.software == LABVIEW and alignment.get("flipped"):
                    dark_map = dark_map[:, ::-1]
                mean = mean - dark_map[s.rows[0]:s.rows[1]].sum(axis=0)
            drawn = spectrum_as_drawn(mean, [(w["x_start"] - shift, w["x_stop"] - shift) for w in windows])
            axis.plot(np.arange(len(mean)) + shift, drawn, color=colors[s.block.software], lw=0.8, alpha=0.7)
        for number, window in enumerate(windows):
            axis.axvspan(window["x_start"] - 0.5, window["x_stop"] - 0.5, color="0.85" if number % 2 else "0.93",
                         zorder=0)
            axis.text((window["x_start"] + window["x_stop"] - 1) / 2, 1.0, window["label"], fontsize=7,
                      ha="center", va="bottom", transform=axis.get_xaxis_transform())
        axis.plot([], [], color=colors[LABVIEW], label="LabVIEW blocks")
        axis.plot([], [], color=colors[NEW], label="New-software blocks")
        axis.set_xlabel("x (px, new-software coordinates)")
        axis.set_ylabel(f"mean spectrum{' - dark' if hhg.get('dark_subtracted') else ''} - level beside,\n"
                        "/ light of all harmonics")
        axis.set_title("Mean x spectra per block (shaded: harmonic windows)", pad=14)
        axis.legend()
        save(figure, "hhg_mean_spectra.png")
    rows = [row for row in results.get("metrics", []) if row["metric"] == "harmonic_yield_adu"]
    if rows:
        strongest = sorted(rows, key=lambda row: -(row["labview_mean"] if math.isfinite(row["labview_mean"]) else 0))[:6]
        figure = Figure(figsize=(11, 4.5), constrained_layout=True)
        axis = figure.subplots()
        order_to_software = {str(s.block.order): s.block.software for s in summaries}
        for number, row in enumerate(strongest):
            orders = sorted(row["per_block"], key=int)
            values = np.array([row["per_block"][o] for o in orders], dtype=float)
            reference = np.nanmean(values) or 1.0
            axis.plot([int(o) for o in orders], values / reference, color="0.6", lw=0.8)
            for o, v in zip(orders, values):
                axis.plot(int(o), v / reference, "o", color=colors[order_to_software[o]], ms=5)
            axis.annotate(row["label"], (int(orders[-1]), values[-1] / reference), fontsize=8)
        axis.plot([], [], "o", color=colors[LABVIEW], label="LabVIEW")
        axis.plot([], [], "o", color=colors[NEW], label="New software")
        axis.set_xlabel("block order (recording sequence)")
        axis.set_ylabel("yield / its session mean")
        axis.set_title("Harmonic yield per block: drift and program differences")
        axis.legend()
        save(figure, "harmonic_yields_vs_order.png")
    metric_names = ["harmonic_centroid_x_px", "harmonic_yield_adu", "harmonic_rel_fluctuation", "harmonic_width_y_px"]
    present = [name for name in metric_names if any(row["metric"] == name for row in results.get("metrics", []))]
    if present:
        figure = Figure(figsize=(12, 3 * len(present)), constrained_layout=True)
        axes = np.atleast_1d(figure.subplots(len(present), 1))
        for axis, name in zip(axes, present):
            rows = [row for row in results["metrics"] if row["metric"] == name]
            x = np.arange(len(rows))
            delta = np.array([row["delta"] for row in rows], dtype=float)
            low = np.array([row["ci95_low"] for row in rows], dtype=float)
            high = np.array([row["ci95_high"] for row in rows], dtype=float)
            tolerance = np.array([row["tolerance"] for row in rows], dtype=float)
            if name == "harmonic_yield_adu":
                base = np.array([abs(row["labview_mean"]) or 1.0 for row in rows], dtype=float)
                delta, low, high, tolerance = delta / base, low / base, high / base, tolerance / base
                axis.set_ylabel("(new - LabVIEW) / LabVIEW")
            else:
                axis.set_ylabel(f"new - LabVIEW ({METRIC_UNITS.get(name, '')})")
            axis.errorbar(x, delta, yerr=[np.nan_to_num(delta - low), np.nan_to_num(high - delta)], fmt="o", capsize=3)
            axis.fill_between(x, -tolerance, tolerance, color="tab:green", alpha=0.15, step="mid", label="tolerance")
            axis.axhline(0, color="0.5", lw=0.8)
            axis.set_xticks(x)
            axis.set_xticklabels([row["label"] for row in rows], rotation=90, fontsize=7)
            axis.set_title(f"{name}: difference with 95 % interval")
        save(figure, "harmonic_differences.png")
    means = hhg.get("pearson_mean", {})
    if len(means) == 2:
        figure = Figure(figsize=(14, 4.5), constrained_layout=True)
        axes = figure.subplots(1, 3)
        for axis, (title, matrix, cmap, limits) in zip(axes, (
                ("LabVIEW", means[LABVIEW], "coolwarm", (-1, 1)), ("New software", means[NEW], "coolwarm", (-1, 1)),
                ("New - LabVIEW", means[NEW] - means[LABVIEW], "coolwarm", (-0.2, 0.2)))):
            shown = axis.imshow(matrix, cmap=cmap, vmin=limits[0], vmax=limits[1], interpolation="nearest")
            axis.set_title(f"{title}: harmonic Pearson r")
            labels = [w["label"] for w in windows]
            axis.set_xticks(range(len(labels)))
            axis.set_xticklabels(labels, rotation=90, fontsize=6)
            axis.set_yticks(range(len(labels)))
            axis.set_yticklabels(labels, fontsize=6)
            figure.colorbar(shown, ax=axis)
        save(figure, "harmonic_correlations.png")
    psd = hhg.get("psd", {})
    if psd:
        figure = Figure(figsize=(9, 4), constrained_layout=True)
        axis = figure.subplots()
        for software, entry in psd.items():
            axis.semilogy(entry["frequency_cycles_per_image"][1:], entry["power"][1:], color=colors[software],
                          label=SOFTWARE_NAMES[software])
        axis.set_xlabel("frequency (cycles per image)")
        axis.set_ylabel("normalized power")
        axis.set_title("Fluctuation spectrum of the total harmonic yield")
        axis.legend()
        save(figure, "psd.png")
    summaries = focused(summaries, options)
    intervals = {software: np.concatenate([s.integrity["intervals_us"] for s in summaries
                                           if s.block.software == software and "intervals_us" in s.integrity])
                 for software in (LABVIEW, NEW)
                 if any(s.block.software == software and "intervals_us" in s.integrity for s in summaries)}
    if intervals:
        figure = Figure(figsize=(9, 4), constrained_layout=True)
        axis = figure.subplots()
        for software, values in intervals.items():
            axis.hist(values, bins=100, histtype="step", color=colors[software], label=SOFTWARE_NAMES[software])
        axis.set_yscale("log")
        axis.set_xlabel("interval between frames (µs, camera clock)")
        axis.set_ylabel("count")
        axis.set_title("Frame intervals from the in-image camera timestamp")
        axis.legend()
        save(figure, "frame_intervals.png")
    return written


_VERDICT_MEANING = {
    PASS: "every check agrees within its tolerance.",
    DIFFERENT: "at least one check found a real difference, or failed outright.",
    INCONCLUSIVE: "nothing failed, but some differences are too uncertain to call. The raw look still stands on its own.",
    FAIL: "a check on this program's own files failed.",
    NOT_COMPARED: "there is nothing to compare yet. The raw look shows what was recorded.",
}


def _markdown(summaries: list[BlockSummary], results: dict[str, Any], options: ParityOptions,
              source: list[str], figures: list[str], notes: list[str], raw: list[str], title: str) -> str:
    overall, scope = results["overall"], results["scope"]
    lines = [
        f"# LabVIEW vs new software: {title}", "",
        f"## Overall verdict: **{overall}**" + (f" ({scope})" if scope and overall != NOT_COMPARED else ""), "",
        f"{overall}: {_VERDICT_MEANING[overall]}", "",
    ]
    if notes:
        lines += ["Notes on the recordings:", ""] + [f"- {note}" for note in notes] + [""]
    lines += raw
    lines += ["## Checks", "", "| Check | Verdict | Detail |", "| --- | --- | --- |"]
    for check in results["checks"]:
        lines.append(f"| {check['check']} | **{check['verdict']}** | {check['detail'].replace('|', '/')} |")
    lines += ["", "## Blocks", "",
              "| Order | Program | Kind | Frames | Images compared | Size (rows x cols) | Camera pixels saved | Max value | "
              "Path | Notes |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    places = results.get("camera_pixels", {})
    for s in summaries:
        lines.append(f"| {s.block.order} | {SOFTWARE_NAMES[s.block.software]} | {s.block.kind} | "
                     f"{_fmt(s.native_frames)} | {s.images} | {s.saved_shape[0]} x {s.saved_shape[1]} | "
                     f"{places.get(s.block.order, '-')} | {_fmt(s.max_value, 6)} | `{s.block.path}` | {s.block.notes.replace('|', '/')} |")
    block_warnings = [f"{s.block.name}: {w}" for s in summaries for w in s.warnings]
    if block_warnings:
        lines += ["", "Warnings:", ""] + [f"- {w}" for w in block_warnings]
    lines += ["", "## Frame integrity", "",
              "| Block | Frames | Expected | Timestamps decoded | Missing | Duplicated | Out of order | Median interval (µs) | Max interval (µs) |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for row in results["integrity"]:
        lines.append(f"| {row['block']} | {_fmt(row.get('frames'))} | {_fmt(row.get('expected_frames'))} | "
                     f"{_fmt(row.get('timestamps_decoded'))} | {_fmt(row.get('missing_frames'))} | "
                     f"{_fmt(row.get('duplicated_frames'))} | {_fmt(row.get('backward_steps'))} | "
                     f"{_fmt(row.get('interval_median_us'), 6)} | {_fmt(row.get('interval_max_us'), 6)} |")
    lines += ["", "## Camera settings", ""]
    if results["settings"]["new"]:
        lines += ["New software (read back from the camera, per block):", ""]
    for name, settings in results["settings"]["new"].items():
        lines.append(f"- {name}: " + ", ".join(f"{k} = {v}" for k, v in settings.items()))
    if results["settings"]["labview"]:
        lines += ["", "LabVIEW (from the .txt header; compare by eye with the new software's values):", ""]
    for name, settings in results["settings"]["labview"].items():
        lines.append(f"- {name}: {settings['image_width_px']} x {settings['image_height_px']} px, "
                     f"{settings['image_files']} file(s), header `{settings['header_file']}`")
    first_header = next((s.header_text for s in summaries if s.block.software == LABVIEW and s.header_text), "")
    if first_header:
        lines += ["", "First LabVIEW header (up to 40 lines):", "", "```text", first_header, "```"]
    hhg = results.get("hhg", {})
    if hhg.get("windows"):
        lines += ["", "## Harmonic windows", "", f"Source: {hhg['windows_source']}. Zero-based, half-open, "
                  "new-software x pixels.", "", "| Label | x_start | x_stop |", "| --- | --- | --- |"]
        left = hhg["windows_first_column"]
        lines += [f"| {w['label']} | {w['x_start'] + left} | {w['x_stop'] + left} |" for w in hhg["windows"]]
        lines += ["", "In every image, the level beside each harmonic (a straight line between the nearest columns without "
                  "light on both sides) is taken off" + (", after the dark" if hhg["dark_subtracted"] else "") + ". In the "
                  "average pictures, every row also has its own offset. A dark that drifts or flickers is therefore not "
                  "counted as light. Position and width use the pixels with more than 5 % of the harmonic's peak, the same "
                  "ones for both programs."]
    if results["metrics"]:
        lines += ["", "## Metrics (new - LabVIEW)", "",
                  "The 95 % interval must lie inside the tolerance for PASS. With 5 or more recordings of a kind it "
                  "comes from a fit that removes a linear drift over the session; with fewer, from the scatter "
                  "inside each recording plus the difference between repeats. For the harmonics it also holds what "
                  "the camera alone can change, measured where the pictures have no light. NOT CHECKED: the "
                  "harmonic is so faint that this alone is as large as the tolerance.", "",
                  "| Metric | Label | Unit | LabVIEW mean | New mean | Difference | 95 % interval | Tolerance | Blocks (LV/new) | Verdict |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for row in results["metrics"]:
        lines.append(f"| {row['metric']} | {row['label']} | {row['unit']} | {_fmt(row['labview_mean'])} | "
                     f"{_fmt(row['new_mean'])} | {_fmt(row['delta'])} | [{_fmt(row['ci95_low'])}, "
                     f"{_fmt(row['ci95_high'])}] | ±{_fmt(row['tolerance'])} | {row['n_labview']}/{row['n_new']} | "
                     f"{row['verdict']} |")
    if figures:
        lines += ["", "## Figures of the checks", ""] + [f"![{name}](figures/{name})" for name in figures]
    lines += [
        "", "## How this report was made", "",
        f"- Created: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        *[f"- {line}" for line in source],
        f"- LabVIEW images: {options.labview_image.describe()}",
        f"- Spectra sum rows: {'1 to the last row (row 0 holds the camera timestamp)' if options.rows is None else f'[{options.rows[0]}, {options.rows[1]})'}",
        f"- Drift model (5 or more recordings of a kind): {'linear drift removed' if options.drift_model else 'off'}",
        f"- Saturation level: {options.saturation_adu:g} ADU",
    ]
    lines += ["", "## Not covered by this report", "",
              "- The analysis chain (old vs new ShowScanGUI on the same files): see "
              "parity_check/software_parity_verification.md.", ""]
    return "\n".join(lines)


_VERDICT_CLASSES = {PASS: "pass", FAIL: "fail", DIFFERENT: "fail", INCONCLUSIVE: "warn",
                    NOT_CHECKED: "muted", INFO: "muted"}
_HTML_STYLE = """
body { font-family: Segoe UI, Arial, sans-serif; margin: 24px auto; max-width: 1200px; padding: 0 16px; color: #222; }
table { border-collapse: collapse; margin: 8px 0 16px; font-size: 13px; }
th, td { border: 1px solid #ccc; padding: 4px 8px; text-align: left; vertical-align: top; }
th { background: #f0f0f0; }
td.pass, h2.pass { background: #dff3e0; } td.fail, h2.fail { background: #f9d6d5; }
td.warn, h2.warn { background: #fdf0c8; } td.muted { color: #666; }
h2.pass, h2.fail, h2.warn { padding: 6px 10px; }
code { background: #f4f4f4; padding: 0 3px; }
pre { background: #f4f4f4; padding: 8px; overflow-x: auto; }
figure { margin: 16px 0; } figure img { max-width: 100%; border: 1px solid #ddd; }
"""


def _inline_html(text: str) -> str:
    """Escape ``text`` and turn the report's Markdown ``**bold**`` and ```code``` into HTML."""
    escaped = html.escape(text, quote=False)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)


def markdown_report_to_html(markdown: str, title: str = "Parity report") -> str:
    """Render the report's simple Markdown as one HTML page that shows the figures.

    Handles only what :func:`_markdown` writes: headings, ``- `` lists, pipe
    tables, ``![name](path)`` images and fenced code blocks. Table cells and
    the overall-verdict heading are coloured by verdict.
    """
    body: list[str] = []
    table: list[list[str]] = []
    in_list = in_code = False

    def flush() -> None:
        nonlocal in_list, table
        if in_list:
            body.append("</ul>")
            in_list = False
        if table:
            header, *rows = table
            body.append("<table><tr>" + "".join(f"<th>{_inline_html(cell)}</th>" for cell in header) + "</tr>")
            for row in rows:
                cells = []
                for cell in row:
                    css = _VERDICT_CLASSES.get(cell.replace("**", "").strip())
                    cells.append(f'<td class="{css}">' if css else "<td>")
                    cells[-1] += _inline_html(cell) + "</td>"
                body.append("<tr>" + "".join(cells) + "</tr>")
            body.append("</table>")
            table = []

    for line in markdown.splitlines():
        stripped = line.strip()
        if in_code:
            if stripped.startswith("```"):
                body.append("</pre>")
                in_code = False
            else:
                body.append(html.escape(line, quote=False))
            continue
        if stripped.startswith("```"):
            flush()
            body.append("<pre>")
            in_code = True
            continue
        if stripped.startswith("|"):
            if in_list:
                flush()
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if not all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
                table.append(cells)
            continue
        if table:
            flush()
        heading = re.match(r"(#{1,6}) (.*)", stripped)
        image = re.fullmatch(r"!\[([^\]]*)\]\(([^)]+)\)", stripped)
        if heading:
            flush()
            level, text = len(heading.group(1)), heading.group(2)
            verdict = next((v for v in (PASS, DIFFERENT, INCONCLUSIVE, FAIL)
                            if text.startswith(f"Overall verdict: **{v}**")), None)
            css = f' class="{_VERDICT_CLASSES[verdict]}"' if verdict else ""
            body.append(f"<h{level}{css}>{_inline_html(text)}</h{level}>")
        elif image:
            flush()
            name, source = image.group(1), image.group(2)
            caption = Path(name).stem.replace("_", " ")
            body.append(f"<figure><figcaption><b>{html.escape(caption)}</b></figcaption>"
                        f'<img src="{html.escape(source)}" alt="{html.escape(name)}"></figure>')
        elif stripped.startswith("- "):
            if not in_list:
                body.append("<ul>")
                in_list = True
            body.append(f"<li>{_inline_html(stripped[2:])}</li>")
        elif stripped:
            flush()
            body.append(f"<p>{_inline_html(stripped)}</p>")
        else:
            flush()
    flush()
    if in_code:
        body.append("</pre>")
    return ("<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\">"
            f"<title>{html.escape(title)}</title><style>{_HTML_STYLE}</style></head><body>\n"
            + "\n".join(body) + "\n</body></html>\n")


def default_report_folder(parent: str | Path, part: str = "") -> Path:
    """A new ``parity_report_[<part>_]<UTC time>`` folder name inside ``parent`` (not created here)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return unique_output(Path(parent) / f"parity_report_{part}{'_' if part else ''}{stamp}")


def check_report_folder(output: Path, data_folders: list[Path]) -> None:
    """Refuse a report folder that is not empty or lies inside a recording's data."""
    if filesystem_path(output).exists() and any(filesystem_path(output).iterdir()):
        raise FileExistsError(f"Output folder {output} is not empty; choose a new one.")
    absolute = Path(os.path.abspath(output))
    for folder in data_folders:
        root = Path(os.path.abspath(folder))
        if absolute == root or root in absolute.parents:
            raise ValueError(f"Output folder {output} lies inside the data folder {folder}; "
                             "put the report outside the data folders.")


def write_report_pages(output: Path, report: str, title: str) -> None:
    """Write the Markdown report and the same as one HTML page; never overwrites."""
    with open(filesystem_path(output / "report.md"), "x", encoding="utf-8") as handle:
        handle.write(report)
    with open(filesystem_path(output / "report.html"), "x", encoding="utf-8") as handle:
        handle.write(markdown_report_to_html(report, title))


def write_results_json(output: Path, stored: dict[str, Any]) -> None:
    """Write every number of the report as JSON (MATLAB: jsondecode); never overwrites."""
    with open(filesystem_path(output / "results.json"), "x", encoding="utf-8") as handle:
        json.dump(_json_ready(stored), handle, indent=2, ensure_ascii=False)


def run_parity_comparison(manifest_path: str | Path, output_dir: str | Path | None = None,
                          options: ParityOptions | None = None, log=print) -> dict[str, Any]:
    """Read every block in the manifest, compare the programs and write the report.

    The report folder defaults to ``parity_report_<UTC time>`` next to the
    manifest; see :func:`run_parity_blocks` for what it holds. It also gets one
    zip with everything (:mod:`parity_check.single_file`).
    """
    manifest = Path(manifest_path)
    blocks = read_manifest(manifest)
    output = Path(output_dir) if output_dir is not None else default_report_folder(manifest.parent)
    results = run_parity_blocks(blocks, output, options, source=[f"Manifest: `{manifest}`"], log=log)
    add_single_file(output, log=log)
    return results


def run_parity_blocks(blocks: list[Block], output_dir: str | Path, options: ParityOptions | None = None, *,
                      source: list[str] | None = None, notes: list[str] | None = None,
                      title: str = "plain HHG", log=print) -> dict[str, Any]:
    """Compare blocks (already in recording order) and write the report folder.

    Writes ``report.html`` (open in a browser: the raw look first, then the
    checks and all figures), ``report.md``, ``raw_look.h5`` (arrays behind the
    raw pictures), ``results.json``, ``harmonic_windows.json`` (HHG only) and
    ``figures/*.png`` into ``output_dir``, which must be new or empty and may
    not lie inside a block's data. ``source`` lines say where the blocks came from and
    ``notes`` are warnings about the block list; both go to the top of the
    report. Returns the results dictionary, including ``overall``,
    ``output_dir`` and ``report_html``.
    """
    options = options or ParityOptions()
    source = list(source or [])
    notes = list(notes or [])
    output = Path(output_dir)
    check_report_folder(output, [block.data_folder for block in blocks])
    from .software_parity_area import match_areas  # these import this module
    from .software_parity_motor import motor_lines, motor_positions
    from .software_parity_noise import compare_noise, noise_lines, stored_noise, write_noise_figures
    from .software_parity_raw import raw_look_lines, write_raw_arrays, write_raw_figures

    area = match_areas(blocks, options, [b for b in blocks if options.focus in (None, b.kind)], log)
    if area.note:
        notes.append(area.note)
        log(area.note)
    summaries = []
    for block in area.blocks:
        log(f"Reading {block.name}: {block.path}")
        summaries.append(summarize_block(block, options))
    log("Comparing ...")
    shown = focused(summaries, options)
    kinds = [kind for kind in (DARK, HHG) if any(s.block.kind == kind for s in shown)]
    noise = {kind: found for kind in kinds if (found := compare_noise(shown, kind, area.first_pixel_yx)) is not None}
    results = compare_blocks(summaries, options, area.checks, noise)
    results["camera_pixels"] = area.places
    for note in results["filter_notes"]:
        notes.append(note)
        log(note)
    filesystem_path(output).mkdir(parents=True, exist_ok=True)
    raw_figures = write_raw_figures(shown, output / "figures") if options.make_figures else []
    figures = _write_figures(summaries, results, output / "figures", options) if options.make_figures else []
    write_raw_arrays(shown, output / "raw_look.h5")
    raw = [line for kind, found in noise.items() for line in noise_lines(
        found, kind, write_noise_figures(found, kind, output / "figures") if options.make_figures else [])]
    raw += raw_look_lines(shown, raw_figures)
    if options.trigger_rate_hz is not None:
        from .software_parity_trigger import trigger_lines, write_trigger_figure

        trigger_figures = write_trigger_figure(shown, output / "figures") if options.make_figures else []
        raw = trigger_lines(results["trigger"], options.trigger_rate_hz, trigger_figures) + raw
    motor = motor_positions(shown)
    report = _markdown(summaries, results, options, source, figures, notes, motor_lines(motor) + raw, title)
    write_report_pages(output, report, f"{title}: {results['overall']}")
    stored = {"motor_position": motor,  # first, to be found at a glance
              **{key: value for key, value in results.items() if key not in ("dark_histograms", "filter_notes")}}
    stored["noise"] = {kind: stored_noise(found) for kind, found in noise.items()}
    stored["source"] = source
    stored["notes"] = notes
    stored["options"] = {"labview_image": options.labview_image.describe(), "rows": options.rows,
                         "saturation_adu": options.saturation_adu, "drift_model": options.drift_model,
                         "tolerances": options.tolerances,
                         "harmonics_path": str(options.harmonics_path) if options.harmonics_path else None}
    stored["blocks"] = [{"order": s.block.order, "software": s.block.software, "kind": s.block.kind,
                         "path": str(s.block.path), "notes": s.block.notes, "native_frames": s.native_frames,
                         "images": s.images, "image_shape_yx": list(s.saved_shape),
                         "compared_y0_y1_x0_x1": s.block.crop, "files": s.files,
                         "problems": s.problems, "warnings": s.warnings} for s in summaries]
    write_results_json(output, stored)
    if results.get("hhg", {}).get("windows"):
        with open(filesystem_path(output / "harmonic_windows.json"), "x", encoding="utf-8") as handle:
            left = results["hhg"]["windows_first_column"]  # back to columns of the new software's saved picture
            json.dump(_json_ready({"source": results["hhg"]["windows_source"], "harmonics": [
                {key: value + left if key in ("x_start", "x_stop", "peak_x") else value for key, value in w.items()}
                for w in results["hhg"]["windows"]]}), handle, indent=2)
    results["output_dir"] = str(output)
    results["report_html"] = str(output / "report.html")
    log(f"Overall verdict: {results['overall']}")
    log(f"Report: {output / 'report.html'}")
    return results


def load_tolerances(path: str | Path | None) -> dict[str, tuple[str, float]]:
    """Defaults updated from a JSON file: ``{"name": value}`` or ``{"name": ["abs"|"rel"|"max"|"min", value]}``."""
    tolerances = dict(DEFAULT_TOLERANCES)
    if path is None:
        return tolerances
    with open(filesystem_path(Path(path)), encoding="utf-8") as handle:
        payload = json.load(handle)
    for key, value in payload.items():
        if key not in tolerances:
            raise ValueError(f"Unknown tolerance {key!r}; known: {', '.join(sorted(tolerances))}.")
        if isinstance(value, (int, float)):
            tolerances[key] = (tolerances[key][0], float(value))
        elif isinstance(value, list) and len(value) == 2 and value[0] in ("abs", "rel", "max", "min"):
            tolerances[key] = (str(value[0]), float(value[1]))
        else:
            raise ValueError(f"Tolerance {key!r} must be a number or [kind, value].")
    return tolerances
