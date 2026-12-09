"""Exercise the real invisible MATLAB server, not just command-line flags."""
from pathlib import Path
import re
import subprocess
import sys
import time

import pytest


def registered_matlab():
    if sys.platform != 'win32':
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, 'Matlab.Application.Single'):
            return True
    except OSError:
        return False


def read_log(log):
    try:
        return log.read_text(encoding='utf-16')
    except (OSError, UnicodeError):
        return ''


def logged_pids(log):
    """PIDs the launcher logged: the COM host (if any) first, then MATLAB itself."""
    text = read_log(log)
    found = (re.search(key + r'=(\d+)', text) for key in ('ServerHostPid', 'ServerPid'))
    return [match.group(1) for match in found if match]


def is_matlab(pid):
    listing = subprocess.run(['tasklist', '/FI', f'PID eq {pid}', '/FO', 'CSV', '/NH'],
                             capture_output=True, text=True).stdout
    return 'matlab.exe' in listing.lower()


def launcher_command(root, command, log):
    """The hidden launcher exactly as matlab_bridge.hidden_matlab_launch builds it, plus 'quiet'."""
    from hhg_control.hhg_analysis.matlab_bridge import hidden_matlab_launch
    program, arguments = hidden_matlab_launch(log)
    script = Path(arguments[arguments.index('-File') + 1])
    assert script == root / 'src/HHG analysis/launch_matlab_hidden.ps1'
    # Same interpreter and options; this test's own MATLAB command; no message box.
    return [program, *arguments[:-2], command, str(log), 'quiet']


def stop_logged_server(log):
    """Stop the hidden server this test started, if it is still running.

    A timeout kills only the launcher, which used to orphan the MATLAB server
    (dozens accumulated on the lab PC). Only the PIDs the launcher logged are
    touched, and only while they are still MATLAB.exe processes. The COM host
    goes first: with /T that also stops MATLAB under it.
    """
    for pid in logged_pids(log):
        if is_matlab(pid):
            subprocess.run(['taskkill', '/PID', pid, '/T', '/F'], capture_output=True)


def all_gone(log, seconds):
    """Wait up to `seconds` for every logged server process to exit."""
    pids = logged_pids(log)
    deadline = time.monotonic() + seconds
    while any(is_matlab(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(2)
    return bool(pids) and not any(is_matlab(pid) for pid in pids)


@pytest.mark.skipif(not registered_matlab(), reason='MATLAB COM server is not installed')
def test_real_server_stays_hidden_and_only_analyzer_opens(tmp_path):
    root=Path(__file__).resolve().parents[1]
    folder=str(root/'src/HHG analysis/matlab').replace("'", "''")
    command=(f"addpath('{folder}');f=hhg_analysis_app('','show_scan',false);"
             "assert(strcmp(get(f,'WindowStyle'),'normal'));"
             "assert(strcmp(get(groot,'DefaultFigureWindowStyle'),'normal'));"
             "assert(numel(findall(groot,'Type','figure'))==1);"
             "t=timer('StartDelay',3,'TimerFcn',@(~,~)close('all','force'));start(t)")
    log=tmp_path/'hidden_backend.log'
    try:
        # 300 s only guards against a hang: a normal run took 82 s on the lab PC
        # under heavy memory pressure (2026-12-08), close to the old 120 s.
        result=subprocess.run(launcher_command(root, command, log),timeout=300)
        # Measured before the cleanup below, which would otherwise hide a leak.
        gone=all_gone(log, 30)
    finally:
        stop_logged_server(log)
    output=log.read_text(encoding='utf-16')
    assert result.returncode==0,output
    assert re.search(r'ServerPid=\d+', output)
    assert 'BackendVisible=0' in output
    assert 'AnalyzerReady; BackendVisible=0' in output
    # The launcher itself quit the server: no failed quit, no self-exit.
    assert 'QuitFailed' not in output
    assert 'ServerExited' not in output
    assert gone, 'MATLAB (or its COM host) still ran 30 s after the analyzer closed: '+output


@pytest.mark.skipif(not registered_matlab(), reason='MATLAB COM server is not installed')
def test_server_exits_after_its_window_closes_even_if_the_launcher_died(tmp_path):
    """The 2026-12-08 leak: the launcher script dies while the analyzer is open.

    The server, including its COM host process, must still exit by itself once
    its last window closes (hhg_exit_when_unused.m), instead of staying hidden
    in memory for good.
    """
    root=Path(__file__).resolve().parents[1]
    folder=str(root/'src/HHG analysis/matlab').replace("'", "''")
    # The analyzer closes itself 20 s after opening, i.e. after the launcher is gone.
    command=(f"addpath('{folder}');f=hhg_analysis_app('','show_scan',false);"
             "t=timer('StartDelay',20,'TimerFcn',@(~,~)close('all','force'));start(t)")
    log=tmp_path/'hidden_backend.log'
    launcher=subprocess.Popen(launcher_command(root, command, log))
    try:
        deadline=time.monotonic()+300
        while 'AnalyzerReady' not in read_log(log):
            assert launcher.poll() is None, read_log(log)
            assert time.monotonic()<deadline, 'analyzer never became ready: '+read_log(log)
            time.sleep(0.5)
        launcher.kill()  # the launcher only: exactly what orphaned the servers before
        launcher.wait(timeout=30)
        assert all(is_matlab(pid) for pid in logged_pids(log)), read_log(log)
        # 20 s until the window closes, about 30 s idle grace, then a wide margin.
        assert all_gone(log, 180), ('the hidden MATLAB server (or its COM host) outlived '
                                    'its window and its launcher: ' + read_log(log))
    finally:
        if launcher.poll() is None:
            launcher.kill()
        stop_logged_server(log)
