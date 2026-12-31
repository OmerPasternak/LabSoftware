"""The five parts of the LabVIEW vs new-software check: find the recordings, run one part.

* ``dark``: plain-HHG darks (laser blocked).
* ``hhg``: plain HHG, minus the darks given with it.
* ``tc-dark``: darks taken in the TC scan mode.
* ``tc-scan``: TC (two-colour) scans, minus the TC darks given with them.
* ``trigger``: darks recorded with the external trigger: the dark comparison plus the trigger timing.

The caller says which part the data belong to, so file and folder names do not
matter. A LabVIEW recording is its header (``.txt``, or ``.tcs`` for TC scans)
and the ``.bin`` images next to it whose names start with the header's name, as
in ShowScanGUI; every ``.bin`` must have the size the header gives. A
new-software recording is all ``.h5`` files of one run (by the run id stored in
them). A folder can hold several recordings and sub-folders; picking a single
file picks the recording it belongs to.

Recording order: new software, the acquisition start stored in the first
``.h5`` file; LabVIEW, the modification time of its earliest image. Both
programs run on the lab PC, so both times come from one clock. Copying files
keeps their modification time; re-saving or exporting them does not.

Everything here only reads the data. Each run writes a new
``parity_report_<part>_<UTC time>`` folder outside the data folders.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from hhg_control.safe_io import filesystem_path
from hhg_control.camera.analysis.hdf5_io import get_scan_metadata
from .software_parity import (
    DARK,
    HHG,
    LABVIEW,
    LABVIEW_HEADERS,
    NEW,
    SOFTWARE_NAMES,
    Block,
    ParityOptions,
    _natural_key,
    _plain,
    check_labview_files,
    default_report_folder,
    find_labview_recording,
    labview_image_size,
    labview_recordings,
    run_parity_blocks,
)
from .single_file import add_single_file

PART_DARK, PART_HHG, PART_TC_DARK, PART_TC_SCAN, PART_TRIGGER = "dark", "hhg", "tc-dark", "tc-scan", "trigger"
DEFAULT_TRIGGER_HZ = 1000.0  # the laser's repetition rate
PART_TITLES = {PART_DARK: "plain HHG, dark", PART_HHG: "plain HHG", PART_TC_DARK: "TC scan, dark",
               PART_TC_SCAN: "TC scan", PART_TRIGGER: "external trigger, dark"}
DARK_PART_OF = {PART_HHG: PART_DARK, PART_TC_SCAN: PART_TC_DARK}  # whose darks a part subtracts

_START_TIME_ATTRS = ("acquisition_timestamp_utc_iso8601", "timestamp_utc")
REPORT_PREFIX = "parity_report_"


@dataclass(frozen=True)
class Recording:
    """One recording made with one program, as found on disk."""

    software: str
    path: Path  # its folder if the folder holds nothing else, otherwise one of its files
    files: tuple[Path, ...]
    recorded: datetime  # UTC
    time_source: str
    header: Path | None = None  # LabVIEW .txt/.tcs
    images: int | None = None  # images saved; LabVIEW: None if the header does not give the image size
    expected_images: int | None = None  # new software: images requested
    image_size: tuple[int, int] | None = None  # (width, height); LabVIEW: from the header

    @property
    def name(self) -> str:
        return self.path.name if self.path.is_dir() else self.path.stem

    def describe(self) -> str:
        """One line for a list: name, size and local recording time."""
        if self.software == NEW:
            count = f"{self.images} images" + (f" in {len(self.files)} steps" if len(self.files) > 1 else "")
        else:
            suffixes = "/".join(sorted({path.suffix.lower() for path in self.files}))
            count = f"{self.header.name if self.header else 'no header'}: {len(self.files)} {suffixes}, " \
                + (f"{self.image_size[0]} x {self.image_size[1]} px" if self.image_size else "size not in the header")
        return f"{self.name}   ({count}, {self.recorded.astimezone():%d %b %H:%M})"


# --------------------------------------------------------------------------
# Finding recordings
# --------------------------------------------------------------------------

def _folders(root: Path) -> Iterator[Path]:
    """``root`` and every folder below it, in natural name order, skipping reports and hidden folders."""
    yield root
    for child in sorted((path for path in root.iterdir() if path.is_dir()), key=_natural_key):
        if not child.name.startswith(".") and not child.name.lower().startswith(REPORT_PREFIX):
            yield from _folders(child)


def _new_start_time(files: list[tuple[Path, dict[str, Any]]]) -> tuple[datetime, str]:
    """Acquisition start of a new-software recording (UTC) and where it came from."""
    for key in _START_TIME_ATTRS:
        text = str(_plain(files[0][1].get(key, ""))).strip()
        try:
            started = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            continue
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        return started.astimezone(timezone.utc), "start time in the .h5 file"
    return _file_time([path for path, _ in files]), "file modification time"


def _file_time(paths: Sequence[Path]) -> datetime:
    return datetime.fromtimestamp(min(os.path.getmtime(filesystem_path(path)) for path in paths), timezone.utc)


def _new_recordings(folder: Path) -> list[Recording]:
    """The new-software recordings directly in ``folder``, one per run id."""
    runs: dict[str, list[tuple[Path, dict[str, Any]]]] = {}
    for path in sorted(folder.glob("*.h5"), key=_natural_key):
        meta = get_scan_metadata(path)
        if len(tuple(meta.get("dataset_shape", ()))) != 3:
            continue  # not a camera file
        runs.setdefault(str(_plain(meta.get("run_id", ""))), []).append((path, meta))
    found = []
    for files in runs.values():
        files.sort(key=lambda item: int(item[1].get("scan_step_index", 0)))
        recorded, source = _new_start_time(files)
        requested = [meta.get("num_frames") for _, meta in files]
        shape = files[0][1]["dataset_shape"]
        found.append(Recording(
            NEW, folder if len(runs) == 1 else files[0][0], tuple(path for path, _ in files), recorded, source,
            images=sum(int(meta["dataset_shape"][0]) for _, meta in files),
            expected_images=None if None in requested else sum(int(_plain(value)) for value in requested),
            image_size=(int(shape[2]), int(shape[1]))))
    return found


def _labview(recording) -> Recording:
    """The recording with the size its header gives; ``ValueError`` if an image file does not have that size."""
    try:
        width, height, _ = labview_image_size(recording, ParityOptions())
    except ValueError:  # no size in the header: the new software's is used when comparing
        size = images = None
    else:
        size, images = (width, height), check_labview_files(recording, width, height)
    return Recording(LABVIEW, recording.path, recording.images, _file_time(recording.images),
                     "file time of the first image", header=recording.header, images=images, image_size=size)


def find_recordings(path: str | Path, software: str) -> list[Recording]:
    """Every recording of one program at ``path``, in recording order.

    ``path`` is a folder (searched with its sub-folders) or one file of a
    recording: LabVIEW header or image, new-software ``.h5``. Raises
    ``FileNotFoundError`` when there is nothing of that program.
    """
    path = Path(path)
    if not filesystem_path(path).exists():
        raise FileNotFoundError(f"{path} does not exist.")
    if path.is_file():
        if software == LABVIEW:
            return [_labview(find_labview_recording(path))]
        if path.suffix.lower() != ".h5":
            raise ValueError(f"{path.name} is not a new-software .h5 file.")
        return [recording for recording in _new_recordings(path.parent) if path in recording.files]
    found: list[Recording] = []
    for folder in _folders(path):
        found += _new_recordings(folder) if software == NEW else [_labview(r) for r in labview_recordings(folder)]
    if not found and software == NEW and interrupted_folders(path):
        raise FileNotFoundError(f"{path} holds only interrupted .h5.partial files, no completed .h5 file.")
    if not found:
        wanted = "completed .h5 files" if software == NEW else f"LabVIEW images (.bin with {' or '.join(LABVIEW_HEADERS)})"
        raise FileNotFoundError(f"No {wanted} in {path}.")
    return sorted(found, key=lambda item: (item.recorded, str(item.path).lower()))


def interrupted_folders(path: str | Path) -> list[Path]:
    """Folders at or below ``path`` that hold only interrupted ``.h5.partial`` files, so nothing is read there."""
    path = Path(path)
    if not path.is_dir():
        return []
    return [folder for folder in _folders(path)
            if any(folder.glob("*.h5.partial")) and not any(folder.glob("*.h5"))]


# --------------------------------------------------------------------------
# Running one part
# --------------------------------------------------------------------------

def make_blocks(recordings: Sequence[Recording], darks: Sequence[Recording], kind: str) -> list[Block]:
    """Blocks in recording order; ``darks`` are only there to be subtracted."""
    tagged = [(item, kind) for item in recordings] + [(item, DARK) for item in darks]
    tagged.sort(key=lambda pair: (pair[0].recorded, pair[0].software, str(pair[0].path).lower()))
    return [Block(order, item.software, item_kind, item.path, item.expected_images,
                  f"recorded {item.recorded:%Y-%m-%d %H:%M:%S} UTC ({item.time_source})", item.files, item.header)
            for order, (item, item_kind) in enumerate(tagged, start=1)]


def usable_darks(darks: Sequence[Recording]) -> list[Recording]:
    """The darks if both programs have one, else none: subtract from both programs or from neither."""
    return list(darks) if {item.software for item in darks} == {LABVIEW, NEW} else []


def part_notes(part: str, recordings: Sequence[Recording], darks: Sequence[Recording]) -> list[str]:
    """What this set of recordings cannot show, in one line each."""
    programs = {item.software for item in recordings}
    if len(programs) < 2:
        return [f"Only {SOFTWARE_NAMES[next(iter(programs))]} recordings: nothing to compare yet."]
    notes = []
    if part in DARK_PART_OF:
        if not usable_darks(darks):
            notes.append("No darks subtracted (they are needed from both programs), so the camera's dark level "
                         "is part of every brightness.")
        order = [item.software for item in sorted(recordings, key=lambda item: item.recorded)]
        if sum(1 for before, after in zip(order, order[1:]) if before != after) < 2:
            notes.append("A brightness difference may be laser drift. One more "
                         f"{SOFTWARE_NAMES[order[0]]} recording now, after the others, would tell them apart.")
    return notes


def report_home(data_folders: Sequence[Path]) -> Path:
    """Where a report goes: the closest folder that holds all the data and is not itself a data folder."""
    folders = [Path(os.path.abspath(folder)) for folder in data_folders]
    try:
        home = Path(os.path.commonpath([str(folder) for folder in folders]))
    except ValueError:  # different drives
        home = folders[-1]
    while any(home == folder or folder in home.parents for folder in folders):
        if home == home.parent:  # data directly on a drive's top folder
            return Path.home() / "parity_reports"
        home = home.parent
    return home


def run_part(part: str, recordings: Sequence[Recording], darks: Sequence[Recording] = (),
             output_dir: str | Path | None = None, options: ParityOptions | None = None,
             log=print, earlier_reports: Sequence[Path] = ()) -> dict[str, Any]:
    """Compare the recordings of one part and write its report; return the results.

    ``darks`` are the recordings of the matching dark part, for ``hhg`` and
    ``tc-scan``. They are subtracted only if both programs have one. The
    results hold ``overall``, ``output_dir`` and ``report_html``. The report
    folder also gets one zip with everything, including ``earlier_reports``
    (report folders); see :mod:`parity_check.single_file`.
    """
    if part not in PART_TITLES:
        raise ValueError(f"Unknown part {part!r}; choose one of {', '.join(PART_TITLES)}.")
    if not recordings:
        raise ValueError("Choose at least one recording.")
    options = options or ParityOptions()
    size = next((item.image_size for item in (*recordings, *darks)
                 if item.software == NEW and item.image_size is not None), None)
    options = replace(options, fallback_shape=options.fallback_shape or size, trigger_rate_hz=(
        options.trigger_rate_hz or DEFAULT_TRIGGER_HZ) if part == PART_TRIGGER else None)
    subtract = usable_darks(darks) if part in DARK_PART_OF else []
    notes = part_notes(part, recordings, darks)
    data_folders = [item.path if item.path.is_dir() else item.path.parent for item in (*recordings, *subtract)]
    output = Path(output_dir) if output_dir is not None \
        else default_report_folder(report_home(data_folders), part.replace("-", "_"))
    log(f"{PART_TITLES[part]}: {len(recordings)} recording(s)" + (f", {len(subtract)} dark(s)" if subtract else ""))
    for note in notes:
        log(f"Note: {note}")
    kind = HHG if part in (PART_HHG, PART_TC_SCAN) else DARK
    blocks = make_blocks(recordings, subtract, kind)
    if part == PART_TC_SCAN:
        from .software_parity_tc import run_tc_scan

        results = run_tc_scan(blocks, output, options, notes=notes, log=log)
    else:
        results = run_parity_blocks(blocks, output, replace(options, focus=kind),
                                    notes=notes, title=PART_TITLES[part], log=log)
    add_single_file(output, earlier_reports, log)
    return results
