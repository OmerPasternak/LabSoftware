"""Windowless .exe entry points: same programs as the .vbs/.bat, plus a crash report."""
import os
from pathlib import Path
import subprocess
import sys
import time
import types

import pytest

from hhg_control import app_launch
from hhg_control.project_paths import project_root


def gui_scripts_section():
    """[project.gui-scripts] of pyproject.toml as {name: target} (no tomllib on Python 3.10)."""
    entries, inside = {}, False
    for line in (project_root() / "pyproject.toml").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("["):
            inside = line == "[project.gui-scripts]"
        elif inside and "=" in line and not line.startswith("#"):
            name, target = (part.strip().strip('"') for part in line.split("=", 1))
            entries[name] = target
    return entries


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    """Keep the hook, the environment and the crash-log folder local to one test."""
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    # setenv first records the original state, so undo also removes a value
    # the code under test adds with setdefault.
    monkeypatch.setenv("PYTHONIOENCODING", "")
    monkeypatch.delenv("PYTHONIOENCODING")
    monkeypatch.setattr(app_launch, "_title", app_launch._title)
    monkeypatch.setattr(app_launch, "_inside_main", False)
    monkeypatch.setattr(app_launch, "_reported", None)
    monkeypatch.chdir(tmp_path)  # restored afterwards; _run changes the working folder
    dialogs, exits, watchdogs = [], [], []
    monkeypatch.setattr(app_launch, "_show_dialog", dialogs.append)
    monkeypatch.setattr(app_launch.os, "_exit", exits.append)
    monkeypatch.setattr(app_launch, "_start_watchdog", lambda: watchdogs.append(True))
    return types.SimpleNamespace(dialogs=dialogs, exits=exits, watchdogs=watchdogs,
                                 logs=tmp_path / "HHGControl" / "crash_logs")


def fake_gui(monkeypatch, main):
    module = types.ModuleType("fake_lab_gui")
    module.main = main
    monkeypatch.setitem(sys.modules, "fake_lab_gui", module)


def test_three_windowless_launchers_point_at_app_launch():
    assert gui_scripts_section() == {
        "hhg-camera": "hhg_control.app_launch:camera",
        "hhg-tc-motor": "hhg_control.app_launch:tc_motor",
        "hhg-analysis": "hhg_control.app_launch:analysis",
    }
    text = (project_root() / "pyproject.toml").read_text(encoding="utf-8")
    assert "[project.scripts]" not in text  # a console copy would shadow the windowless .exe


@pytest.mark.parametrize("function,title,module", [
    (app_launch.camera, "HHG Camera", "hhg_control.gui.camera.camera_panel"),
    (app_launch.tc_motor, "TC Motor", "hhg_control.tc_motor.gui.motor_panel"),
    (app_launch.analysis, "HHG Analysis", "hhg_control.hhg_analysis.window"),
])
def test_each_launcher_runs_the_same_main_as_the_vbs(monkeypatch, function, title, module):
    calls = []
    monkeypatch.setattr(app_launch, "_run", lambda *args: calls.append(args) or 0)
    assert function() == 0
    assert calls == [(title, module)]
    # The module the .vbs/.bat start with "-m" calls this same main().
    __import__(module)
    assert callable(sys.modules[module].main)


def test_run_installs_report_sets_encoding_and_returns_main_result(monkeypatch, isolated):
    seen = {}
    def main():
        seen["hook"] = sys.excepthook
        seen["encoding"] = os.environ.get("PYTHONIOENCODING")
        return 7
    fake_gui(monkeypatch, main)
    assert app_launch._run("Test GUI", "fake_lab_gui") == 7
    assert seen == {"hook": app_launch._excepthook, "encoding": "utf-8"}
    assert app_launch._inside_main is False
    assert isolated.dialogs == [] and isolated.exits == []


