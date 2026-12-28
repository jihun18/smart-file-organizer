#!/bin/bash
cd "$(dirname "$0")/.."
if [ ! -x ".venv/bin/python" ]; then
  echo "[오류] 먼저 1번 설치 스크립트를 실행해 주세요."
  read -n 1 -s -r -p "창을 닫으려면 아무 키나 누르세요..."
  exit 1
fi
nohup .venv/bin/python tray_app.py --no-ai >/dev/null 2>&1 &
echo "상단 메뉴바에 가벼운 버전(AI 없음)이 실행되었습니다. 이 창은 닫으셔도 됩니다."
sleep 2
