"""Open ShowScanGUI in a normal MATLAB window; no Python analysis window."""
from __future__ import annotations
from pathlib import Path
from PyQt6.QtCore import QProcess, QSettings
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox
from .matlab_bridge import PREFERRED_RELEASE, desktop_matlab_launch, matlab_candidates, release_of


def choose_matlab(saved: str) -> Path | None:
    """Pick MATLAB: the preferred release if installed, else the saved choice, else the newest."""
    candidates = matlab_candidates()
    preferred = [path for path in candidates if release_of(path) == PREFERRED_RELEASE]
    if preferred:
        return preferred[0]
    try:
        if saved and Path(saved).is_file():
            return Path(saved)
    except OSError:
        pass
    return candidates[0] if candidates else None


def main(argv=None):
    """Start a visible MATLAB (R2025a when installed) with ShowScanGUI open."""
    app = QApplication.instance() or QApplication([])
    settings = QSettings("HHGControl", "Analysis")
    executable = choose_matlab(str(settings.value("matlab_executable", "")))
    if executable is None:
        selected, _ = QFileDialog.getOpenFileName(None, "Locate MATLAB", "", "MATLAB (matlab.exe)")
        if not selected:
            return 1
        executable = Path(selected)
    settings.setValue("matlab_executable", str(executable))
    program, arguments = desktop_matlab_launch(executable)
    started, _pid = QProcess.startDetached(program, arguments)
    if not started:
        QMessageBox.critical(None, "Analysis startup", f"Could not start MATLAB: {program}")
        return 1
    return 0


class FundamentalAnalysisWindow:
    """Nonvisual compatibility entry point; show launches the sole analyzer."""
    def show(self):
        return main()
