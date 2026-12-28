@echo off
chcp 65001 > nul
set PYTHONUTF8=1
cd /d "%~dp0"

echo [1/2] Creating Python virtual environment...
python -m venv .venv
if errorlevel 1 (
    echo.
    echo [ERROR] Python 3.10+ not found in PATH.
    echo Install Python from https://www.python.org/downloads/ and check "Add python.exe to PATH".
    pause
    exit /b 1
)

echo [2/2] Installing required packages...
".venv\Scripts\pip.exe" install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Package installation failed.
    pause
    exit /b 1
)

echo.
echo [DONE] Setup complete! Now run #2 (dry-run preview).
pause
