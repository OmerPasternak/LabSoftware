"""Two-folder mode of the LabVIEW vs new-software parity check.

Instead of writing a manifest by hand, keep each program's recordings in its
own folder and let this module find the blocks:

    D:\\parity\\LabVIEW\\        dark_1\\  dark_2\\  hhg_1\\  hhg_2\\ ...
    D:\\parity\\New software\\   dark\\  dark_2\\  hhg\\  hhg_2\\ ...   (the camera GUI makes these)

* **Blocks.** Every folder below a program folder that holds that program's
  images is one recording block. LabVIEW: one scan (``<name>.txt`` with its
  ``<name>_<n>.bin`` images) or a set of ``.pic`` images; a folder holding
  several scans gives one block per scan. New software: the completed ``.h5``
  files of one measurement; loose ``.h5`` files from different runs give one
  block per file. Folders named ``parity_report_*`` or starting with ``.`` are
  skipped.
* **Kind.** A block is a dark block when its path below the program folder
  has a word starting with ``dark``, ``bg`` or ``background`` (``dark_2``,
  ``HHG_bg``, ``Darks``); every other block is plain HHG.
* **Recording order.** New software: the acquisition start stored in the
  first ``.h5`` file (``acquisition_timestamp_utc_iso8601``; the file's
  modification time if that is missing). LabVIEW: the modification time of its
  earliest image file. Both programs run on the lab PC, so both times come
  from one clock. Copying files keeps their modification time; re-saving or
  exporting them does not.

Everything here only reads the data folders. The report goes into a new
``parity_report_<UTC time>`` folder next to the two folders (their common
parent folder), written by :func:`software_parity.run_parity_blocks`.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from ...safe_io import filesystem_path
from .hdf5_io import get_scan_metadata
from .software_parity import (
    DARK,
    HHG,
    LABVIEW,
    NEW,
    SOFTWARE_NAMES,
    Block,
    ParityOptions,
    _natural_key,
    _plain,
    _scan_images,
    default_report_folder,
    run_parity_blocks,
)

_DARK_WORD = re.compile(r"(?<![a-z0-9])(dark|bg|background)", re.IGNORECASE)
_START_TIME_ATTRS = ("acquisition_timestamp_utc_iso8601", "timestamp_utc")


@dataclass(frozen=True)
class FoundBlock:
    """One block found in a program folder, before it gets its order number."""

    software: str
    kind: str
    path: Path
    recorded: datetime  # UTC
    time_source: str
    expected_frames: int | None = None  # new software: frames requested (num_frames), summed over files


@dataclass
class FolderPlan:
    """The blocks found in the two folders, in recording order, plus notes about them."""

    labview_folder: Path
    new_folder: Path
    blocks: list[Block]
    found: list[FoundBlock]
    notes: list[str]

    def describe(self) -> str:
        """A plain-text table of the blocks, for the console."""
        lines = [f"{'#':>3}  {'Program':<13} {'Kind':<5} {'Recorded (UTC)':<20} Path"]
        for block, item in zip(self.blocks, self.found):
            root = self.labview_folder if block.software == LABVIEW else self.new_folder
            try:
                shown = os.path.relpath(block.path, root)
            except ValueError:
                shown = str(block.path)
            lines.append(f"{block.order:>3}  {SOFTWARE_NAMES[block.software]:<13} {block.kind:<5} "
                         f"{item.recorded:%Y-%m-%d %H:%M:%S}  {shown}")
        return "\n".join(lines)


def kind_from_name(relative_path: str | Path) -> str:
    """``dark`` if a word in the path starts with dark, bg or background; else ``hhg``."""
    return DARK if _DARK_WORD.search(str(relative_path)) else HHG


def _folders(root: Path) -> Iterator[Path]:
    """``root`` and every folder below it, in natural name order, skipping report and hidden folders."""
    yield root
    children = [child for child in root.iterdir() if child.is_dir()]
    for child in sorted(children, key=_natural_key):
        if child.name.startswith(".") or child.name.lower().startswith("parity_report_"):
            continue
        yield from _folders(child)


def _relative_name(path: Path, root: Path) -> str:
    """The block's path below its program folder, without a file extension (for the kind)."""
    relative = path.relative_to(root)
    return str(relative.with_suffix("") if path.is_file() else relative)


