"""Shared test fixtures: keep MATLAB-backed tests from leaking MATLAB processes.

On 2026-12-08 the lab PC had 61 orphaned MATLAB processes (about 25 GB of RAM).
`subprocess.run(timeout=...)` kills only the process it started; on Windows the
`matlab` launcher starts the real MATLAB.exe as a child, which then survives.
Two layers stop that from happening again:

* `run_killing_tree` kills the whole process tree when a command times out.
* At the end of every run, any MATLAB process that started during the run and is
  still alive is reported in the pytest summary. It is only reported, never
  killed, because it could be a MATLAB window the student opened meanwhile.
"""

from __future__ import annotations

import csv
import subprocess
import sys

import pytest


def kill_tree(pid: int) -> None:
    """Force-stop a process and every process it started (Windows taskkill /T)."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)


def _run_killing_tree(args, timeout):
    """Like subprocess.run(capture_output=True, text=True), but a timeout kills the tree."""
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(proc.pid)
            proc.kill()
            try:
                proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                pass
            raise
    return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)


@pytest.fixture
def run_killing_tree():
    """Run a command with a timeout that also stops its child processes."""
    return _run_killing_tree


def _matlab_pids() -> set[int]:
    if sys.platform != "win32":
        return set()
    try:
        listing = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq MATLAB.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {int(row[1]) for row in csv.reader(listing.splitlines())
            if len(row) > 1 and row[1].isdigit()}


def pytest_sessionstart(session):
    session.config._matlab_pids_at_start = _matlab_pids()


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    before = getattr(config, "_matlab_pids_at_start", None)
    if before is None:
        return
    leftover = sorted(_matlab_pids() - before)
    if not leftover:
        return
    terminalreporter.section("MATLAB processes left running", sep="!", red=True, bold=True)
    terminalreporter.write_line(
        f"{len(leftover)} MATLAB process(es) started during this test run are still running: "
        f"PIDs {', '.join(map(str, leftover))}.", red=True)
    terminalreporter.write_line(
        "A test leaked them unless you opened MATLAB yourself meanwhile. "
        "Close them (taskkill /PID <pid> /T /F) and report the leak.", red=True)
