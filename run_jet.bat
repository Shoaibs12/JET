@echo off
setlocal
cd /d "%~dp0"

set "PY_EXE=%~dp0.venv\Scripts\python.exe"
if not exist "%PY_EXE%" (
    echo [JET] Virtual environment not found at .venv\Scripts\python.exe
    echo [JET] Run setup commands from README.md first.
    pause
    exit /b 1
)

set OMP_NUM_THREADS=4
set MKL_NUM_THREADS=4
set OPENBLAS_NUM_THREADS=4
set NUMEXPR_NUM_THREADS=4

REM Check if JET is already running on 127.0.0.1:8765
powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8765/health' -TimeoutSec 1; exit 0 } catch { exit 1 }"
if %errorlevel%==0 (
    echo [JET] Backend already running on http://127.0.0.1:8765 - opening UI...
    start "" "http://127.0.0.1:8765"
    exit /b 0
)

REM Wait in background for backend readiness, then open browser
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "for ($i = 0; $i -lt 40; $i++) { try { Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8765/health' -TimeoutSec 1 | Out-Null; Start-Process 'http://127.0.0.1:8765'; break } catch { Start-Sleep -Milliseconds 500 } }"

echo [JET] Starting JET backend on http://127.0.0.1:8765 ...
"%PY_EXE%" server.py
