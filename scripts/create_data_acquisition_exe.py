"""Create "Data acquisition.exe" and "Data Analysis.exe" in the LabSoftware folder.

They are copies of ``.venv\\Scripts\\hhg-camera.exe`` and
``.venv\\Scripts\\hhg-analysis.exe``, the windowless launchers pip builds from
``[project.gui-scripts]`` in pyproject.toml (see hhg_control/app_launch.py).
Double-clicking one does exactly what its ``.vbs`` does:

* Data acquisition.exe = ``run_camera_gui.vbs``: the camera GUI opens in the
  simulated-camera mode, starts in this folder and saves data to ``data`` here
  by default.
* Data Analysis.exe = ``run_hhg_analysis.vbs``: a visible MATLAB window opens
  with the Data Analysis window (ShowScanGUI).

Run once per PC, from the LabSoftware folder, after installing the checkout:

    .\\.venv\\Scripts\\python.exe -m pip install -e . --no-deps
    .\\.venv\\Scripts\\python.exe scripts\\create_data_acquisition_exe.py

Each .exe contains the full path of this PC's .venv, so neither is kept in git
(.gitignore); run this again if .venv is recreated or moved. It never touches
hardware, the venv or any data.
"""
from __future__ import annotations

from pathlib import Path
import shutil
import struct
import sys

TARGET_NAME = "Data acquisition.exe"
LAUNCHERS = {  # program made in the checkout folder -> windowless launcher it copies
    "Data acquisition.exe": "hhg-camera.exe",
    "Data Analysis.exe": "hhg-analysis.exe",
}
WINDOWS_GUI = 2  # PE "subsystem": 2 = windowless program, 3 = console program


def exe_subsystem(path: Path) -> int:
    """Return the PE subsystem of a Windows .exe (2 = windowless GUI, 3 = console)."""
    data = path.read_bytes()
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        raise ValueError(f"{path} is not a Windows program")
    return struct.unpack_from("<H", data, pe + 24 + 68)[0]


def create(root: Path, target_name: str = TARGET_NAME) -> Path:
    """Copy the launcher for target_name (see LAUNCHERS) from root/.venv/Scripts to root; return the new path.

    Raises RuntimeError with instructions when the launcher is missing or is
    still the console version (pyproject change not installed yet).
    """
    source = root / ".venv" / "Scripts" / LAUNCHERS[target_name]
    install = r".\.venv\Scripts\python.exe -m pip install -e . --no-deps"
    if not source.is_file():
        raise RuntimeError(f"{source} does not exist. Install this checkout first:\n  {install}")
    if exe_subsystem(source) != WINDOWS_GUI:
        raise RuntimeError(f"{source} is still the console version. Refresh it first:\n  {install}")
    target = root / target_name
    try:
        shutil.copyfile(source, target)
    except PermissionError as exc:
        raise RuntimeError(f"Could not replace {target}; close {target.stem} and run this again.") from exc
    return target


def main(root: Path | None = None) -> int:
    """Create every program in LAUNCHERS; return 1 if any could not be made."""
    root = Path(__file__).resolve().parents[1] if root is None else root
    status = 0
    for name in LAUNCHERS:
        try:
            target = create(root, name)
        except RuntimeError as exc:
            print(exc, file=sys.stderr)
            status = 1
            continue
        print(f"Created {target}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
