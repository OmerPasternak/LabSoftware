"""TC scan part of the LabVIEW vs new-software check.

A TC (two-colour) scan is one image, or one set of images, per TC motor
position. This module reads the scans of both programs, shows them raw next to
each other, and compares what must not depend on the program:

* the motor positions, the scan direction and the image size;
* the oscillation of every harmonic with the motor position: its period, its
  depth (amplitude / mean) and its position along the axis.

Files
-----
* New software: one ``.h5`` per motor position. The position is the commanded
  ``motor_setpoint_mm``; the readback before each recording is checked too.
* LabVIEW: one ``.bin`` per motor position with a ``.tcs`` header. The motor
  position exists only in the file name, read as ShowScanGUI does: the number
  between the scan's name and the last 14 characters. If that fails, the
  number that has a decimal point and differs from file to file is used. If no
  position is found, the scans are compared by step number.

Everything is read-only and works on copies. One LabVIEW image may be a single
image, a sum or an average: the period, depth and shift do not depend on that.
Units: motor positions in mm, periods and shifts in µm of motor travel, pixel
values in ADU, depth dimensionless.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import h5py
import numpy as np

from hhg_control.safe_io import filesystem_path
from hhg_control.camera.drivers.pco_timestamp import TIMESTAMP_PIXELS, decode_bcd_timestamp
from hhg_control.camera.analysis.hdf5_io import get_scan_metadata, iter_scan_step_frames
from .software_parity import (
    _NEW_SETTINGS,
    DARK,
    DIFFERENT,
    FAIL,
    INCONCLUSIVE,
    INFO,
    LABVIEW,
    NEW,
    NOT_CHECKED,
    NOT_COMPARED,
    PASS,
    SOFTWARE_NAMES,
    Block,
    LabviewRecording,
    ParityOptions,
    _VERDICT_MEANING,
    _compare_metric,
    _fmt,
    _frame_integrity,
    _plain,
    _resolve_rows,
    align_profiles,
    check_labview_files,
    check_report_folder,
    detect_harmonic_windows,
    find_labview_recording,
    interrupted_files,
    labview_files_check,
    labview_image_size,
    read_labview_file,
    subtracted_dark_problems,
    unconfirmed_pixels,
    summarize_block,
    write_report_pages,
    write_results_json,
)
from .software_parity_background import free_columns, light_in_window
from .software_parity_raw import GraphPair, _hand_check_lines, _limits, _show, draw_graph_pairs, draw_images

POSITION_TOLERANCE_MM = 0.0005  # commanded positions agree within half of the smallest step used (0.001 mm)
MIN_STEPS = 10
SIGNIFICANCE = 5.0  # an oscillation counts when its amplitude is this many standard errors


@dataclass
class ScanSummary:
    """One TC scan, sorted by motor position (all values derived copies)."""

    block: Block
    positions_mm: np.ndarray | None  # commanded; None if LabVIEW's file names hold no position
    position_source: str
    readback_mm: np.ndarray | None  # new software: position read just before each recording
    direction: int  # +1 or -1: how the position changed with time; 0 if unknown
    images_per_step: list[int]
    image_shape: tuple[int, int]  # rows x columns compared
    saved_shape: tuple[int, int]  # rows x columns in the files
    spectra: np.ndarray  # [position, x]: rows summed, average image of that position
    first_image: np.ndarray  # average image at the first position
    first_frame: np.ndarray  # first image in the first file, exactly as saved
    mean_image: np.ndarray
    min_value: float
    max_value: float
    files: list[str]
    settings: dict[str, Any] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    counters_checked: bool = False
    arrival_tolerance_mm: float = 0.0  # new software: how close the motor had to get

    @property
    def name(self) -> str:
        return self.block.path.name if self.block.path.is_dir() else self.block.path.stem


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------

def positions_from_names(stems: Sequence[str], header_stem: str = "") -> tuple[np.ndarray | None, str]:
    """Motor positions (mm) from LabVIEW file names without extension, and how they were found.

    First ShowScanGUI's rule: the text after ``<header_stem>_`` without its
    last 14 (older files: 10) characters. Otherwise the numbers in the names
    are compared: the position is the one with a decimal point that is
    different in every file, evenly spaced ones first. Returns None when no
    such number exists; plain counters (0, 1, 2) are not taken for positions.
    """
    rests = [stem[len(header_stem):].lstrip("_") if header_stem and stem.startswith(header_stem) else stem
             for stem in stems]
    number = re.compile(r"\d+(?:\.\d+)?")

    def usable(texts: Sequence[str]) -> np.ndarray | None:
        if not all(number.fullmatch(text) for text in texts) or not any("." in text for text in texts):
            return None
        values = np.array([float(text) for text in texts])
        return values if len(np.unique(values)) == len(values) else None

    for tail in (14, 10, 0):
        values = usable([rest[:-tail] if tail else rest for rest in rests])
        if values is not None:
            return values, "file names"
    fields = [number.findall(rest) for rest in rests]
    if len({len(item) for item in fields}) != 1:
        return None, "not found"
    candidates = []
    for column in zip(*fields):
        values = usable(column)
        if values is not None:
            steps = np.diff(np.sort(values))
            uneven = float(np.max(np.abs(steps - np.median(steps))) / np.median(steps)) if len(steps) else 0.0
            candidates.append((uneven, len(candidates), values))
    if not candidates:
        return None, "not found"
    return min(candidates, key=lambda item: item[:2])[2], "the number that changes in the file names"


def _direction(positions: np.ndarray | None, times: np.ndarray) -> int:
    """+1 if the position rises with time, -1 if it falls, 0 if the times cannot tell."""
    if positions is None or len(positions) < 3 or len(np.unique(times)) < len(times) / 2:
        return 0
    r = np.corrcoef(positions, np.argsort(np.argsort(times, kind="stable")))[0, 1]
    return int(np.sign(r)) if abs(r) > 0.9 else 0


def _read_labview_scan(block: Block, options: ParityOptions, tick) -> ScanSummary:
    recording = LabviewRecording(block.path, block.header, block.files) if block.files \
        else find_labview_recording(block.path)
    width, height, note = labview_image_size(recording, options)
    total_images = check_labview_files(recording, width, height)
    images = list(recording.images)
    header_stem = recording.header.stem if recording.header is not None else ""
    positions, source = positions_from_names([image.stem for image in images], header_stem)
    times = np.array([os.path.getmtime(filesystem_path(image)) for image in images])
    if positions is not None:
        order = np.argsort(positions)
        images, positions, times = [images[i] for i in order], positions[order], times[order]
    spectra, counts, total, first_image, first_frame = [], [], 0.0, None, None
    low, high = math.inf, -math.inf
    for index, path in enumerate(images):
        tick(f"{block.name}: position {index + 1} of {len(images)}")
        saved = read_labview_file(path, width, height)
        data = block.compared_part(saved)
        image = data.mean(axis=0, dtype=np.float64)
        if first_image is None:
            first_image, first_frame = image, saved[0]
            rows = _resolve_rows(options.rows, image.shape[0])
        spectra.append(image[rows[0]:rows[1]].sum(axis=0))
        counts.append(len(data))
        total += image
        picture = data[:, 1:] if data.shape[1] > 1 else data
        low, high = min(low, float(picture.min())), max(high, float(picture.max()))
    return ScanSummary(
        block, positions, source, None, _direction(positions, times), counts, first_image.shape, (height, width),
        np.stack(spectra), first_image, first_frame, total / len(images), low, high, [str(path) for path in images],
        {"image_width_px": width, "image_height_px": height, "image_files": len(images), "images": total_images,
         "header_file": str(recording.header) if recording.header else "none"},
        notes=[note] if note else [])


def _read_new_scan(block: Block, options: ParityOptions, tick) -> ScanSummary:
    files = list(block.files) or sorted(block.path.glob("*.h5"))
    steps = sorted(((path, get_scan_metadata(path)) for path in files),
                   key=lambda item: (int(item[1].get("scan_step_index", 0)), item[0].name))
    problems: list[str] = []
    if interrupted_files(block, files):
        problems.append("an interrupted .h5.partial file belongs to this scan")

    def attribute(name: str) -> np.ndarray | None:
        values = [meta.get(name) for _, meta in steps]
        return None if None in values else np.array([float(_plain(value)) for value in values])

    positions, source = attribute("motor_setpoint_mm"), "motor_setpoint_mm in the files"
    if positions is None:
        positions, source = attribute("scan_parameter_value"), "scan parameter in the files"
    if positions is None or len(np.unique(positions)) < len(positions):
        positions, source = None, "not found"
    readback = attribute("motor_position_before_acquisition_mm")
    direction = _direction(positions, np.arange(len(steps), dtype=float))
    moved = [index + 1 for index, (_, meta) in enumerate(steps) if bool(meta.get("motor_drift_exceeded", False))]
    if moved:
        problems.append(f"the motor moved or could not be read while recording step(s) {', '.join(map(str, moved[:10]))}")
    numbered = list(enumerate(steps))  # keep the step number of the scan for the messages
    if positions is not None:  # read from the lowest position up, as the LabVIEW files are
        order = np.argsort(positions)
        numbered, positions = [numbered[i] for i in order], positions[order]
        readback = readback[order] if readback is not None else None
    settings: dict[str, Any] = {}
    spectra, counts, first_image, first_frame, total = [], [], None, None, None
    low, high = math.inf, -math.inf
    checked = 0
    for done, (index, (path, meta)) in enumerate(numbered, start=1):
        tick(f"{block.name}: position {done} of {len(steps)}")
        for key in _NEW_SETTINGS:
            if key in meta and settings.setdefault(key, _plain(meta[key])) != _plain(meta[key]):
                problems.append(f"step {index + 1}: {key} differs from the other steps")
        frames, summed, counters, times = 0, None, [], []
        for saved in iter_scan_step_frames(path, batch_size=options.batch_size):
            batch = block.compared_part(saved)
            if first_frame is None:
                first_frame, saved_shape = np.array(saved[0], copy=True), saved.shape[1:]
            elif saved.shape[1:] != saved_shape:
                raise ValueError(f"{path.name}: image size changes inside the scan.")
            part = batch.sum(axis=0, dtype=np.float64)
            summed = part if summed is None else summed + part
            frames += len(batch)
            picture = batch[:, 1:] if batch.shape[1] > 1 else batch
            low, high = min(low, float(picture.min())), max(high, float(picture.max()))
            if saved.shape[2] >= TIMESTAMP_PIXELS:
                for frame in saved:
                    decoded = decode_bcd_timestamp(frame[0, :TIMESTAMP_PIXELS])
                    if decoded is not None:
                        counters.append(decoded[0])
                        times.append(decoded[1])
        if not frames:
            raise ValueError(f"{path.name}: no images.")
        image = summed / frames
        if total is None:
            total, first_image = np.zeros_like(image), image
        total += image
        rows = _resolve_rows(options.rows, image.shape[0])
        spectra.append(image[rows[0]:rows[1]].sum(axis=0))
        counts.append(frames)
        requested = meta.get("num_frames")
        if requested is not None and int(_plain(requested)) != frames:
            problems.append(f"step {index + 1}: {frames} images saved, {int(_plain(requested))} requested")
        if "complete" in meta and not bool(meta["complete"]):
            problems.append(f"step {index + 1}: marked incomplete")
        info = _frame_integrity(counters, times, frames, None)
        checked += bool(info["timestamps_available"])
        bad = info.get("missing_frames", 0) + info.get("duplicated_frames", 0) + info.get("backward_steps", 0)
        if bad:
            problems.append(f"step {index + 1}: {bad} missing, repeated or reordered image(s) by camera counter")
    names = [str(path) for _, (path, _) in numbered]
    return ScanSummary(block, positions, source, readback, direction, counts, total.shape, saved_shape,
                       np.stack(spectra), first_image, first_frame, total / len(steps), low, high, names, settings, problems,
                       counters_checked=checked == len(steps),
                       arrival_tolerance_mm=float(_plain(steps[0][1].get("motor_arrival_tolerance_mm", 0.0))))


def summarize_scan(block: Block, options: ParityOptions, tick=lambda text: None) -> ScanSummary:
    """Read one TC scan; ``tick`` is called with a progress text at every motor position."""
    return (_read_new_scan if block.software == NEW else _read_labview_scan)(block, options, tick)


# --------------------------------------------------------------------------
# Oscillation
# --------------------------------------------------------------------------

def dominant_frequency(x: np.ndarray, curves: np.ndarray) -> float | None:
    """The frequency (1/unit of x) that explains most of all ``curves`` [point, curve] together.

    Least squares of a line plus a cosine, from 1.5 oscillations over the
    scan up to the shortest period the step resolves (2 steps). None when
    there are too few points or nothing varies.
    """
    x = np.asarray(x, dtype=float)
    span = float(np.ptp(x))
    if len(x) < MIN_STEPS or span <= 0:
        return None
    t = x - x.mean()
    line = np.column_stack([np.ones_like(t), t])
    residual = curves - line @ np.linalg.lstsq(line, curves, rcond=None)[0]
    spread = residual.std(axis=0)
    residual = residual[:, spread > 0] / spread[spread > 0]
    if not residual.size:
        return None
    step = float(np.median(np.diff(np.sort(x))))
    best = (-math.inf, None)
    for frequency in np.arange(1.5 / span, 0.5 / step, 0.1 / span):
        angle = 2 * np.pi * frequency * t
        design = np.column_stack([line, np.cos(angle), np.sin(angle)])
        fitted = design @ np.linalg.lstsq(design, residual, rcond=None)[0]
        best = max(best, (float(np.square(fitted).sum()), float(frequency)))
    return best[1]


def fit_oscillation(x: np.ndarray, y: np.ndarray, frequency: float, x_reference: float) -> dict[str, float] | None:
    """Fit ``y = a + b*t + A*cos(2*pi*f*(t - crest))``, ``t = x - x_reference``, starting at ``frequency``.

    Returns period, depth (A/a) and crest (position of the maximum nearest to
    ``x_reference``) with standard errors (``*_se``) in the units of x, the
    degrees of freedom and ``significance`` (A over its error); None if the
    fit does not stay near the starting frequency.
    """
    t = np.asarray(x, dtype=float) - x_reference
    y = np.asarray(y, dtype=float)
    span, scale, dof = float(np.ptp(t)), float(np.std(y)), len(t) - 5
    if dof < 1 or span <= 0 or scale <= 0:
        return None
    # Work with u = t/span, y/scale and g = f*span, so every column is of order 1.
    u, target, g = t / span, y / scale, frequency * span
    for _ in range(50):
        cosine, sine = np.cos(2 * np.pi * g * u), np.sin(2 * np.pi * g * u)
        linear = np.column_stack([np.ones_like(u), u, cosine, sine])
        a, b, c, s = np.linalg.lstsq(linear, target, rcond=None)[0]
        slope = 2 * np.pi * u * (s * cosine - c * sine)  # derivative with respect to g
        design = np.column_stack([linear, slope])
        residual = target - linear @ np.array([a, b, c, s])
        change = float(np.linalg.lstsq(design, residual, rcond=None)[0][4])
        g += change
        if not math.isfinite(g) or abs(g - frequency * span) > 1:
            return None
        if abs(change) < 1e-9 * g:
            break
    amplitude = math.hypot(c, s)
    normal = design.T @ design
    if amplitude <= 0 or np.linalg.matrix_rank(normal) < 5:
        return None
    covariance = np.linalg.inv(normal) * float(residual @ residual) / dof
    along = np.array([c, s]) / amplitude
    across = np.array([-s, c]) / amplitude ** 2
    amplitude_se = math.sqrt(max(float(along @ covariance[2:4, 2:4] @ along), 0.0))
    phase_se = math.sqrt(max(float(across @ covariance[2:4, 2:4] @ across), 0.0))
    f, f_se = g / span, math.sqrt(max(float(covariance[4, 4]), 0.0)) / span
    return {
        "period": 1 / f, "period_se": f_se / f ** 2,
        "depth": float(amplitude / a) if a > 0 else math.nan,
        "depth_se": float(amplitude_se / a) if a > 0 else math.nan,
        "crest": x_reference + math.atan2(s, c) / (2 * np.pi * f), "crest_se": phase_se / (2 * np.pi * f),
        "dof": dof, "significance": amplitude / amplitude_se if amplitude_se > 0 else math.inf,
        "a": float(a * scale), "b": float(b * scale / span), "c": float(c * scale), "s": float(s * scale),
        "frequency": f,
    }


def depth_at(x: np.ndarray, y: np.ndarray, frequency: float) -> dict[str, float]:
    """Oscillation depth (amplitude / mean) at a given frequency, with its error; works for flat curves too.

    NaN for fewer than ``MIN_STEPS`` positions, which makes the comparison INCONCLUSIVE.
    """
    if len(x) < MIN_STEPS:
        return {"depth": math.nan, "depth_se": math.nan, "dof": 0}
    t = np.asarray(x, dtype=float) - np.mean(x)
    y = np.asarray(y, dtype=float)
    angle = 2 * np.pi * frequency * t
    design = np.column_stack([np.ones_like(t), t / np.ptp(t), np.cos(angle), np.sin(angle)])
    solution = np.linalg.lstsq(design, y, rcond=None)[0]
    residual = y - design @ solution
    dof = len(t) - 4
    covariance = np.linalg.inv(design.T @ design) * float(residual @ residual) / dof
    mean = float(solution[0])
    error = math.sqrt(float(covariance[2, 2] + covariance[3, 3]) / 2)
    return {"depth": float(math.hypot(*solution[2:])) / mean if mean > 0 else math.nan,
            "depth_se": error / mean if mean > 0 else math.nan, "dof": dof}


def fitted_curve(fit: dict[str, float], x: np.ndarray, x_reference: float) -> np.ndarray:
    """The fitted line plus cosine at ``x``."""
    t = np.asarray(x, dtype=float) - x_reference
    angle = 2 * np.pi * fit["frequency"] * t
    return fit["a"] + fit["b"] * t + fit["c"] * np.cos(angle) + fit["s"] * np.sin(angle)


# --------------------------------------------------------------------------
# Comparison
# --------------------------------------------------------------------------

def _axis_um(scan: ScanSummary, by_step: bool) -> np.ndarray:
    """The scan axis: motor position in µm, or the step number when a scan has no positions."""
    return np.arange(1, len(scan.spectra) + 1, dtype=float) if by_step else scan.positions_mm * 1000


def _corrected_spectra(scan: ScanSummary, darks: dict[str, np.ndarray], alignment: dict[str, Any]) -> np.ndarray:
    """The spectra minus the program's dark, lined up with the new software's x axis (NaN outside)."""
    spectra = scan.spectra
    if scan.block.software in darks:
        spectra = spectra - darks[scan.block.software]
    if scan.block.software == NEW or not (alignment["flipped"] or alignment["shift"]):
        return spectra
    if alignment["flipped"]:
        spectra = spectra[:, ::-1]
    moved = np.full_like(spectra, np.nan)
    shift, width = int(alignment["shift"]), spectra.shape[1]
    moved[:, max(0, shift):min(width, width + shift)] = spectra[:, max(0, -shift):min(width, width - shift)]
    return moved


def compare_scans(scans: list[ScanSummary], options: ParityOptions,
                  darks: dict[str, np.ndarray] | None = None,
                  dark_problems: list[str] | None = None,
                  area_checks: list[dict[str, str]] | None = None,
                  filter_rows: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Every check on the scans.

    ``darks`` are the programs' dark counts per column (both or none);
    ``dark_problems`` says why the given darks do not fit the scans, and is
    None when no darks were given. ``area_checks`` say which camera pixels
    are compared, from ``software_parity_area.match_areas``; ``filter_rows``
    whether the camera's noise filter was off, from ``software_parity_filter``.
    """
    darks = darks or {}
    checks: list[dict[str, str]] = []
    results: dict[str, Any] = {"checks": checks, "metrics": [], "windows": [], "dark_subtracted": bool(darks)}

    def add_check(name: str, verdict: str, detail: str) -> None:
        checks.append({"check": name, "verdict": verdict, "detail": detail})

    groups = {software: [s for s in scans if s.block.software == software] for software in (LABVIEW, NEW)}
    both = all(groups.values())
    first = groups[LABVIEW][0] if both else scans[0]

    # Files and motor of each program on its own
    files_check = labview_files_check(scans)
    if files_check is not None:
        checks.append(files_check)
    for software, group in groups.items():
        if not group:
            continue
        problems = [f"{s.name}: {problem}" for s in group for problem in s.problems]
        name = f"Files and image order ({SOFTWARE_NAMES[software]})"
        if problems:
            add_check(name, FAIL, "; ".join(problems[:12]))
        elif all(s.counters_checked for s in group):
            add_check(name, PASS, "no missing, repeated or reordered images at any motor position")
        elif software == LABVIEW:
            add_check(name, NOT_CHECKED, "one image per motor position, so the camera counter cannot be followed")
        else:
            add_check(name, NOT_CHECKED, "no camera timestamp in the images")
    if dark_problems is not None:
        add_check("Darks fit the scans", FAIL if dark_problems else PASS,
                  "; ".join(dark_problems) if dark_problems else "complete, same image size and camera settings")
    checks.extend(filter_rows or [])
    readbacks = [s for s in groups[NEW] if s.readback_mm is not None and s.positions_mm is not None]
    if readbacks:
        worst = max(float(np.nanmax(np.abs(s.readback_mm - s.positions_mm))) for s in readbacks)
        allowed = max(0.001, *(s.arrival_tolerance_mm for s in readbacks))
        missing = any(not np.all(np.isfinite(s.readback_mm)) for s in readbacks)
        add_check("Motor reached its positions (new software)", PASS if worst <= allowed and not missing else FAIL,
                  f"largest difference between commanded and read position: {worst * 1000:.2f} µm "
                  f"(allowed {allowed * 1000:.2g} µm)"
                  + ("; some positions could not be read" if missing else ""))

    # The programs against each other
    if both:
        shapes = {software: sorted({s.image_shape for s in group}) for software, group in groups.items()}
        same_shape = len(shapes[LABVIEW]) == 1 and shapes[LABVIEW] == shapes[NEW]
        if area_checks:
            checks.extend(area_checks)
        else:
            add_check("Image size", PASS if same_shape else FAIL,
                      f"LabVIEW {shapes[LABVIEW]}, new software {shapes[NEW]} (rows, columns)")
        if any(s.positions_mm is None for s in scans):
            steps = {s.name: len(s.spectra) for s in scans}
            if len(set(steps.values())) > 1:
                add_check("Motor positions", FAIL, "different numbers of steps: "
                          + ", ".join(f"{name}: {count}" for name, count in steps.items()))
            else:
                add_check("Motor positions", NOT_CHECKED, "no positions found in the LabVIEW file names, so the scans "
                          "are compared by step number")
        else:
            different = [s for s in scans if len(s.positions_mm) != len(first.positions_mm)
                         or np.max(np.abs(s.positions_mm - first.positions_mm)) > POSITION_TOLERANCE_MM]
            described = "; ".join(f"{SOFTWARE_NAMES[s.block.software]} {s.name}: {len(s.positions_mm)} positions, "
                                  f"{s.positions_mm[0]:.4f} to {s.positions_mm[-1]:.4f} mm"
                                  for s in ([first, *different] if different else [first, groups[NEW][0]]))
            add_check("Motor positions", FAIL if different else PASS, described)
        directions = {software: {s.direction for s in group} for software, group in groups.items()}
        known = directions[LABVIEW] | directions[NEW]
        if 0 in known:
            add_check("Scan direction", NOT_CHECKED, "the file times do not show in which direction LabVIEW scanned")
        else:
            add_check("Scan direction", PASS if len(known) == 1 else FAIL,
                      ", ".join(f"{SOFTWARE_NAMES[software]}: {' and '.join('up' if d > 0 else 'down' for d in found)}"
                                for software, found in directions.items()))
    else:
        same_shape = False

    alignment = {"flipped": False, "shift": 0}
    if both and same_shape:
        found = align_profiles(groups[NEW][0].spectra.mean(axis=0), first.spectra.mean(axis=0))
        if (found["flipped"] or found["shift"]) and not found["identity_r"] >= found["r"] - 0.01:
            alignment = {"flipped": bool(found["flipped"]), "shift": int(found["shift"])}
            add_check("Orientation and position in x", FAIL,
                      f"best match: flipped={found['flipped']}, shift={found['shift']} px (r = {found['r']:.4f}). "
                      "The harmonics below are compared at the matching place.")
        else:
            add_check("Orientation and position in x", PASS,
                      f"average spectra line up without flip or shift (r = {found['identity_r']:.4f})")

    # Harmonics and their oscillation
    reference = groups[NEW][0] if groups[NEW] else first
    spectrum = _corrected_spectra(reference, darks, alignment).mean(axis=0)
    windows = detect_harmonic_windows(spectrum)
    by_step = any(s.positions_mm is None for s in scans)
    unit = "steps" if by_step else "µm"
    x_reference = float(_axis_um(first, by_step).mean())
    results.update(windows=windows, axis_unit=unit, x_reference=x_reference, alignment=alignment)
    curves, fits = [], []
    for scan in scans:
        x = _axis_um(scan, by_step)
        corrected = _corrected_spectra(scan, darks, alignment)
        table = np.full((len(x), len(windows)), np.nan)
        free = free_columns([(window["x_start"], window["x_stop"]) for window in windows], corrected.shape[1])
        for column, window in enumerate(windows):
            if window["x_stop"] <= corrected.shape[1]:
                table[:, column] = light_in_window(corrected, window["x_start"], window["x_stop"], free).sum(axis=1)
        curves.append(table)
        usable = np.all(np.isfinite(table), axis=0)
        frequency = dominant_frequency(x, table[:, usable]) if usable.any() else None
        fits.append([fit_oscillation(x, table[:, column], frequency, x_reference)
                     if frequency is not None and usable[column] else None for column in range(len(windows))])
    results["curves"], results["fits"] = curves, fits

    def oscillates(fit) -> bool:
        return fit is not None and fit["significance"] >= SIGNIFICANCE and math.isfinite(fit["depth"])

    counts = [sum(oscillates(fit) for fit in row) for row in fits]
    detail = ", ".join(f"{SOFTWARE_NAMES[s.block.software]} {s.name}: {count} of {len(windows)}"
                       for s, count in zip(scans, counts)) + " harmonics oscillate clearly with the motor position"
    if not windows:
        add_check("Harmonics", FAIL if both else INFO, "no harmonics found in the average spectrum")
    elif not both:
        add_check("Oscillation", INFO, detail)
    else:
        common = [column for column in range(len(windows)) if all(oscillates(row[column]) for row in fits)]
        per_program = {software: max(count for s, count in zip(scans, counts) if s.block.software == software)
                       for software in groups}
        if common:
            add_check("Oscillation", PASS, detail)
        elif min(per_program.values()) == 0 < max(per_program.values()):
            add_check("Oscillation", DIFFERENT, detail)
        else:
            add_check("Oscillation", INCONCLUSIVE, detail + ". Scan more positions or take more images at each")
        # Harmonics that oscillate clearly in some scans only: their depth is compared at the others' frequency,
        # so a harmonic that is flat in one program cannot drop out unnoticed.
        partial = [column for column in range(len(windows)) if column not in common
                   and any(oscillates(row[column]) for row in fits)
                   and all(np.all(np.isfinite(table[:, column])) for table in curves)]
        for key, value, error, needs_repeat in (("tc_period_um", "period", "period_se", False),
                                                ("tc_depth", "depth", "depth_se", True),
                                                ("tc_shift_um", "crest", "crest_se", True)):
            rows = []
            for column in partial if key == "tc_depth" else []:
                frequency = float(np.mean([row[column]["frequency"] for row in fits if oscillates(row[column])]))
                depths = [depth_at(_axis_um(scan, by_step), table[:, column], frequency)
                          for scan, table in zip(scans, curves)]
                rows.append(_compare_metric(scans, [item["depth"] for item in depths], key, windows[column]["label"],
                                            options, [(item["depth_se"], item["dof"]) for item in depths]))
            for column in common:
                chosen = [row[column] for row in fits]
                values = np.array([fit[value] for fit in chosen])
                if value == "crest":  # distance to the first LabVIEW scan's crest, within half a period
                    period = float(np.mean([fit["period"] for fit in chosen]))
                    values = values - values[scans.index(first)]
                    values = (values + period / 2) % period - period / 2
                row = _compare_metric(scans, list(values), key, windows[column]["label"], options,
                                      [(fit[error], int(fit["dof"])) for fit in chosen],
                                      drift_excluded=None if needs_repeat else True)
                if row["unit"] == "µm":
                    row["unit"] = unit
                rows.append(row)
            if not rows:
                continue
            results["metrics"] += rows
            verdicts = {row["verdict"] for row in rows}
            verdict = DIFFERENT if DIFFERENT in verdicts else PASS if verdicts == {PASS} else INCONCLUSIVE
            failing = [f"{row['label']} ({row['verdict']})" for row in rows if row["verdict"] != PASS]
            reasons = sorted({row["reason"] for row in rows if row["reason"]})
            means = {name: float(np.mean([row[name] for row in rows])) for name in ("labview_mean", "new_mean")}
            text = f"average over {len(rows)} harmonic(s): LabVIEW {_fmt(means['labview_mean'])}, " \
                   f"new software {_fmt(means['new_mean'])} {rows[0]['unit']}"
            if failing:
                text += "; not passing: " + ", ".join(failing[:8])
            if reasons:
                text += ". " + "; ".join(reasons)
            title = {"tc_period_um": "Oscillation period", "tc_depth": "Oscillation depth",
                     "tc_shift_um": "Shift along the motor axis"}[key]
            add_check(title, verdict, text)

    verdicts = {check["verdict"] for check in checks}
    if FAIL in verdicts or DIFFERENT in verdicts:
        results["overall"] = DIFFERENT if both else FAIL
    elif not both:
        results["overall"] = NOT_COMPARED
    else:
        results["overall"] = INCONCLUSIVE if INCONCLUSIVE in verdicts else PASS
    results["scope"] = unconfirmed_pixels(checks)
    return results


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def _axis_mm(scan: ScanSummary, by_step: bool) -> np.ndarray:
    return _axis_um(scan, by_step) / (1 if by_step else 1000)


