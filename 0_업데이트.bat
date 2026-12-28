@echo off
chcp 65001 > nul
set PYTHONUTF8=1
cd /d "%~dp0"

echo [1/2] Updating code from GitHub...
git pull
if errorlevel 1 goto git_err

if not exist ".venv\Scripts\pip.exe" goto done
echo [2/2] Updating Python packages...
".venv\Scripts\python.exe" -c "import rapidocr" 2>nul
if errorlevel 1 goto update_lite
".venv\Scripts\pip.exe" install -q -r requirements.txt
if errorlevel 1 goto pip_err
goto done

:update_lite
".venv\Scripts\pip.exe" install -q -r requirements-lite.txt
if errorlevel 1 goto pip_err

:done
echo.
echo [DONE] Update complete!
pause
exit /b 0

:git_err
echo [ERROR] git pull failed. Make sure this folder was cloned with git.
pause
exit /b 1

:pip_err
echo [ERROR] Package update failed.
pause
exit /b 1
