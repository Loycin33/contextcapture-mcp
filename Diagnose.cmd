@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
  echo Missing Python environment. Run Install.cmd first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -I -B -X utf8 diagnostics.py
set "rc=%errorlevel%"
if /i not "%~1"=="--quiet" pause
exit /b %rc%
