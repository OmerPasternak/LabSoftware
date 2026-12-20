@echo off
rem LabVIEW vs new software parity check (plain HHG).
rem Double-click: asks for the LabVIEW folder and the new-software folder,
rem compares every block and opens report.html in the browser.
rem What to measure first: PARITY_CHECK_MEASUREMENTS.txt (this folder).
rem Extra options pass through, e.g.  run_parity_check.bat --labview-image sum:10
setlocal
set "PYTHONIOENCODING=utf-8"

if not exist "%~dp0.venv\Scripts\python.exe" (
    echo This checkout needs its Python virtual environment, .venv, next to this file.
    pause
    exit /b 1
)

"%~dp0.venv\Scripts\python.exe" "%~dp0scripts\compare_labview_and_new_software.py" %*
echo.
pause
endlocal