def test_run_keeps_an_existing_encoding_setting(monkeypatch, isolated):
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    fake_gui(monkeypatch, lambda: 0)
    app_launch._run("Test GUI", "fake_lab_gui")
    assert os.environ["PYTHONIOENCODING"] == "cp1252"


def test_error_in_qt_callback_is_logged_shown_and_stops_at_once(monkeypatch, isolated, capsys):
    monkeypatch.setattr(app_launch, "_inside_main", True)  # as while app.exec() runs
    app_launch.install_crash_report("Test GUI")
    try:
        raise RuntimeError("motor reply lost")
    except RuntimeError as exc:
        app_launch._excepthook(type(exc), exc, exc.__traceback__)
    assert isolated.exits == [1]
    assert isolated.watchdogs == [True]
    (log,) = isolated.logs.glob("test_gui_*.log")
    text = log.read_text(encoding="utf-8")
    assert "Test GUI stopped because of an unexpected error" in text
    assert "RuntimeError: motor reply lost" in text
    (message,) = isolated.dialogs
    assert "RuntimeError: motor reply lost" in message and str(log) in message
    # With a console (the .bat), the traceback is still printed there.
    assert "RuntimeError: motor reply lost" in capsys.readouterr().err


def test_program_stops_even_if_the_crash_report_itself_fails(monkeypatch, isolated):
    """Reviewer finding: a failing report must never let a scan carry on."""
    def broken_report(*args):
        raise MemoryError("no memory left to format the traceback")
    monkeypatch.setattr(app_launch, "_report", broken_report)
    monkeypatch.setattr(app_launch, "_inside_main", True)
    with pytest.raises(MemoryError):
        app_launch._excepthook(RuntimeError, RuntimeError("scan step failed"), None)
    assert isolated.exits == [1]
    assert isolated.watchdogs == [True]


def test_program_stops_even_if_the_watchdog_cannot_start(monkeypatch, isolated):
    def no_thread():
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(app_launch, "_start_watchdog", no_thread)
    monkeypatch.setattr(app_launch, "_inside_main", True)
    with pytest.raises(RuntimeError, match="new thread"):
        app_launch._excepthook(RuntimeError, RuntimeError("scan step failed"), None)
    assert isolated.exits == [1]


def test_failed_report_in_main_gets_a_second_chance_at_exit(monkeypatch, isolated):
    calls = []
    real_report = app_launch._report
    def flaky_report(*args):
        calls.append(args[1])
        if len(calls) == 1:
            raise MemoryError("first report failed")
        real_report(*args)
    monkeypatch.setattr(app_launch, "_report", flaky_report)
    def main():
        raise ValueError("bad setting")
    fake_gui(monkeypatch, main)
    with pytest.raises(ValueError) as caught:  # the original error, not the report's
        app_launch._run("Test GUI", "fake_lab_gui")
    app_launch._excepthook(caught.type, caught.value, caught.tb)  # Python's exit-time call
    assert len(calls) == 2
    assert len(list(isolated.logs.glob("*.log"))) == 1


def test_watchdog_really_stops_a_hung_report(monkeypatch):
    stops = []
    monkeypatch.setattr(app_launch.os, "_exit", stops.append)
    monkeypatch.setattr(app_launch, "_WATCHDOG_S", 0.05)
    app_launch._start_watchdog()
    deadline = time.monotonic() + 5
    while not stops and time.monotonic() < deadline:
        time.sleep(0.01)
    assert stops == [1]


def test_error_in_main_itself_is_reported_once_and_exits_normally(monkeypatch, isolated):
    def main():
        raise ValueError("bad setting before the window opened")
    fake_gui(monkeypatch, main)
    with pytest.raises(ValueError) as caught:
        app_launch._run("Test GUI", "fake_lab_gui")
    # Python then passes the same error to sys.excepthook: no second report.
    app_launch._excepthook(caught.type, caught.value, caught.tb)
    assert len(list(isolated.logs.glob("*.log"))) == 1
    assert len(isolated.dialogs) == 1
    assert isolated.exits == []  # normal Python exit path, as today
    assert isolated.watchdogs == []


