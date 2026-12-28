@echo off
chcp 65001 > nul
cd /d "%~dp0"

echo [1/2] Python 가상환경 생성 중...
python -m venv .venv
if errorlevel 1 (
    echo.
    echo [오류] Python이 설치되어 있지 않거나 PATH에 등록되지 않았습니다.
    echo https://www.python.org/downloads/ 에서 Python 3.10 이상을 설치할 때
    echo "Add python.exe to PATH" 를 꼭 체크해 주세요.
    pause
    exit /b 1
)

echo [2/2] 필요한 패키지 설치 중...
.venv\Scripts\pip.exe install -r requirements.txt
if errorlevel 1 (
    echo [오류] 패키지 설치에 실패했습니다.
    pause
    exit /b 1
)

echo.
echo 설치가 완료되었습니다!
echo 이제 "2_미리보기_테스트.bat" 를 더블클릭해서 안전하게 먼저 테스트해 보세요.
pause
