@echo off
chcp 65001 > nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo 먼저 "1_설치하기.bat" 를 실행해 주세요.
    pause
    exit /b 1
)

.venv\Scripts\python.exe organizer.py --once --dry-run
echo.
pause