def tc_graph_pairs(scans: list[ScanSummary], results: dict[str, Any]) -> list[GraphPair]:
    """The raw 1D graphs of the scans: nothing subtracted, positions as saved."""
    by_step = results["axis_unit"] == "steps"
    label = "step number" if by_step else "motor position (mm)"
    reference = next((s for s in scans if s.block.software == NEW), scans[0])
    average = reference.spectra.mean(axis=0)
    columns = sorted((window["peak_x"] for window in results["windows"]), key=lambda x: -average[x])[:3] \
        or [int(average.argmax())]
    total = GraphPair("total counts", label, "total counts (ADU)", points=True)
    picked = [GraphPair(f"counts in column x = {column + 1}", label, "counts per column (ADU)", points=True)
              for column in columns]
    spectrum = GraphPair("average spectrum of the scan", "x (px)", "counts per column (ADU)")
    motor = GraphPair("motor position at every step", "step, sorted by position", "motor position (mm)", points=True)
    for s in scans:
        x, software = _axis_mm(s, by_step), s.block.software
        total.add(software, x, s.spectra.sum(axis=1), s.name)
        for pair, column in zip(picked, columns):
            if column < s.spectra.shape[1]:
                pair.add(software, x, s.spectra[:, column], s.name)
        spectrum.add(software, np.arange(1, s.spectra.shape[1] + 1), s.spectra.mean(axis=0), s.name)
        if s.positions_mm is not None:
            motor.add(software, np.arange(1, len(s.positions_mm) + 1), s.positions_mm, s.name)
    return [pair for pair in (total, *picked, spectrum, motor) if pair.curves]


