@echo off
rem Reads back the delay, exposure, trigger and ROI that LabVIEW or the new software left in the camera.
rem Close both programs first and leave the camera on. It changes nothing.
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

"%PARITY_PYTHON%" "%~dp0read_camera_settings.py" %*
echo.
pause
endlocal
