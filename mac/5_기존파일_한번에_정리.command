#!/bin/bash
cd "$(dirname "$0")/.."
if [ ! -x ".venv/bin/python" ]; then
  echo "[오류] 먼저 1번 설치 스크립트를 실행해 주세요."
  read -n 1 -s -r -p "창을 닫으려면 아무 키나 누르세요..."
  exit 1
fi
read -r -p "다운로드 폴더의 기존 파일을 지금 모두 정리할까요? (y/N): " ans
if [[ "$ans" =~ ^[Yy]$ ]]; then
  .venv/bin/python organizer.py --once
fi
echo ""
read -n 1 -s -r -p "창을 닫으려면 아무 키나 누르세요..."
