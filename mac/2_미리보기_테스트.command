#!/bin/bash
cd "$(dirname "$0")/.."
if [ ! -x ".venv/bin/python" ]; then
  echo "[오류] 먼저 1번 설치 스크립트를 실행해 주세요."
  read -n 1 -s -r -p "창을 닫으려면 아무 키나 누르세요..."
  exit 1
fi
.venv/bin/python organizer.py --once --dry-run
echo ""
read -n 1 -s -r -p "창을 닫으려면 아무 키나 누르세요..."
