@echo off
setlocal
REM JET Python sidecar setup wrapper (Brick 7). Forwards switches, e.g.:
REM   installer\install.bat -WithOcr -WithUia
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
if %errorlevel% neq 0 (
    echo [JET] Install failed with exit code %errorlevel%.
    pause
    exit /b %errorlevel%
)
pause
