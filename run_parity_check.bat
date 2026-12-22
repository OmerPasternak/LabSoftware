@echo off
rem LabVIEW vs new software parity check. Double-click and pick the two folders.
rem What to measure first: PARITY_CHECK_MEASUREMENTS.txt (this folder).
rem Extra options pass through, e.g.  run_parity_check.bat --labview-image sum:10
setlocal
set "PYTHONIOENCODING=utf-8"

set "PARITY_PYTHON=%~dp0.venv\Scripts\python.exe"
rem A branch folder (git worktree) next to LabSoftware borrows its Python.
if not exist "%PARITY_PYTHON%" set "PARITY_PYTHON=%~dp0..\LabSoftware\.venv\Scripts\python.exe"
if not exist "%PARITY_PYTHON%" (
    echo No Python environment found: .venv is missing next to this file.
    pause
    exit /b 1
)

"%PARITY_PYTHON%" "%~dp0scripts\compare_labview_and_new_software.py" %*
echo.
pause
endlocal