def _draw_maps(scans: list[ScanSummary], maps: list[np.ndarray], by_step: bool, what: str, colors: str,
               unit: str, symmetric: bool = False):
    """x pixel against motor position, one panel per scan: LabVIEW left, new software right."""
    from matplotlib.figure import Figure  # no pyplot: works without a display

    programs = [software for software in (LABVIEW, NEW) if any(s.block.software == software for s in scans)]
    columns = [[i for i, s in enumerate(scans) if s.block.software == software] for software in programs]
    height = max(len(column) for column in columns)
    figure = Figure(figsize=(14, 3.8 * height), constrained_layout=True)
    axes = figure.subplots(height, len(programs), squeeze=False)
    if symmetric:
        limit = float(np.nanpercentile(np.abs(np.concatenate([m.ravel() for m in maps])), 99)) or 1.0
        scales = [(-limit, limit)] * len(maps)
        shared = True
    else:
        peaks = [float(np.percentile(m, 99.8)) for m in maps]
        shared = max(peaks) <= 3 * max(min(peaks), 1e-12)
        scales = [_limits(maps)] * len(maps) if shared else [_limits([m]) for m in maps]
    for column, members in enumerate(columns):
        for row in range(height):
            axis = axes[row, column]
            if row >= len(members):
                axis.set_axis_off()
                continue
            index = members[row]
            scan, image = scans[index], maps[index]
            shown = axis.pcolormesh(np.arange(1, image.shape[1] + 1), _axis_mm(scan, by_step), image, cmap=colors,
                                    vmin=scales[index][0], vmax=scales[index][1], shading="nearest", rasterized=True)
            axis.set_title(f"{SOFTWARE_NAMES[scan.block.software]}: {scan.name}, {what}"
                           + ("" if shared else " (own scale)"), fontsize=10)
            axis.set_xlabel("x (px)")
            axis.set_ylabel("step number" if by_step else "motor position (mm)")
            figure.colorbar(shown, ax=axis, label=unit)
    return figure


