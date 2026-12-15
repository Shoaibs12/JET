@echo off
setlocal
set "JET_DIR=%~dp0"
if "%JET_DIR:~-1%"=="\" set "JET_DIR=%JET_DIR:~0,-1%"

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ws = New-Object -ComObject WScript.Shell; " ^
  "$startup = [Environment]::GetFolderPath('Startup'); " ^
  "$lnk = Join-Path $startup 'JET.lnk'; " ^
  "$sc = $ws.CreateShortcut($lnk); " ^
  "$sc.TargetPath = '%JET_DIR%\run_jet.bat'; " ^
  "$sc.WorkingDirectory = '%JET_DIR%'; " ^
  "$sc.WindowStyle = 7; " ^
  "$sc.Description = 'JET Phase 1A Assistant'; " ^
  "$sc.Save(); " ^
  "Write-Host ('[JET] Autostart shortcut created: ' + $lnk)"

if %errorlevel% neq 0 (
    echo [JET] Failed to create Startup shortcut.
    exit /b 1
)
