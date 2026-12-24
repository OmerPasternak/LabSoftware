@echo off
rem LabVIEW vs new software check: opens the window with the five boxes.
rem What to measure first: PARITY_CHECK_MEASUREMENTS.txt (this folder).
rem Without the window:  run_parity_check.bat --part dark --labview FOLDER --new FOLDER
setlocal
set "PYTHONIOENCODING=utf-8"

set "PARITY_PYTHON=%~dp0..\.venv\Scripts\python.exe"
rem A branch folder (git worktree) next to LabSoftware borrows its Python.
if not exist "%PARITY_PYTHON%" set "PARITY_PYTHON=%~dp0..\..\LabSoftware\.venv\Scripts\python.exe"
if not exist "%PARITY_PYTHON%" (
    echo No Python environment found: .venv is missing in the LabSoftware folder.
    pause
    exit /b 1
)

"%PARITY_PYTHON%" "%~dp0compare_labview_and_new_software.py" %*
if errorlevel 1 (
    echo.
    pause
)
endlocal
