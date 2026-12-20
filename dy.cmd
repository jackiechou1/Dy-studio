@echo off
setlocal
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
if not defined DY_STUDIO_HOME set "DY_STUDIO_HOME=%LOCALAPPDATA%\DyStudio"
set "P=%DY_STUDIO_HOME%\runtime\py31210"
if not exist "%P%\python.exe" (
  "%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "%~dp0scripts\bootstrap.ps1"
  if errorlevel 1 exit /b 1
)
"%P%\python.exe" -B -X utf8 "%~dp0scripts\start.py" %*
exit /b %errorlevel%
