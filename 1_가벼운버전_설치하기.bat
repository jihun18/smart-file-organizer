@echo off
chcp 65001 > nul
set PYTHONUTF8=1
cd /d "%~dp0"

echo [1/2] Creating Python virtual environment for Lite mode...
python -m venv .venv
if errorlevel 1 goto py_err

echo [2/2] Installing lightweight packages only - no OCR/AI...
".venv\Scripts\pip.exe" install -r requirements-lite.txt
if errorlevel 1 goto pip_err

echo.
echo [DONE] Lite setup complete! Run script #2 or #3_AI_off next.
pause
exit /b 0

:py_err
echo [ERROR] Python 3.10+ not found in PATH.
pause
exit /b 1

:pip_err
echo [ERROR] Package installation failed.
pause
exit /b 1
