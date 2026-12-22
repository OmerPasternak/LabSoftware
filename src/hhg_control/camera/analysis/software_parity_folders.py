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

One of the two folders may be missing (``None``): the report then shows the raw
look and the file checks of the program that is there. The folder given may
also be a single recording itself; its own name then sets the kind.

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

    labview_folder: Path | None
    new_folder: Path | None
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
    """The block's path below its program folder, without a file extension (for the kind).

    When the program folder is itself the recording, that is the folder's name.
    """
    if path == root:
        return Path(os.path.abspath(root)).name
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
    """What the recordings cannot show yet, in one line each (not errors)."""
    if len({item.software for item in found}) < 2:
        only = SOFTWARE_NAMES[found[0].software]
        return [f"Only {only} recordings: nothing to compare yet."]
    notes = []
    counts = {(item.software, kind): sum(1 for other in found if (other.software, other.kind) == (item.software, kind))
              for item in found for kind in (DARK, HHG)}
    darks = [counts[(software, DARK)] for software in (LABVIEW, NEW)]
    hhg = [counts[(software, HHG)] for software in (LABVIEW, NEW)]
    if any(hhg) and not all(darks):
        missing = " or ".join(SOFTWARE_NAMES[software] for software, count in zip((LABVIEW, NEW), darks) if not count)
        notes.append(f"No dark from {missing}: the HHG data are compared without dark subtraction.")
    if any(hhg) and not all(hhg):
        notes.append(f"No HHG from {SOFTWARE_NAMES[LABVIEW if not hhg[0] else NEW]} yet: only the raw look shows it.")
    sequence = [item.software for item in found if item.kind == HHG]
    switches = sum(1 for before, after in zip(sequence, sequence[1:]) if before != after)
    if all(hhg) and switches < 2:
        notes.append("The HHG recordings are not interleaved, so a brightness difference may be laser drift. One more "
                     f"{SOFTWARE_NAMES[sequence[0]]} HHG recording now, after the others, would tell them apart.")
    return notes


def find_blocks(labview_folder: str | Path | None, new_folder: str | Path | None) -> FolderPlan:
    """Find every block in the program folders and put them in recording order.

    Either folder may be None (no data from that program yet), not both.
    Raises ``FileNotFoundError`` when a folder is missing or holds no images of
    its program, and ``ValueError`` when the folders overlap or a folder mixes
    blocks in a way that cannot be split safely.
    """
    labview = Path(labview_folder) if labview_folder is not None else None
    new = Path(new_folder) if new_folder is not None else None
    if labview is None and new is None:
        raise ValueError("Give at least one folder.")
    for folder, label in ((labview, "LabVIEW"), (new, "new-software")):
        if folder is not None and not filesystem_path(folder).is_dir():
            raise FileNotFoundError(f"The {label} folder {folder} does not exist.")
    if labview is not None and new is not None:
        lv_abs, new_abs = Path(os.path.abspath(labview)), Path(os.path.abspath(new))
        if lv_abs == new_abs or lv_abs in new_abs.parents or new_abs in lv_abs.parents:
            raise ValueError("The LabVIEW and new-software folders must be two separate folders, neither inside "
                             "the other.")
    notes: list[str] = []
    found: list[FoundBlock] = []
    if labview is not None:
        found += _find_labview_blocks(labview, notes)
        if not found:
            raise FileNotFoundError(f"No LabVIEW images (.txt + <name>_<n>.bin scans, or .pic files) in {labview}.")
    if new is not None:
        found_new = _find_new_blocks(new, notes)
        if not found_new:
            raise FileNotFoundError(f"No completed new-software .h5 files in {new}.")
        found += found_new
    found.sort(key=lambda item: (item.recorded, item.software, str(item.path).lower()))
    blocks = [Block(order, item.software, item.kind, item.path, item.expected_frames,
                    f"recorded {item.recorded:%Y-%m-%d %H:%M:%S} UTC ({item.time_source})")
              for order, item in enumerate(found, start=1)]
    return FolderPlan(labview, new, blocks, found, notes + _layout_notes(found))


def report_parent(plan: FolderPlan) -> Path:
    """Where the report folder goes: the folder that holds the program folder(s).

    On different drives no folder holds both; then it is the one that holds
    the new-software folder.
    """
    folders = [os.path.abspath(folder) for folder in (plan.labview_folder, plan.new_folder) if folder is not None]
    if len(folders) == 1:
        return Path(folders[0]).parent
    try:
        return Path(os.path.commonpath(folders))
    except ValueError:
        return Path(folders[-1]).parent


def run_folder_comparison(labview_folder: str | Path | None, new_folder: str | Path | None,
                          output_dir: str | Path | None = None, options: ParityOptions | None = None,
                          log=print) -> dict[str, Any]:
    """Find the blocks in the two folders, compare the programs and write the report.

    With one folder (the other ``None``) the report holds the raw look and the
    file checks only, and ``overall`` is ``NOT COMPARED``. The report folder defaults to a new ``parity_report_<UTC time>`` next to
    the two folders. Returns the results dictionary (``overall``,
    ``output_dir``, ``report_html``, ...).
    """
    plan = find_blocks(labview_folder, new_folder)
    log(f"Found {len(plan.blocks)} recording(s), in recording order:")
    log(plan.describe())
    for note in plan.notes:
        log(f"Note: {note}")
    output = Path(output_dir) if output_dir is not None else default_report_folder(report_parent(plan))
    source = [f"{label} folder: `{folder}`" if folder is not None else f"{label} folder: none given"
              for label, folder in (("LabVIEW", plan.labview_folder), ("New-software", plan.new_folder))]
    source.append("Kind (dark if the name has 'dark' or 'bg') and order (recording time) were found from the "
                  "folders; the list is in `blocks_used.csv`.")
    return run_parity_blocks(plan.blocks, output, options, source=source, notes=plan.notes,
                             protected=[f for f in (plan.labview_folder, plan.new_folder) if f is not None], log=log)
