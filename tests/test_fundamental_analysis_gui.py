"""One analyzer in a normal MATLAB window, with no intermediate Python window."""
from pathlib import Path
from PyQt6.QtCore import QProcess
from hhg_control.hhg_analysis import matlab_bridge, window
from hhg_control.hhg_analysis.matlab_bridge import desktop_matlab_launch


def fake_matlab(root, release):
    exe = root / "MATLAB" / release / "bin" / "matlab.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    return exe.resolve()


class Settings:
    def __init__(self, *args): pass
    def value(self, *args): return ''
    def setValue(self, *args): pass


def test_candidates_put_the_preferred_release_first(monkeypatch, tmp_path):
    newest = fake_matlab(tmp_path, "R2026b")
    preferred = fake_matlab(tmp_path, matlab_bridge.PREFERRED_RELEASE)
    older = fake_matlab(tmp_path, "R2024b")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setattr(matlab_bridge.shutil, "which", lambda _name: None)
    assert matlab_bridge.matlab_candidates() == [preferred, newest, older]


def test_direct_launch_opens_visible_matlab_with_preferred_release(qtbot, monkeypatch, tmp_path):
    newest = fake_matlab(tmp_path, "R2026b")
    preferred = fake_matlab(tmp_path, "R2025a")
    monkeypatch.setattr(window, 'matlab_candidates', lambda: [newest, preferred])
    monkeypatch.setattr(window, 'QSettings', Settings)
    calls = []
    monkeypatch.setattr(QProcess, 'startDetached', lambda *args: (calls.append(args) or (True, 123)))
    before = set(window.QApplication.topLevelWidgets())
    assert window.main() == 0
    assert set(window.QApplication.topLevelWidgets()) == before
    assert len(calls) == 1
    program, arguments = calls[0]
    assert Path(program) == preferred
    assert arguments[0] == '-r' and 'hhg_analysis_start' in arguments[1]


def test_failed_start_reports_instead_of_raising(qtbot, monkeypatch, tmp_path):
    preferred = fake_matlab(tmp_path, "R2025a")
    monkeypatch.setattr(window, 'matlab_candidates', lambda: [preferred])
    monkeypatch.setattr(window, 'QSettings', Settings)
    monkeypatch.setattr(QProcess, 'startDetached', lambda *args: (False, 0))
    shown = []
    monkeypatch.setattr(window.QMessageBox, 'critical', lambda *args: shown.append(args))
    assert window.main() == 1
    assert len(shown) == 1 and 'Could not start MATLAB' in shown[0][2]


def test_preferred_release_wins_over_a_saved_choice(tmp_path, monkeypatch):
    preferred = fake_matlab(tmp_path, "R2025a")
    saved = fake_matlab(tmp_path / "other", "R2026b")
    monkeypatch.setattr(window, 'matlab_candidates', lambda: [preferred, saved])
    assert window.choose_matlab(str(saved)) == preferred


def test_saved_choice_is_used_when_preferred_release_is_missing(tmp_path, monkeypatch):
    newest = fake_matlab(tmp_path, "R2026b")
    saved = fake_matlab(tmp_path / "other", "R2024b")
    monkeypatch.setattr(window, 'matlab_candidates', lambda: [newest])
    assert window.choose_matlab(str(saved)) == saved
    assert window.choose_matlab('') == newest


def test_launch_is_a_normal_desktop_session():
    program, args = desktop_matlab_launch(Path('C:/MATLAB/R2025a/bin/matlab.exe'))
    assert program.endswith('matlab.exe')
    assert not any(flag in args for flag in ('-automation', '-batch', '-nodesktop', '-noFigureWindows'))
    assert args[0] == '-r' and 'exit' not in args[1]
    assert f"addpath('{matlab_bridge.companion_directory()}')" in args[1]
