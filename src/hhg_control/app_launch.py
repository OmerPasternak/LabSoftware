"""Entry points for the windowless lab programs (hhg-camera.exe, hhg-tc-motor.exe, hhg-analysis.exe).

pip builds one .exe per function below from ``[project.gui-scripts]`` in
pyproject.toml. Each .exe runs pythonw.exe, so no console window opens. Each
function prepares the same start conditions as the .vbs and .bat launchers
and then calls the same ``main()`` that they run, so the programs behave
identically:

* the working folder becomes the LabSoftware checkout (the .vbs/.bat start
  there; a Windows shortcut to the .exe starts in .venv\\Scripts). The camera
  window's default data folder is ``<working folder>\\data``, so data still
  goes to ``LabSoftware\\data``. Outside a source checkout (an installed
  wheel) the working folder is left unchanged;
* PYTHONIOENCODING=utf-8, which analysis scripts started by the camera
  window inherit (the window decodes their output as UTF-8).

The .exe runs the checkout this .venv was installed from
(``pip install -e .``), whereas a .vbs always runs the checkout it sits in.

Crash report. Without a console an unexpected error would make the window
vanish with no trace. Instead:

1. The traceback is written to ``%LOCALAPPDATA%\\HHGControl\\crash_logs``
   and, when a console exists (e.g. run from a terminal), printed there too.
2. A small error dialog naming the log file is shown by a *separate* process.
3. The program stops at once, as it does today on such an error (PyQt aborts
   the program after an unhandled error in a Qt callback).

The dialog must not belong to this process: while a dialog waits for OK, its
message loop would keep Qt timers, scans and worker threads running, so a
scan could keep moving the motor after the error. The exit is guaranteed even
if writing the report fails, and a 2 s watchdog stops the program even if the
report hangs (e.g. a stalled disk).

Errors raised before or after the Qt event loop (inside ``main()`` itself)
are reported the same way and then end the program through the normal Python
exit path, as they do today. Errors in plain Python ``threading.Thread``
workers are not covered: as today (and as with the .vbs) they end only that
thread and, without a console, leave no trace.
"""

from __future__ import annotations

from datetime import datetime
import importlib
import os
from pathlib import Path
import subprocess
import sys
import threading
import traceback

# Runs in the separate dialog process: a native Windows message box (error
# icon, brought to the front, kept on top).
_DIALOG_CODE = (
    "import ctypes, sys; "
    "ctypes.windll.user32.MessageBoxW(None, sys.argv[1], sys.argv[2], 0x10 | 0x10000 | 0x40000)"
)
_WATCHDOG_S = 2.0

_title = "HHG program"
# True while main() runs: an error that reaches sys.excepthook then came from
# a Qt callback (PyQt calls the hook there), and the program must stop now.
_inside_main = False
_reported: BaseException | None = None


def crash_log_dir() -> Path:
    """Folder for crash logs: %LOCALAPPDATA%\\HHGControl\\crash_logs (home folder if unset)."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "HHGControl" / "crash_logs"


def _write_log(text: str) -> Path | None:
    """Save one crash report; return its path, or None if it could not be written."""
    try:
        folder = crash_log_dir()
        folder.mkdir(parents=True, exist_ok=True)
        slug = "".join(c if c.isalnum() else "_" for c in _title.lower()).strip("_")
        path = folder / f"{slug}_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
        header = (
            f"{_title} stopped because of an unexpected error.\n"
            f"Time: {datetime.now().isoformat(timespec='seconds')}\n"
            f"Python: {sys.executable} {sys.version.split()[0]}\n"
            f"Working folder: {os.getcwd()}\n\n"
        )
        path.write_text(header + text, encoding="utf-8")
        return path
    except Exception:
        return None


def _show_dialog(message: str) -> None:
    """Show an error box from a separate, windowless process (Windows only)."""
    if sys.platform != "win32":
        return
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen([sys.executable, "-I", "-c", _DIALOG_CODE, message[:4000], _title],
                         creationflags=flags, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _report(exc_type, exc, tb) -> None:
    """Log, print (when a console exists) and show one unexpected error."""
    global _reported
    text = "".join(traceback.format_exception(exc_type, exc, tb))
    log = _write_log(text)
    stream = sys.stderr or sys.__stderr__
    if stream is not None:
        try:
            stream.write(text)
            stream.flush()
        except Exception:
            pass
    if not issubclass(exc_type, KeyboardInterrupt):  # Ctrl+C in a console: no dialog.
        where = f"Details were saved to:\n{log}" if log else "The details could not be saved."
        last = text.strip().splitlines()[-1] if text.strip() else exc_type.__name__
        _show_dialog(f"{_title} stopped because of an unexpected error:\n\n{last}\n\n{where}")
    # Marked only once reported: if reporting failed, Python's own exit-time
    # call to sys.excepthook gets another chance to report the error.
    _reported = exc


def _start_watchdog() -> None:
    """Stop the program after _WATCHDOG_S even if the crash report itself hangs."""
    timer = threading.Timer(_WATCHDOG_S, os._exit, (1,))
    timer.daemon = True
    timer.start()


def _excepthook(exc_type, exc, tb) -> None:
    """sys.excepthook: report the error; stop at once if it came from a Qt callback."""
    if exc is not None and exc is _reported:
        return  # Already reported by _run; Python is now exiting normally.
    stop = _inside_main
    try:
        if stop:
            _start_watchdog()
        _report(exc_type, exc, tb)
    finally:
        if stop:
            # PyQt would otherwise carry on after the hook returns. Stop now, as
            # PyQt's default abort does: no further Qt callbacks or scan steps.
            os._exit(1)


def install_crash_report(title: str) -> None:
    """Make unexpected errors produce a crash log and an error dialog (see module docstring)."""
    global _title
    _title = title
    sys.excepthook = _excepthook


def _start_in_checkout() -> None:
    """Work in the LabSoftware checkout, as the .vbs/.bat do; unchanged outside a checkout."""
    from hhg_control.project_paths import project_root
    try:
        os.chdir(project_root())
    except RuntimeError:
        pass


def _run(title: str, module_name: str):
    """Install the crash report, match the .vbs/.bat start conditions, then run ``main()``."""
    global _inside_main
    install_crash_report(title)
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    _start_in_checkout()
    main = importlib.import_module(module_name).main
    _inside_main = True
    try:
        return main()
    except Exception as exc:
        _inside_main = False
        try:
            _report(type(exc), exc, exc.__traceback__)
        except Exception:
            pass  # never let the report replace the original error
        raise
    finally:
        _inside_main = False


def camera():
    """hhg-camera.exe: the camera window (starts with the simulated camera)."""
    return _run("HHG Camera", "hhg_control.gui.camera.camera_panel")


def tc_motor():
    """hhg-tc-motor.exe: the TC motor window (starts disconnected, in Mock mode)."""
    return _run("TC Motor", "hhg_control.tc_motor.gui.motor_panel")


def analysis():
    """hhg-analysis.exe: opens a visible MATLAB with the Data Analysis window (ShowScanGUI)."""
    return _run("HHG Analysis", "hhg_control.hhg_analysis.window")
