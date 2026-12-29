@echo off
rem Records the same camera settings with the lights on and off: does subtracting a dark remove the row steps?
rem Close LabVIEW and the new software first and block the laser. It asks for the lights. No motor moves.
setlocal
set "PYTHONIOENCODING=utf-8"
chcp 65001 >nul

set "PARITY_PYTHON=%~dp0..\.venv\Scripts\python.exe"
rem A branch folder (git worktree) next to LabSoftware borrows its Python.
if not exist "%PARITY_PYTHON%" set "PARITY_PYTHON=%~dp0..\..\LabSoftware\.venv\Scripts\python.exe"
if not exist "%PARITY_PYTHON%" (
    echo No Python environment found: .venv is missing in the LabSoftware folder.
    pause
    exit /b 1
)

"%PARITY_PYTHON%" "%~dp0image_timing.py" %*
echo.
pause
endlocal
