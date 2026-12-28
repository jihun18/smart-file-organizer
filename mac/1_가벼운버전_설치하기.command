#!/bin/bash
set -e
cd "$(dirname "$0")/.."
echo "[1/2] Python 가상환경 생성 중 (가벼운 버전)..."
python3 -m venv .venv
echo "[2/2] 가벼운 패키지 설치 중 (OCR/AI 제외)..."
.venv/bin/pip install -r requirements-lite.txt
echo ""
echo "[완료] 가벼운 버전 설치가 끝났습니다!"
read -n 1 -s -r -p "창을 닫으려면 아무 키나 누르세요..."
