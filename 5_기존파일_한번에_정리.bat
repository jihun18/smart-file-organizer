@echo off
chcp 65001 > nul
set PYTHONUTF8=1
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" goto no_venv
echo This will organize all existing files in your Downloads folder now.
choice /c YN /m "Continue?"
if errorlevel 2 exit /b 0

".venv\Scripts\python.exe" organizer.py --once
echo.
pause
exit /b 0

:no_venv
echo [ERROR] Please run script #1 first.
pause
exit /b 1
