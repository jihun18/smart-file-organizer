@echo off
chcp 65001 > nul
set PYTHONUTF8=1
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Please run #1 (install) first.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" organizer.py --once --dry-run
echo.
pause
