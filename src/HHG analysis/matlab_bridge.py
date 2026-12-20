"""Locate and start MATLAB for ShowScanGUI, without a shell or hardware."""

from __future__ import annotations

import os
from pathlib import Path
import shutil

PREFERRED_RELEASE = "R2025a"
"""MATLAB release the analysis targets: it has the Signal Processing, Curve
Fitting and Statistics toolboxes the original lab scripts call (findpeaks, fit,
pca). It is chosen whenever it is installed."""


def release_of(executable: Path) -> str:
    """Release folder name of ``...\\MATLAB\\<release>\\bin\\matlab.exe``."""
    return executable.parent.parent.name


def matlab_candidates() -> list[Path]:
    """Installed MATLAB launchers: the preferred release first, then newest first."""
    candidates = list((Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "MATLAB").glob("R*/bin/matlab.exe"))
    candidates.sort(reverse=True)
    candidates.sort(key=lambda path: release_of(path) != PREFERRED_RELEASE)
    executable = shutil.which("matlab")
    if executable:
        candidates.append(Path(executable))
    return list(dict.fromkeys(p.resolve() for p in candidates if p.is_file()))


def companion_directory() -> Path:
    """Return packaged MATLAB resources, independent of the working directory."""
    return Path(__file__).resolve().parent / "matlab"


def desktop_matlab_launch(executable: Path) -> tuple[str, list[str]]:
    """Open a normal, visible MATLAB desktop with ShowScanGUI ready.

    The analysis folder is added to that session's path only (nothing is
    saved to the user's pathdef). Scripts then run from the same MATLAB window,
    as on the lab PC. A startup error is printed in its command window.
    """
    folder = str(companion_directory()).replace("'", "''")
    command = (f"try, addpath('{folder}'); hhg_analysis_start; "
               "catch hhg_error, disp(getReport(hhg_error,'extended','hyperlinks','off')); end")
    return str(executable), ["-r", command]
