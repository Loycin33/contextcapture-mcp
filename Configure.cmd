@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
  echo Run Install.cmd first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -I -B -X utf8 installer.py --configure
set "rc=%errorlevel%"
pause
exit /b %rc%
