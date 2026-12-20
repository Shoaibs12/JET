@echo off
setlocal
cd /d "%~dp0"
REM JET desktop app: just the quantum aura. No browser, no localhost page.
set "VENV_PY=%~dp0.venv\Scripts\python.exe"
set "VENV_PYW=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%VENV_PY%" (
    echo [JET] First run: creating virtual environment...
    py -3.12 -m venv .venv 2>nul || py -3 -m venv .venv || python -m venv .venv
)
if not exist "%VENV_PY%" (
    echo [JET] Python not found. Install Python 3.11/3.12 from python.org, then run install_jet_app.bat
    pause
    exit /b 1
)
REM Install app-window deps only if missing (pywebview = Edge WebView2 window)
"%VENV_PY%" -c "import webview" 2>nul
if errorlevel 1 (
    echo [JET] Installing app window components ^(pywebview, pystray, Pillow^)...
    "%VENV_PY%" -m pip install --upgrade pip
    "%VENV_PY%" -m pip install -r requirements.txt
    "%VENV_PY%" -m pip install pywebview pystray Pillow
)
if not exist "%~dp0.env" (
    if exist "%~dp0.env.example" copy "%~dp0.env.example" "%~dp0.env" >nul
    echo [JET] Created .env from example - add your GROQ_API_KEY inside it.
)
set OMP_NUM_THREADS=4
set MKL_NUM_THREADS=4
set OPENBLAS_NUM_THREADS=4
set NUMEXPR_NUM_THREADS=4
REM Launch the aura app with pythonw: no console, no browser.
if exist "%VENV_PYW%" (
    start "" "%VENV_PYW%" "%~dp0desktop_app.py"
) else (
    start "" "%VENV_PY%" "%~dp0desktop_app.py"
)
exit /b 0