def test_ctrl_c_in_a_console_is_logged_without_a_dialog(isolated):
    app_launch._excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
    assert isolated.dialogs == []
    assert len(list(isolated.logs.glob("*.log"))) == 1


def test_report_survives_an_unwritable_log_folder(monkeypatch, isolated):
    monkeypatch.setattr(app_launch, "crash_log_dir", lambda: Path("\0invalid"))
    app_launch._excepthook(RuntimeError, RuntimeError("x"), None)
    assert "could not be saved" in isolated.dialogs[0]


def test_dialog_runs_in_a_separate_windowless_process(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("The error dialog is Windows-only")
    seen = {}
    monkeypatch.setattr(app_launch.subprocess, "Popen", lambda args, **kw: seen.update(args=args, **kw))
    app_launch._show_dialog("message")
    assert seen["args"][:3] == [sys.executable, "-I", "-c"]
    assert seen["args"][-2:] == ["message", app_launch._title]
    assert seen["creationflags"] & subprocess.CREATE_NO_WINDOW


CHILD = r"""
import sys, types
from pathlib import Path
from hhg_control import app_launch
app_launch._show_dialog = lambda message: print("DIALOG|" + message.replace("\n", " "), flush=True)
def main():
    from PyQt6.QtCore import QCoreApplication, QTimer
    app = QCoreApplication([])
    def fail():
        raise RuntimeError("error inside a Qt callback")
    QTimer.singleShot(0, fail)
    # Today PyQt aborts the program here; this later step must never run.
    QTimer.singleShot(300, lambda: Path(sys.argv[1]).write_text("kept running"))
    QTimer.singleShot(600, app.quit)
    return app.exec()
module = types.ModuleType("fake_lab_gui"); module.main = main
sys.modules["fake_lab_gui"] = module
sys.exit(app_launch._run("Test GUI", "fake_lab_gui"))
"""


def test_real_qt_error_stops_the_program_before_any_later_step(tmp_path):
    marker = tmp_path / "kept_running.txt"
    environment = dict(os.environ, LOCALAPPDATA=str(tmp_path), QT_QPA_PLATFORM="offscreen",
                       PYTHONPATH=str(project_root() / "src") + os.pathsep + os.environ.get("PYTHONPATH", ""))
    result = subprocess.run([sys.executable, "-c", CHILD, str(marker)], env=environment,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 1, result.stdout + result.stderr
    assert not marker.exists(), "the program kept running after the error"
    assert "RuntimeError: error inside a Qt callback" in result.stderr
    (log,) = (tmp_path / "HHGControl" / "crash_logs").glob("test_gui_*.log")
    assert "error inside a Qt callback" in log.read_text(encoding="utf-8")
    assert "DIALOG|" in result.stdout and str(log) in result.stdout


def test_exe_starts_in_the_checkout_like_the_vbs(monkeypatch, isolated, tmp_path):
    """A shortcut to the .exe starts in .venv\\Scripts; the camera's default data
    folder is <working folder>\\data, so data must still go to LabSoftware\\data."""
    seen = {}
    fake_gui(monkeypatch, lambda: seen.update(cwd=Path.cwd()))
    assert Path.cwd() == tmp_path
    app_launch._run("Test GUI", "fake_lab_gui")
    assert seen["cwd"] == project_root()


def test_exe_outside_a_checkout_keeps_its_working_folder(monkeypatch, isolated, tmp_path):
    import hhg_control.project_paths as project_paths
    def no_checkout():
        raise RuntimeError("installed wheel")
    monkeypatch.setattr(project_paths, "project_root", no_checkout)
    seen = {}
    fake_gui(monkeypatch, lambda: seen.update(cwd=Path.cwd()))
    app_launch._run("Test GUI", "fake_lab_gui")
    assert seen["cwd"] == tmp_path
