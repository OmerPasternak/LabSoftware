"""Locate and start the offline MATLAB companion without a shell or hardware."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess


def matlab_candidates() -> list[Path]:
    """Find installed MATLAB launchers, preferring the newest local release."""
    candidates = list((Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "MATLAB").glob("R*/bin/matlab.exe"))
    candidates.sort(reverse=True)
    executable = shutil.which("matlab")
    if executable:
        candidates.append(Path(executable))
    return list(dict.fromkeys(p.resolve() for p in candidates if p.is_file()))


def companion_directory() -> Path:
    """Return packaged MATLAB resources, independent of the working directory."""
    return Path(__file__).resolve().parent / "matlab"


def hidden_matlab_launch(log_path: Path) -> tuple[str, list[str]]:
    """Build the command that opens the analyzer in a dedicated invisible COM backend.

    Windows PowerShell 5.1 (part of Windows) runs launch_matlab_hidden.ps1,
    which replaced a VBScript helper because Windows is removing VBScript.
    Start the result with start_without_window so no console appears.
    """
    folder = str(companion_directory()).replace("'", "''")
    command = f"addpath('{folder}'); hhg_analysis_app('','show_scan',false)"
    host = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    helper = Path(__file__).resolve().parent / "launch_matlab_hidden.ps1"
    return str(host), ["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                       "-File", str(helper), command, str(log_path)]


def start_without_window(program: str, arguments: list[str]) -> int:
    """Start a console program in the background with no visible window; return its PID.

    CREATE_NO_WINDOW gives the program its own hidden console, so nothing
    flashes on screen and closing the caller's console does not stop it.
    CREATE_NEW_PROCESS_GROUP keeps Ctrl+C in the caller's console from reaching
    it. The program keeps running after the caller exits. Raises OSError when
    it cannot be started.
    """
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    process = subprocess.Popen([program, *arguments], creationflags=flags, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return process.pid


def matlab_arguments(log_path: Path, input_path: Path | None = None, action: str | None = None) -> list[str]:
    """Build literal MATLAB arguments; only a quoted resource path enters code."""
    folder = str(companion_directory()).replace("'", "''")
    if action not in {None, "pearson", "statistical", "tcs"}:
        raise ValueError("Unsupported startup workflow.")
    literal = "" if input_path is None else str(input_path.resolve()).replace("'", "''")
    command = f"addpath('{folder}'); hhg_analysis_app('{literal}','{action or 'show_scan'}')"
    return ["-automation", "-logfile", str(log_path), "-r", "try, " + command + "; exit; catch e, disp(getReport(e)); exit(1); end"]
