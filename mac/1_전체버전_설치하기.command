#!/bin/bash
set -e
cd "$(dirname "$0")/.."
echo "[1/2] Python 가상환경 생성 중..."
python3 -m venv .venv
echo "[2/2] 전체 패키지 설치 중 (문서추출 + 로컬 OCR + 메뉴바)..."
.venv/bin/pip install -r requirements.txt
echo ""
echo "[완료] 전체 버전 설치가 끝났습니다!"
read -n 1 -s -r -p "창을 닫으려면 아무 키나 누르세요..."
