@echo off
setlocal
set "JET_DIR=%~dp0"
if "%JET_DIR:~-1%"=="\" set "JET_DIR=%JET_DIR:~0,-1%"
REM Autostart the JET aura app at Windows login (no browser, no console).
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$root='%JET_DIR%'; $pyw=Join-Path $root '.venv\Scripts\pythonw.exe'; if(-not (Test-Path $pyw)){$pyw=Join-Path $root 'run_jet_app.bat'}; $ico=Join-Path $root 'src-tauri\icons\icon.ico'; $ws=New-Object -ComObject WScript.Shell; $lnk=Join-Path ([Environment]::GetFolderPath('Startup')) 'JET.lnk'; $sc=$ws.CreateShortcut($lnk); $sc.TargetPath=$pyw; if($pyw -like '*pythonw.exe'){$sc.Arguments='\"'+(Join-Path $root 'desktop_app.py')+'\"'}; $sc.WorkingDirectory=$root; $sc.Description='JET quantum aura assistant'; if(Test-Path $ico){$sc.IconLocation=$ico}; $sc.Save(); Write-Host ('[JET] Autostart shortcut created: ' + $lnk)"
if %errorlevel% neq 0 (
    echo [JET] Failed to create Startup shortcut.
    exit /b 1
)
