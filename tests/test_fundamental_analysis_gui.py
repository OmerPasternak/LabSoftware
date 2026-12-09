"""One analyzer, with no intermediate Python window."""
from pathlib import Path
import subprocess
from hhg_control.hhg_analysis import matlab_bridge, window
from hhg_control.hhg_analysis.matlab_bridge import hidden_matlab_launch


def test_direct_launch_has_no_intermediate_widget(qtbot, monkeypatch, tmp_path):
    exe=tmp_path/'matlab.exe'; exe.touch()
    monkeypatch.setattr(window, 'matlab_candidates', lambda: [exe])
    class Settings:
        def __init__(self,*args): pass
        def value(self,*args): return ''
        def setValue(self,*args): pass
    monkeypatch.setattr(window,'QSettings',Settings)
    monkeypatch.setattr(window.QStandardPaths,'writableLocation',lambda *_: str(tmp_path))
    calls=[]
    monkeypatch.setattr(window,'start_without_window',lambda *args: (calls.append(args) or 123))
    before=set(window.QApplication.topLevelWidgets())
    assert window.main()==0
    assert set(window.QApplication.topLevelWidgets())==before
    assert len(calls)==1
    assert calls[0][0].lower().endswith('powershell.exe')
    assert any("'show_scan',false" in arg for arg in calls[0][1])


def test_failed_start_reports_instead_of_raising(qtbot, monkeypatch, tmp_path):
    exe=tmp_path/'matlab.exe'; exe.touch()
    monkeypatch.setattr(window, 'matlab_candidates', lambda: [exe])
    class Settings:
        def __init__(self,*args): pass
        def value(self,*args): return ''
        def setValue(self,*args): pass
    monkeypatch.setattr(window,'QSettings',Settings)
    monkeypatch.setattr(window.QStandardPaths,'writableLocation',lambda *_: str(tmp_path))
    def refuse(*args):
        raise OSError('Could not start the analysis interface.')
    monkeypatch.setattr(window,'start_without_window',refuse)
    shown=[]
    monkeypatch.setattr(window.QMessageBox,'critical',lambda *args: shown.append(args))
    assert window.main()==1
    assert shown and 'Could not start' in shown[0][2]


def test_engine_supports_interactive_workspace_without_starting_desktop():
    program,args=hidden_matlab_launch(Path('test.log'))
    assert Path(program).name.lower()=='powershell.exe'
    assert Path(program).parent.name.lower()=='v1.0'
    helper=Path(args[args.index('-File')+1])
    assert helper.name=='launch_matlab_hidden.ps1' and helper.is_file()
    # The launcher's own arguments follow the script, in the order it reads them.
    assert args[-1]=='test.log'
    assert "'show_scan',false" in args[-2]
    assert '-automation' not in args


def test_launcher_starts_hidden_and_detached(monkeypatch):
    """No console window may appear, and the launcher must outlive its caller."""
    seen={}
    class Process:
        pid=4321
    def popen(command, **kwargs):
        seen.update(command=command, **kwargs)
        return Process()
    monkeypatch.setattr(matlab_bridge.subprocess,'Popen',popen)
    assert matlab_bridge.start_without_window('prog.exe',['a','b c'])==4321
    assert seen['command']==['prog.exe','a','b c']
    assert seen['creationflags'] & subprocess.CREATE_NO_WINDOW
    assert seen['creationflags'] & subprocess.CREATE_NEW_PROCESS_GROUP
    assert seen['stdin'] is subprocess.DEVNULL


def test_matlab_launch_no_longer_needs_vbscript():
    """Windows is removing VBScript; the analysis path must not depend on it."""
    program,args=hidden_matlab_launch(Path('test.log'))
    assert 'wscript' not in program.lower()
    assert not any(arg.lower().endswith('.vbs') for arg in args)
    helper=Path(args[args.index('-File')+1])
    # Windows PowerShell 5.1 misreads non-ASCII in a UTF-8 file without a BOM.
    helper.read_bytes().decode('ascii')