def _write_figures(scans: list[ScanSummary], results: dict[str, Any], folder: Path) -> tuple[list[str], list[str]]:
    """Write the raw figures and the figures of the checks; return both lists of names."""
    folder.mkdir(parents=True, exist_ok=True)
    by_step = results["axis_unit"] == "steps"

    def save(figure, name: str) -> str:
        figure.savefig(filesystem_path(folder / name), dpi=120)
        return name

    firsts = [next(s for s in scans if s.block.software == software) for software in (LABVIEW, NEW)
              if any(s.block.software == software for s in scans)]
    raw = [save(_draw_maps(scans, [s.spectra for s in scans], by_step, "raw scan", "gray", "counts per column (ADU)"),
                "raw_tc_maps.png"),
           save(draw_graph_pairs(tc_graph_pairs(scans, results)), "raw_tc_graphs.png"),
           save(draw_images(firsts, "TC scan", ("first motor position", "average of the whole scan")),
                "raw_tc_images.png")]
    checks: list[str] = []
    changes = []
    for s in scans:
        average = s.spectra.mean(axis=0)
        changes.append(100 * (s.spectra - average) / average)
    checks.append(save(_draw_maps(scans, changes, by_step, "change from each column's average", "RdBu_r", "%",
                                  symmetric=True), "tc_change_maps.png"))
    order = sorted(range(len(results["windows"])),
                   key=lambda column: -max((row[column]["significance"] if row[column] else 0.0)
                                           for row in results["fits"]))[:3]
    pairs = []
    for column in order:
        window = results["windows"][column]
        pair = GraphPair(f"harmonic {window['label']} (x = {window['peak_x'] + 1})",
                         "step number" if by_step else "motor position (mm)", "counts (ADU)", fits=True)
        for s, table, row in zip(scans, results["curves"], results["fits"]):
            if not np.all(np.isfinite(table[:, column])):
                continue
            pair.add(s.block.software, _axis_mm(s, by_step), table[:, column], s.name)
            if row[column] is not None:
                axis = _axis_um(s, by_step)
                fine = np.linspace(axis[0], axis[-1], 1000)
                pair.add(s.block.software, fine / (1 if by_step else 1000),
                         fitted_curve(row[column], fine, results["x_reference"]), f"fit of {s.name}")
        if pair.curves:
            pairs.append(pair)
    if pairs:
        checks.append(save(draw_graph_pairs(pairs), "tc_oscillation_fits.png"))
    return raw, checks


