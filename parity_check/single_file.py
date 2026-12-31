"""Everything a report wrote, in one zip file: the single file to pass on.

This only adds a file. The report folder keeps all its other files, and the zip
holds exact copies of them, plus what is otherwise asked for separately:

* ``START_HERE.md``: what is inside, every verdict, and what did not pass;
* the reports made earlier in the same window, so the newest zip is enough;
* the new software's settings of each recording (its first ``.verification.json``);
* the last reading of ``read_camera_settings.bat``, if there is one on this PC.

The recorded images are not in it; ``results.json`` lists their paths.
"""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from hhg_control.program_version import PROGRAM_VERSION
from hhg_control.safe_io import filesystem_path

FOLDER = Path(__file__).resolve().parent  # read_camera_settings.py saves its readings here
PREFIX = "ALL_IN_ONE_"
START_PAGE = "START_HERE.md"
CAMERA_FILES = ("camera_settings.txt", "camera_settings_labview.json", "camera_settings_new.json")
QUIET_VERDICTS = ("PASS", "INFO")  # checks the start page does not list
CONTENTS = {  # file name: what it holds
    "report.md": "the report as text: read this first",
    "report.html": "the same report for a browser, with the graphs",
    "results.json": "every number of the report",
    "raw_look.h5": "the arrays behind the raw pictures: images, counts per column and per image (HDF5)",
    "harmonic_windows.json": "the harmonic windows used",
    "report.txt": "the result of the camera timing check",
    "row_levels.h5": "the level of every row of every image (HDF5)",
}


def _results(folder: Path) -> dict[str, Any]:
    """A report's ``results.json``, or {} without a readable one (the timing check has none)."""
    try:
        found = json.loads(filesystem_path(folder / "results.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _report_files(folder: Path) -> list[tuple[str, Path]]:
    """(name inside the folder, file) of everything in a report folder, without earlier single files."""
    root = filesystem_path(folder)
    return [(path.relative_to(root).as_posix(), path) for path in sorted(root.rglob("*"))
            if path.is_file() and not path.name.startswith(PREFIX)]


def _settings_files(results: dict[str, Any]) -> list[tuple[str, Path]]:
    """(name, file) of the first ``.verification.json`` of each new-software recording that has one."""
    found = []
    for recording in results.get("blocks") or results.get("scans") or []:
        if recording["software"] == "new" and recording["files"]:
            # The first step's, also of a scan recorded downwards, whose files are listed by motor position.
            path = Path(min(recording["files"])).with_suffix(".verification.json")
            if filesystem_path(path).is_file():
                found.append((f"recording_settings/{recording['order']:02d}_{path.name}", filesystem_path(path)))
    return found


def _what(name: str) -> str:
    """What a file inside a report folder holds."""
    if name.startswith("recording_settings/"):
        return "settings the new software saved with this recording: exposure, ROI, motor, gas and so on"
    return CONTENTS.get(name, "graph" if name.endswith(".png") else "")


def _start_page(reports: list[tuple[str, dict[str, Any]]], gone: list[str], camera: list[tuple[str, Path]],
                files: list[tuple[str, Path]]) -> str:
    """The Markdown page that says what is in the zip, for a reader who sees nothing else."""
    lines = ["# LabVIEW vs new software: everything in one file", "",
             f"Made {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC by program version {PROGRAM_VERSION}. Each folder is "
             "one report, with exact copies of its files. Read its `report.md` first. The recorded images are not in "
             "here; each `results.json` lists their paths on the lab PC.", "",
             "## Reports, newest first", "", "| Folder | Verdict |", "| --- | --- |"]
    for name, results in reports:
        verdict = results.get("overall", "see its report.txt")
        lines.append(f"| `{name}` | {verdict}{' (' + results['scope'] + ')' if results.get('scope') else ''} |")
    for path in gone:
        lines.append(f"\nNot included, the folder is no longer there: `{path}`")
    for name, results in reports:
        checks = [check for check in results.get("checks", []) if check["verdict"] not in QUIET_VERDICTS]
        if checks:
            lines += ["", f"## Not passed or not checked in `{name}`", ""]
            lines += [f"- **{check['verdict']}** {check['check']}: {check['detail']}" for check in checks]
    lines += ["", "## Camera settings read back", ""]
    if camera:
        for name, path in camera:
            if name.endswith(".txt"):
                lines += ["```text", path.read_text(encoding="utf-8").rstrip(), "```", ""]
        lines.append("Check the time it was read: it may belong to another recording. The new software sets the exposure "
                     "to 100 ms when it closes, so its column does not show the exposure it recorded with.")
    else:
        lines.append("None on this PC (`read_camera_settings.bat` was not used).")
    lines += ["", "## Files", "", "| File | MB | What it holds |", "| --- | --- | --- |"]
    lines += [f"| `{name}` | {path.stat().st_size / 1e6:.2f} | {_what(name.partition('/')[2])} |" for name, path in files]
    return "\n".join(lines) + "\n"


def write_single_file(folder: Path, earlier: Sequence[Path] = (), settings_folder: Path | None = None) -> Path:
    """Write ``ALL_IN_ONE_<folder name>.zip`` into the finished report ``folder`` and return its path.

    ``earlier`` are report folders to include as well, oldest first; ones that
    were moved or deleted meanwhile are named on the start page.
    ``settings_folder`` holds the camera readings (default: this folder).
    Never overwrites, and leaves no half-written file behind after an error.
    """
    folder = Path(folder)
    reports, gone, files = [], [], []
    for report in [folder, *reversed(earlier)]:
        if not filesystem_path(report).is_dir():
            gone.append(str(report))
            continue
        name = report.name
        while name in [used for used, _ in reports]:  # same name in another place
            name += "_"
        results = _results(report)
        reports.append((name, results))
        files += [(f"{name}/{inside}", path) for inside, path in (*_report_files(report), *_settings_files(results))]
    readings = filesystem_path(settings_folder or FOLDER)
    camera = [(f"camera_settings/{name}", readings / name) for name in CAMERA_FILES if (readings / name).is_file()]
    files += camera
    target = folder / f"{PREFIX}{folder.name}.zip"
    if filesystem_path(target).exists():
        raise FileExistsError(f"{target} already exists.")
    partial = filesystem_path(target.with_suffix(".partial"))
    try:
        # Level 1 halves the big arrays in about a second; higher levels take several times longer for little.
        with zipfile.ZipFile(partial, "x", zipfile.ZIP_DEFLATED, compresslevel=1, strict_timestamps=False) as archive:
            archive.writestr(START_PAGE, _start_page(reports, gone, camera, files))
            for name, path in files:
                archive.write(path, name)
        partial.rename(filesystem_path(target))
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return target


def add_single_file(folder: str | Path, earlier: Sequence[Path] = (), log: Callable[[str], None] = print,
                    settings_folder: Path | None = None) -> Path | None:
    """:func:`write_single_file` for a finished report. Never raises: whatever happens here, the report is complete."""
    path = None
    try:
        path = write_single_file(Path(folder), earlier, settings_folder)
        text = f"Everything in this one file: {path}"
    except Exception as exc:
        text = f"The single file with everything could not be written ({exc}). The report itself is complete."
    try:
        log(text)
    except Exception:  # the window's Stop button acts through the log, but there is nothing left to stop
        pass
    return path
