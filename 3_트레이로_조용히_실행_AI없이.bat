@echo off
chcp 65001 > nul
set PYTHONUTF8=1
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" goto no_venv
start "" ".venv\Scripts\pythonw.exe" tray_app.py --no-ai
exit /b 0

:no_venv
echo [ERROR] Please run script #1 first.
pause
exit /b 1