def _utc_from_file_time(paths: list[Path]) -> datetime:
    earliest = min(os.path.getmtime(filesystem_path(path)) for path in paths)
    return datetime.fromtimestamp(earliest, timezone.utc)


def _new_start_time(items: list[tuple[Path, dict[str, Any]]]) -> tuple[datetime, str]:
    """Acquisition start of a new-software block (UTC) and where it came from."""
    first_path, first_meta = min(items, key=lambda item: (int(item[1].get("scan_step_index", 0)), item[0].name))
    for key in _START_TIME_ATTRS:
        text = str(_plain(first_meta.get(key, ""))).strip()
        if not text:
            continue
        try:
            started = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            continue
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        return started.astimezone(timezone.utc), "start time in the .h5 file"
    return _utc_from_file_time([path for path, _ in items]), "file modification time"


def _find_new_blocks(root: Path, notes: list[str]) -> list[FoundBlock]:
    found = []
    for folder in _folders(root):
        files = sorted(folder.glob("*.h5"), key=_natural_key)
        if not files:
            if any(folder.glob("*.h5.partial")):
                notes.append(f"Skipped {folder}: it holds only interrupted .h5.partial files.")
            continue
        runs: dict[str, list[tuple[Path, dict[str, Any]]]] = {}
        for path in files:
            meta = get_scan_metadata(path)
            runs.setdefault(str(_plain(meta.get("run_id", ""))), []).append((path, meta))
        if len(runs) == 1:
            groups = [(folder, next(iter(runs.values())))]
        elif all(len(items) == 1 for items in runs.values()):
            groups = [(items[0][0], items) for items in runs.values()]
        else:
            raise ValueError(f"{folder} mixes the .h5 files of {len(runs)} measurements (different run_id); "
                             "move each measurement into its own folder.")
        for path, items in groups:
            recorded, source = _new_start_time(items)
            requested = [meta.get("num_frames") for _, meta in items]
            expected = sum(int(_plain(value)) for value in requested) if None not in requested else None
            found.append(FoundBlock(NEW, kind_from_name(_relative_name(path, root)), path, recorded, source,
                                    expected))
    return found


def _find_labview_blocks(root: Path, notes: list[str]) -> list[FoundBlock]:
    found = []
    for folder in _folders(root):
        scans = []
        for header in sorted(folder.glob("*.txt"), key=_natural_key):
            images = _scan_images(header)
            if images:
                scans.append((header, images))
        pictures = sorted(folder.glob("*.pic"), key=_natural_key)
        if scans and pictures:
            raise ValueError(f"{folder} holds both .bin scans and .pic images; give each block its own folder.")
        used = {path for _, images in scans for path in images}
        orphans = [path for path in folder.glob("*.bin") if path not in used]
        if orphans:
            notes.append(f"Ignored {len(orphans)} .bin file(s) in {folder} without a matching .txt header "
                         f"(for example {orphans[0].name}).")
        if pictures:
            groups = [(folder, pictures)]
        elif len(scans) == 1:
            groups = [(folder, scans[0][1])]
        else:
            groups = scans
        for path, images in groups:
            found.append(FoundBlock(LABVIEW, kind_from_name(_relative_name(path, root)), path,
                                    _utc_from_file_time(images), "file time of the first image"))
    return found


def _layout_notes(found: list[FoundBlock]) -> list[str]:
    """Warnings about the block list that make the verdicts weaker (not errors)."""
    notes = []
    for kind, label in ((DARK, "dark"), (HHG, "HHG")):
        counts = {software: sum(1 for item in found if item.kind == kind and item.software == software)
                  for software in (LABVIEW, NEW)}
        if kind == DARK:
            if not any(counts.values()):
                notes.append("No dark blocks found (no folder name has 'dark' or 'bg'): the dark checks are "
                             "skipped and the HHG data are compared without dark subtraction.")
            elif not all(counts.values()):
                missing = SOFTWARE_NAMES[LABVIEW if not counts[LABVIEW] else NEW]
                notes.append(f"No dark blocks from {missing}: the dark checks are skipped and the HHG data "
                             "are compared without dark subtraction.")
            continue
        for software, count in counts.items():
            if count < 2:
                notes.append(f"Only {count} {label} block(s) from {SOFTWARE_NAMES[software]}: at least two per "
                             "program are needed for an uncertainty, so most HHG verdicts will be INCONCLUSIVE.")
    sequence = [item.software for item in found if item.kind == HHG]
    switches = sum(1 for before, after in zip(sequence, sequence[1:]) if before != after)
    if len(set(sequence)) == 2 and len(sequence) > 2 and switches == 1:
        notes.append("The HHG blocks were recorded as all of one program, then all of the other (not "
                     "interleaved). Source drift then looks like a software difference, and the verdicts rest "
                     "entirely on the straight-line drift model. Interleave next time: LabVIEW, new, new, "
                     "LabVIEW, ...")
    return notes