def _glance_lines(scans: list[ScanSummary]) -> list[str]:
    """Simple numbers, one column per scan."""
    def positions(s: ScanSummary) -> str:
        if s.positions_mm is None:
            return f"{len(s.spectra)}, positions not in the file names"
        step = float(np.median(np.diff(s.positions_mm))) if len(s.positions_mm) > 1 else 0.0
        return f"{len(s.positions_mm)}: {s.positions_mm[0]:.4f} to {s.positions_mm[-1]:.4f} mm, step {step * 1000:.3g} µm"

    def images(s: ScanSummary) -> str:
        low, high = min(s.images_per_step), max(s.images_per_step)
        return str(low) if low == high else f"{low} to {high}"

    def body(s: ScanSummary) -> np.ndarray:
        return s.mean_image[1:] if s.image_shape[0] > 1 else s.mean_image

    ordered = sorted(scans, key=lambda s: (s.block.software != LABVIEW, s.block.order))
    totals = {id(s): s.spectra.sum(axis=1) for s in scans}
    lines = ["| | " + " | ".join(f"{SOFTWARE_NAMES[s.block.software]}: {s.name}" for s in ordered) + " |",
             "| --- |" + " --- |" * len(ordered)]
    for label, show in (
            ("Motor positions", positions), ("Images per position", images),
            ("Scan direction", lambda s: {1: "up", -1: "down", 0: "unknown"}[s.direction]),
            ("Image size as saved (px)", lambda s: f"{s.saved_shape[1]} x {s.saved_shape[0]}"),
            ("Average pixel (ADU)", lambda s: _show(float(body(s).mean()))),
            ("Darkest pixel (ADU)", lambda s: _show(s.min_value)),
            ("Brightest pixel (ADU)", lambda s: _show(s.max_value)),
            ("Brightest column x (px)", lambda s: str(int(body(s).sum(axis=0).argmax()) + 1)),
            ("Total counts, average (ADU)", lambda s: _show(float(totals[id(s)].mean()))),
            ("Total counts, lowest to highest (ADU)",
             lambda s: f"{_show(float(totals[id(s)].min()))} to {_show(float(totals[id(s)].max()))}")):
        lines.append(f"| {label} | " + " | ".join(show(s) for s in ordered) + " |")
    return lines + [""]


