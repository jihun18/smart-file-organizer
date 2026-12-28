#!/bin/bash
set -e
cd "$(dirname "$0")/.."
if [ ! -d ".git" ]; then
  echo "[안내] ZIP 파일로 내려받은 설치본에서는 git pull 자동 업데이트를 사용할 수 없습니다."
  echo "[안내] 아래 페이지에서 최신 릴리스 ZIP을 받아 교체해 주세요:"
  echo "       https://github.com/jihun18/smart-file-organizer/releases/latest"
  read -n 1 -s -r -p "창을 닫으려면 아무 키나 누르세요..."
  exit 0
fi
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
