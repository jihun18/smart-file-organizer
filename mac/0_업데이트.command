#!/bin/bash
set -e
cd "$(dirname "$0")/.."
echo "[1/2] GitHub에서 최신 코드 받는 중..."
git pull
if [ -x ".venv/bin/pip" ]; then
  echo "[2/2] 패키지 업데이트 중..."
  if .venv/bin/python -c "import rapidocr" 2>/dev/null; then
    .venv/bin/pip install -q -r requirements.txt
  else
    .venv/bin/pip install -q -r requirements-lite.txt
  fi
fi
echo ""
echo "[완료] 업데이트가 끝났습니다."
read -n 1 -s -r -p "창을 닫으려면 아무 키나 누르세요..."
