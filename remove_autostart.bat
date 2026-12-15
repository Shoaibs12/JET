@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$startup = [Environment]::GetFolderPath('Startup'); " ^
  "$lnk = Join-Path $startup 'JET.lnk'; " ^
  "if (Test-Path $lnk) { Remove-Item -Force $lnk; Write-Host ('[JET] Removed autostart shortcut: ' + $lnk) } else { Write-Host '[JET] No autostart shortcut found.' }"