def _write_arrays(scans: list[ScanSummary], path: Path) -> None:
    with h5py.File(filesystem_path(path), "x") as h5:
        h5.attrs["description"] = ("Raw look of the TC scan report. counts_by_column: rows summed, average image of "
                                   "each motor position. first_image: first image as saved. All but first_image hold "
                                   "only the pixels both programs saved; first_compared_pixel_xy is the first of "
                                   "them in the file, counted from 1.")
        for s in scans:
            group = h5.create_group(f"scan_{s.block.order:02d}_{s.block.software}")
            group.attrs["source_path"] = str(s.block.path)
            group.attrs["units"] = "ADU"
            group.attrs["first_compared_pixel_xy"] = [s.block.origin[1] + 1, s.block.origin[0] + 1]
            if s.positions_mm is not None:
                group.create_dataset("motor_position_mm", data=s.positions_mm)
            group.create_dataset("counts_by_column", data=s.spectra)
            group.create_dataset("first_image", data=s.first_frame)
            group.create_dataset("average_image", data=s.mean_image)


def _markdown(scans: list[ScanSummary], results: dict[str, Any], options: ParityOptions, notes: list[str],
              raw_figures: list[str], figures: list[str]) -> str:
    overall, scope = results["overall"], results["scope"]
    lines = ["# LabVIEW vs new software: TC scan", "",
             f"## Overall verdict: **{overall}**" + (f" ({scope})" if scope and overall != NOT_COMPARED else ""), "",
             f"{overall}: {_VERDICT_MEANING[overall]}", ""]
    notes = notes + [f"{SOFTWARE_NAMES[s.block.software]} {s.name}: {note}" for s in scans for note in s.notes]
    if notes:
        lines += ["Notes on the recordings:", ""] + [f"- {note}" for note in notes] + [""]
    lines += ["## Raw look", "",
              "Straight from the files: nothing subtracted, normalized, smoothed or lined up. LabVIEW is on the left, "
              "the new software on the right, with the same axes. Where a position has several images, their plain "
              "average is shown.", ""]
    lines += _glance_lines(scans) + [f"![{name}](figures/{name})" for name in raw_figures] + [""]
    check = _hand_check_lines(scans)
    lines += check[:-2]  # the last lines describe the arrays of the other parts
    lines += ["`raw_look.h5` holds, per scan: `motor_position_mm`, `counts_by_column` (the raw scan map), "
              "`first_image`, `average_image`.", ""]
    lines += ["## Checks", "", "| Check | Verdict | Detail |", "| --- | --- | --- |"]
    lines += [f"| {c['check']} | **{c['verdict']}** | {c['detail'].replace('|', '/')} |" for c in results["checks"]]
    if results["metrics"]:
        lines += ["", "## Oscillation of each harmonic", "",
                  "From a line plus a cosine fitted to each harmonic's counts, minus "
                  + ("the dark and " if results["dark_subtracted"] else "") + "the level beside the harmonic (so a dark "
                  "that drifted is not counted as light). The 95 % interval must lie inside "
                  "the tolerance for PASS. The shift is relative to the first LabVIEW scan.", "",
                  "| Quantity | Harmonic | Unit | LabVIEW | New software | Difference | 95 % interval | Tolerance | Verdict |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        titles = {"tc_period_um": "Period", "tc_depth": "Depth", "tc_shift_um": "Shift"}
        for row in results["metrics"]:
            lines.append(f"| {titles[row['metric']]} | {row['label']} | {row['unit']} | {_fmt(row['labview_mean'])} | "
                         f"{_fmt(row['new_mean'])} | {_fmt(row['delta'])} | [{_fmt(row['ci95_low'])}, "
                         f"{_fmt(row['ci95_high'])}] | ±{_fmt(row['tolerance'])} | {row['verdict']} |")
    if figures:
        lines += ["", "## Figures of the checks", ""] + [f"![{name}](figures/{name})" for name in figures]
    lines += ["", "## How this report was made", "",
              f"- Created: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"]
    for s in scans:
        lines.append(f"- {s.block.name.replace(' hhg', '')}: `{s.block.path}` ({s.block.notes}); positions from "
                     f"{s.position_source}")
    for s in scans:
        lines.append(f"- {SOFTWARE_NAMES[s.block.software]} {s.name} settings: "
                     + ", ".join(f"{key} = {value}" for key, value in s.settings.items()))
    return "\n".join(lines) + "\n"


def run_tc_scan(blocks: list[Block], output_dir: str | Path, options: ParityOptions | None = None, *,
                notes: list[str] | None = None, log=print) -> dict[str, Any]:
    """Compare TC scans and write the report folder; dark blocks are only subtracted.

    Writes ``report.html``, ``report.md``, ``raw_look.h5``, ``results.json``
    and ``figures/*.png`` into ``output_dir`` (new or empty, outside the data).
    """
    options = options or ParityOptions()
    output = Path(output_dir)
    check_report_folder(output, [block.data_folder for block in blocks])
    from .software_parity_area import match_areas  # these need software_parity, like this module
    from .software_parity_filter import filter_checks

    area = match_areas(blocks, options, [block for block in blocks if block.kind != DARK], log)
    notes = [*(notes or []), *([area.note] if area.note else [])]
    scans = []
    dark_summaries = []
    for block in area.blocks:
        log(f"Reading {block.name.replace(' hhg', ' TC scan')}: {block.path}")
        if block.kind == DARK:
            dark_summaries.append(summarize_block(block, ParityOptions(
                rows=options.rows, batch_size=options.batch_size, labview_shape=options.labview_shape,
                fallback_shape=options.fallback_shape)))
        else:
            scans.append(summarize_scan(block, options, log))
    dark_problems = subtracted_dark_problems(dark_summaries, scans) if dark_summaries else None
    darks: dict[str, np.ndarray] = {}
    if dark_summaries and len({s.image_shape for s in (*scans, *dark_summaries)}) == 1:
        for software in (LABVIEW, NEW):
            columns = [d.mean_image[d.rows[0]:d.rows[1]].sum(axis=0) for d in dark_summaries
                       if d.block.software == software]
            if columns:
                darks[software] = np.mean(columns, axis=0)
    log("Comparing ...")
    filter_rows, filter_notes = filter_checks(
        [*scans, *dark_summaries], lambda block: block.name.replace(" hhg", " TC scan"))
    for note in filter_notes:
        notes.append(note)
        log(note)
    results = compare_scans(scans, options, darks if len(darks) == 2 else None, dark_problems, area.checks, filter_rows)
    filesystem_path(output).mkdir(parents=True, exist_ok=True)
    raw_figures, figures = _write_figures(scans, results, output / "figures") if options.make_figures else ([], [])
    _write_arrays(scans, output / "raw_look.h5")
    report = _markdown(scans, results, options, notes, raw_figures, figures)
    write_report_pages(output, report, f"TC scan: {results['overall']}")
    stored = {key: value for key, value in results.items() if key != "curves"}
    stored["notes"] = notes
    stored["tolerances"] = options.tolerances
    stored["scans"] = [{"order": s.block.order, "software": s.block.software, "path": str(s.block.path),
                        "motor_position_mm": s.positions_mm, "motor_readback_mm": s.readback_mm,
                        "images_per_position": s.images_per_step, "direction": s.direction, "files": s.files,
                        "harmonic_counts": table} for s, table in zip(scans, results["curves"])]
    write_results_json(output, stored)
    results["output_dir"] = str(output)
    results["report_html"] = str(output / "report.html")
    log(f"Overall verdict: {results['overall']}")
    log(f"Report: {output / 'report.html'}")
    return results
