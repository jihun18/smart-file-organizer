@echo off
chcp 65001 > nul
set PYTHONUTF8=1
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" goto no_venv
".venv\Scripts\python.exe" organizer.py --once --dry-run
echo.
pause
exit /b 0

:no_venv
echo [ERROR] Please run script #1 first.
pause
exit /b 1
