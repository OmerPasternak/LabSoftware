"""Create "Data acquisition.exe" in the LabSoftware folder: the camera GUI, without a console.

It is a copy of ``.venv\\Scripts\\hhg-camera.exe``, the windowless launcher pip
builds from ``[project.gui-scripts]`` in pyproject.toml. Double-clicking it
does exactly what ``run_camera_gui.vbs`` does (see hhg_control/app_launch.py):
the camera GUI opens in the simulated-camera mode, starts in this folder and
saves data to ``data`` here by default.

Run once per PC, from the LabSoftware folder, after installing the checkout:

    .\\.venv\\Scripts\\python.exe -m pip install -e . --no-deps
    .\\.venv\\Scripts\\python.exe scripts\\create_data_acquisition_exe.py

The .exe contains the full path of this PC's .venv, so it is not kept in git
(.gitignore); run this again if .venv is recreated or moved. It never touches
hardware, the venv or any data.
"""
from __future__ import annotations

from pathlib import Path
import shutil
import struct
import sys

TARGET_NAME = "Data acquisition.exe"
WINDOWS_GUI = 2  # PE "subsystem": 2 = windowless program, 3 = console program


def exe_subsystem(path: Path) -> int:
    """Return the PE subsystem of a Windows .exe (2 = windowless GUI, 3 = console)."""
    data = path.read_bytes()
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        raise ValueError(f"{path} is not a Windows program")
    return struct.unpack_from("<H", data, pe + 24 + 68)[0]


def create(root: Path) -> Path:
    """Copy root/.venv/Scripts/hhg-camera.exe to root/"Data acquisition.exe"; return the new path.

    Raises RuntimeError with instructions when the launcher is missing or is
    still the console version (pyproject change not installed yet).
    """
    source = root / ".venv" / "Scripts" / "hhg-camera.exe"
    install = r".\.venv\Scripts\python.exe -m pip install -e . --no-deps"
    if not source.is_file():
        raise RuntimeError(f"{source} does not exist. Install this checkout first:\n  {install}")
    if exe_subsystem(source) != WINDOWS_GUI:
        raise RuntimeError(f"{source} is still the console version. Refresh it first:\n  {install}")
    target = root / TARGET_NAME
    try:
        shutil.copyfile(source, target)
    except PermissionError as exc:
        raise RuntimeError(f"Could not replace {target}; close Data acquisition and run this again.") from exc
    return target


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    try:
        target = create(root)
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"Created {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
