@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" goto install
py -3.10 -I -B -X utf8 installer.py
goto done
:install
".venv\Scripts\python.exe" -I -B -X utf8 installer.py
:done
set "rc=%errorlevel%"
if not "%rc%"=="0" echo Installation failed. Check Python 3.10 x64, py launcher, network and write access.
if /i not "%~1"=="--quiet" pause
exit /b %rc%