def find_blocks(labview_folder: str | Path, new_folder: str | Path) -> FolderPlan:
    """Find every block in the two program folders and put them in recording order.

    Raises ``FileNotFoundError`` when a folder is missing or holds no images of
    its program, and ``ValueError`` when the folders overlap or a folder mixes
    blocks in a way that cannot be split safely.
    """
    labview, new = Path(labview_folder), Path(new_folder)
    for folder, label in ((labview, "LabVIEW"), (new, "new-software")):
        if not filesystem_path(folder).is_dir():
            raise FileNotFoundError(f"The {label} folder {folder} does not exist.")
    lv_abs, new_abs = Path(os.path.abspath(labview)), Path(os.path.abspath(new))
    if lv_abs == new_abs or lv_abs in new_abs.parents or new_abs in lv_abs.parents:
        raise ValueError("The LabVIEW and new-software folders must be two separate folders, neither inside "
                         "the other.")
    notes: list[str] = []
    found_lv = _find_labview_blocks(labview, notes)
    found_new = _find_new_blocks(new, notes)
    if not found_lv:
        raise FileNotFoundError(f"No LabVIEW images (.txt + <name>_<n>.bin scans, or .pic files) in {labview}.")
    if not found_new:
        raise FileNotFoundError(f"No completed new-software .h5 files in {new}.")
    found = sorted(found_lv + found_new, key=lambda item: (item.recorded, item.software, str(item.path).lower()))
    blocks = [Block(order, item.software, item.kind, item.path, item.expected_frames,
                    f"recorded {item.recorded:%Y-%m-%d %H:%M:%S} UTC ({item.time_source})")
              for order, item in enumerate(found, start=1)]
    return FolderPlan(labview, new, blocks, found, notes + _layout_notes(found))


def report_parent(plan: FolderPlan) -> Path:
    """Where the report folder goes: the folder that holds both program folders.

    On different drives there is no such folder; then it is the folder that
    holds the new-software folder.
    """
    lv_abs, new_abs = os.path.abspath(plan.labview_folder), os.path.abspath(plan.new_folder)
    try:
        return Path(os.path.commonpath([lv_abs, new_abs]))
    except ValueError:
        return Path(new_abs).parent


def run_folder_comparison(labview_folder: str | Path, new_folder: str | Path,
                          output_dir: str | Path | None = None, options: ParityOptions | None = None,
                          log=print) -> dict[str, Any]:
    """Find the blocks in the two folders, compare the programs and write the report.

    The report folder defaults to a new ``parity_report_<UTC time>`` next to
    the two folders. Returns the results dictionary (``overall``,
    ``output_dir``, ``report_html``, ...).
    """
    plan = find_blocks(labview_folder, new_folder)
    log(f"Found {len(plan.blocks)} blocks, in recording order:")
    log(plan.describe())
    for note in plan.notes:
        log(f"Note: {note}")
    output = Path(output_dir) if output_dir is not None else default_report_folder(report_parent(plan))
    source = [f"LabVIEW folder: `{plan.labview_folder}`",
              f"New-software folder: `{plan.new_folder}`",
              "Blocks, their kind (dark if the name has 'dark' or 'bg') and their order (recording time) were "
              "found from the folders; the list is in `blocks_used.csv`."]
    return run_parity_blocks(plan.blocks, output, options, source=source, notes=plan.notes,
                             protected=[plan.labview_folder, plan.new_folder], log=log)
