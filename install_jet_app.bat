@echo off
setlocal
cd /d "%~dp0"
REM Install JET as a desktop app: venv + deps + Desktop/Start Menu shortcuts.
echo [JET] Installing JET desktop app ^(just the quantum aura^)...
set "VENV_PY=%~dp0.venv\Scripts\python.exe"
if not exist "%VENV_PY%" (
    echo [JET] Creating virtual environment...
    py -3.12 -m venv .venv 2>nul || py -3 -m venv .venv || python -m venv .venv
)
if not exist "%VENV_PY%" (
    echo [JET] Python not found. Install Python 3.11/3.12 from python.org first.
    pause
    exit /b 1
)
echo [JET] Installing dependencies ^(includes pywebview app window^)...
"%VENV_PY%" -m pip install --upgrade pip
"%VENV_PY%" -m pip install -r requirements.txt
"%VENV_PY%" -m pip install pywebview pystray Pillow
if not exist "%~dp0.env" (
    if exist "%~dp0.env.example" copy "%~dp0.env.example" "%~dp0.env" >nul
    echo [JET] Created .env - open it and add your GROQ_API_KEY.
)
REM Create Desktop + Start Menu shortcuts named JET (icon if available).
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$root='%~dp0'.TrimEnd('\'); $pyw=Join-Path $root '.venv\Scripts\pythonw.exe'; $ico=Join-Path $root 'src-tauri\icons\icon.ico'; $ws=New-Object -ComObject WScript.Shell; foreach($dir in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))){ $lnk=$ws.CreateShortcut((Join-Path $dir 'JET.lnk')); $lnk.TargetPath=$pyw; $lnk.Arguments='\"'+(Join-Path $root 'desktop_app.py')+'\"'; $lnk.WorkingDirectory=$root; $lnk.Description='JET - quantum aura assistant'; if(Test-Path $ico){$lnk.IconLocation=$ico}; $lnk.Save() }; Write-Host '[JET] Shortcuts created: Desktop + Start Menu (JET)'"
echo.
echo [JET] Done. Double-click the JET shortcut on your Desktop.
echo [JET] JET opens as just the quantum orb - no browser, no localhost page.
echo [JET] Optional autostart at login: run install_autostart.bat
pause
exit /b 0
