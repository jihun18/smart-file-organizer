# 다운로드 폴더 자동 정리 비서 (Windows · macOS · 로컬 실행)

[![Tests](https://github.com/jihun18/smart-file-organizer/actions/workflows/test.yml/badge.svg)](https://github.com/jihun18/smart-file-organizer/actions/workflows/test.yml)

유료 API 키 없이 내 PC 안에서 동작하는 **다운로드 폴더 실시간 자동 정리 비서**입니다.  
**AI 없이 초경량(가벼운 버전)**으로만 쓸 수도 있고, 원할 때 **로컬 한국어 OCR(RapidOCR `PP-OCRv5` mobile)**이나 **무료 로컬 AI(Ollama)**를 붙여 확장할 수 있습니다.

- **지원 환경:** Python 3.10 ~ 3.12 (Windows · Ubuntu Python 3.10/3.12 및 macOS Lite Python 3.12 GitHub Actions 자동 검증)
- **라이선스:** MIT ([LICENSE](LICENSE))

---

## 어떤 버전으로 쓰면 좋을까요? (실측 기반 용량 · 동작 특성)

> 아래 설치 용량은 Windows + Python 3.12 가상환경(`.venv`) 기준 실측치이며, OS·패키지 버전에 따라 달라질 수 있습니다.

| 버전 | 포함 기능 | 가상환경/모델 용량 | 동작 시 자원 특성 | 추천 대상 |
| :--- | :--- | :--- | :--- | :--- |
| **1. 가벼운 버전 (Lite · AI/OCR 없음)** | 규칙 분류 + 문서 본문 읽기(PDF/DOCX/PPTX/XLSX/HWPX/HWP) + 파일명 정돈 + 가계부 CSV + 트레이 | **약 60 MB** *(실측 ~57 MB)* | 대기 시 OS 이벤트 대기(`watchdog`), 문서 1건 분류 0.1초 이내 | 저사양 노트북, 빠르고 예측 가능한 규칙 정리만 원하는 분 |
| **2. 표준 버전 (로컬 OCR 포함 · AI 없음)** | 1번 전체 + 스캔 PDF·영수증 사진 한국어 OCR (`korean_PP-OCRv5_rec_mobile.onnx`) | **약 350 MB** *(실측 ~354 MB + 최초 OCR 모델 ~13 MB 다운로드)* | OCR은 스캔 PDF·이미지 처리 시에만 지연 로딩 (1~3초 소요) | 영수증 사진·스캔 PDF가 많은 분 |
| **3. 풀 버전 (로컬 OCR + Ollama AI)** | 2번 전체 + 규칙 미일치/동점 문서 로컬 AI(`qwen2.5:3b`) 분류 & 파일명 생성 | **약 2.8 GB+** *(표준 + Ollama ~500 MB + 모델 1.9 GB)* | CPU 기준 첫 호출(콜드 스타트) **약 30~50초**, 후속 호출 **약 10~15초** *(GPU 보유 시 1~3초)* | 파일명이 제각각인 문서까지 분류하고 싶은 분 *(RAM 8~16 GB 이상 권장)* |

---

## 데이터 안전장치 및 보안 범위

1. **원자적 이동 · 덮어쓰기 원천 차단:**
   - 동일 볼륨은 OS 커널 수준의 `os.link`로 대상 존재 시 덮어쓰기를 차단하고, 볼륨 간(`EXDEV`) 이동은 숨김 임시 파일(`.sfo_copy_*.tmp`)에 끝까지 복사·`fsync`·검증한 뒤에만 최종 이름으로 공개합니다.
   - 복구(Undo) 시 원래 경로에 같은 이름의 새 파일이 있으면 덮어쓰지 않고 `_복구` / `_복구_2` 이름으로 두 파일을 모두 보존합니다.
2. **2단계 크래시 복구 이력(WAL) + SHA-256 검증:**
   - 이동 전 `pending` 이력(원본 SHA-256 포함)을 기록·`fsync`하고, 이동 완료 후 `committed`로 확정합니다. 대체 경로(`_2`) 선택 시에도 이동 전에 이력을 먼저 갱신하며, 기록 실패 시 이동을 중단합니다.
   - Undo 시에도 `os.rename`으로 전용 임시 경로(`.sfo_claim_*.tmp`)를 선점하기 전에 `undoing` 상태와 임시 경로를 이력에 먼저 저장해, 도중 강제 종료되거나 디스크 공간 부족(`ENOSPC`)이 발생해도 다음 실행에서 자동 복구를 이어받습니다.
   - 정리 폴더의 파일이 다른 파일로 교체되었거나 소유를 증명할 수 없는 경우(`not samefile`, 해시 불일치/누락)에는 자동 삭제·이동하지 않고 **`needs_review`** 상태로 파일과 이력을 모두 보존합니다.
3. **프로세스 간 동시성 보호:**
   - 트레이 실시간 감시와 별도 `.bat` Undo가 동시에 실행되어도 `.organizer.lock`(Windows `msvcrt` / POSIX `fcntl`)으로 직렬화합니다.
   - 복구된 파일은 `.undo_ignore.json`에 `(mtime_ns, size)` 지문으로 기록되어, 감시 이벤트가 15초 이상 지연되어도 재분류되지 않습니다.
4. **CPU · 배터리 & 로컬 처리 범위:**
   - OS 파일 변경 이벤트(`watchdog`) 대기 방식으로 평소 CPU 부하가 매우 낮습니다.
   - 기본 설정에서 Ollama 주소는 `http://localhost:11434`이며 외부 서버로 문서를 전송하지 않습니다. 단, `config.yaml`에서 Ollama URL을 외부 서버로 변경하면 해당 서버로 파일명과 본문 일부가 전송되며, 로컬 파일(`history.jsonl`, `organizer.log`)에는 파일명·경로·분류 사유가 기록됩니다.

---

## 주요 기능

- **한국 문서 본문 읽기:** `PDF`, `DOCX`, `PPTX`, `XLSX`, `HWPX`, `HWP`*(암호 미설정 v5)*, `TXT/MD/CSV`
- **스캔 PDF & 영수증 사진 한국어 OCR:** `RapidOCR`의 한국어 `PP-OCRv5` mobile 모델 명시 사용, 오류 발생 시 로그에 원인 표시 *(표준/풀 버전)*
- **영수증 가계부 CSV 자동 기록:** `일상/금융_영수증` 분류 파일의 거래일자·금액을 `자동정리/가계부_영수증.csv`(UTF-8 BOM)에 자동 기록·갱신 및 Undo(복합 충돌 재시도 포함) 시 자동 정리
- **파일명 자동 정돈:** `- 복사본`, `(1)`, `- Copy` 제거 + `YYYY-MM-DD_` 날짜 통일
- **트레이/메뉴바 숨김 실행:** 검은 창 없이 시계 옆(Windows) 또는 상단 메뉴바(macOS) 아이콘으로 실행 (일시정지 / 1회 정리 / 되돌리기 / 폴더 열기 / 로그 보기)

---

## Windows 사용법 (더블클릭 메뉴)

| 파일 | 역할 |
| :--- | :--- |
| `0_업데이트.bat` | `git clone` 설치본의 최신 버전 받기(`git pull`) + 패키지 업데이트 *(ZIP 설치본은 [Releases](https://github.com/jihun18/smart-file-organizer/releases/latest)에서 새 ZIP 다운로드)* |
| `1_가벼운버전_설치하기.bat` | **AI·OCR 없이 초경량 설치** (약 60 MB) |
| `1_설치하기.bat` | **표준 버전 설치** (한국어 로컬 OCR 포함, 약 350 MB) |
| `2_미리보기_테스트.bat` | 실제 이동 없이 최종 경로(충돌 `_2` 포함) 미리보기 |
| `3_트레이로_조용히_실행.bat` | 검은 창 없이 트레이 아이콘으로 실시간 감시 (기본값은 규칙+OCR 모드, `config.yaml`에서 AI/임베딩을 켠 경우에만 연동) |
| `3_트레이로_조용히_실행_AI없이.bat` | 검은 창 없이 **설정에 관계없이 AI를 강제로 끄고 규칙(+OCR) 모드**로만 트레이 실행 |
| `3_실시간_자동정리_시작.bat` | 검은 CMD 창으로 실시간 로그를 보며 감시 |
| `4_방금정리_되돌리기.bat` | 가장 최근에 옮긴 파일(들)을 안전하게 복구 (기존 파일 보존 + 가계부 정리) |
| `5_기존파일_한번에_정리.bat` | 다운로드 폴더에 이미 쌓여 있는 파일들을 한 번에 정리 |

### Windows 부팅 시 자동 실행 등록
1. `Win + R` → `shell:startup` 입력 후 엔터
2. 열린 시작프로그램 폴더에 **`3_트레이로_조용히_실행.bat`** (또는 **`3_트레이로_조용히_실행_AI없이.bat`**)의 **바로가기**를 복사해 넣기

---

## macOS 사용법 (`mac/` 폴더 더블클릭)

`mac/` 폴더 안에 윈도우 `.bat`과 동일한 `.command` 실행 파일이 들어 있습니다.

- `mac/1_가벼운버전_설치하기.command` / `mac/1_전체버전_설치하기.command`
- `mac/2_미리보기_테스트.command`
- `mac/3_메뉴바_실행.command` / `mac/3_메뉴바_실행_AI없이.command`
- `mac/4_방금정리_되돌리기.command` / `mac/5_기존파일_한번에_정리.command` / `mac/0_업데이트.command`

> **macOS 최초 1회 실행 권한 안내:** ZIP으로 내려받아 더블클릭이 차단되면 터미널에서 `chmod +x mac/*.command`를 한 번 실행하거나 파일을 **우클릭 → 열기**로 실행하세요.

---

## 로컬 AI · 경량 임베딩 추천 (선택 · 기본 비활성화 / 로컬 전용)

> 기본 `config.yaml`에서는 `ollama.enabled: false`, `embedding.enabled: false`로 설정되어 있어 **규칙(+OCR) 모드로만 예측 가능하게 동작**합니다. 생성형 AI나 임베딩 추천을 쓰려면 `config.yaml`에서 해당 항목을 명시적으로 `true`로 켜야 합니다.

1. https://ollama.com 에서 Ollama 설치
2. *(사내 PC 권장)* Ollama 클라우드 기능 비활성화 및 로컬 전용 제한:
   - 앱 기본값으로 `local_only: true`와 `http://127.0.0.1:11434`가 적용되어 외부 호스트 호출·환경 프록시·HTTP 리다이렉트를 차단하며, 승인된 로컬 모델이 설치되지 않았으면 다른 모델로 대체하지 않고 `확인필요`로 보류합니다.
   - Ollama 서버 자체의 클라우드 기능을 끄려면 PowerShell에서 아래 환경 변수를 설정 후 Ollama를 재시작하세요:
     ```powershell
     [System.Environment]::SetEnvironmentVariable("OLLAMA_NO_CLOUD", "1", "User")
     ```
3. *(선택)* Windows에서 모델 저장 위치를 E드라이브로 바꾸려면:
   ```powershell
   [System.Environment]::SetEnvironmentVariable("OLLAMA_MODELS", "E:\ollama\models", "User")
   ```
4. **초경량 임베딩 추천 실험 (`qwen3-embedding:0.6b`, Apache 2.0, 약 639 MB):**
   - `config.yaml`의 `embedding.enabled: true`로 켜면 규칙에서 `확인필요`로 보류된 문서에만 `/api/embed`를 호출합니다.
   - 기본값(`recommend_only: true`)에서는 **추천 폴더로는 이동하지 않으며, 보류 파일은 `자동정리/확인필요`로 이동**하고 1위 유사도(`min_score`)와 1·2위 차이(`min_margin`)를 모두 넘을 때만 로그·미리보기에 추천 폴더와 점수를 기록합니다.
   ```powershell
   ollama pull qwen3-embedding:0.6b
   ```

---

## 자동 테스트 및 분류 품질 벤치마크

GitHub Actions에서 Windows·Ubuntu(Python 3.10/3.12 Lite 및 Python 3.12 Standard+실제 한글 OCR)와 macOS(Python 3.12 Lite) 총 7개 잡을 자동 검증합니다. 로컬에서도 아래 명령어로 전체 안전성·OCR 회귀 테스트를 실행할 수 있습니다.

```bash
python -X utf8 test_organizer.py
```

### 한국어 문서 분류 품질 벤치마크 (합성 샘플 30건)

계약서·견적서·공문·기획/보고·개발·학습·영수증·여행·일상 메모·키워드 충돌 함정 등 30건의 한국어 합성 문서(`.txt`/`.docx`/`.pptx`/`.xlsx`/`.hwpx`)로 **정분류율 · 잘못된 폴더 판정(오이동) · 확인필요 비율**을 비교했습니다.

> 측정 환경: Windows, Python 3.12.10, Intel Core i3-7100 CPU (파일 이동을 제외한 분류 단계 평균 시간; Lite 규칙 검증은 GitHub Actions CI에서도 매번 자동 실행)

| 모드 | 정분류 | 잘못된 폴더로 판정 | 확인필요 | 평균 분류 시간 |
| :--- | :---: | :---: | :---: | :---: |
| **Lite (규칙 전용 · 기본 권장)** | **80.0%** (24/30) | **0.0%** (0/30) | 26.7% (8/30, 이 중 보류 6건) | 11.45 ms/건 |
| **규칙 + 임베딩 추천 (`qwen3-embedding:0.6b` · `0.55`/`0.05`)** | **80.0%** (24/30) | **0.0%** (0/30) | 26.7% (8/30, 추천 채택 0건) | 531 ms/건 |
| **규칙 + Ollama (`qwen2.5:3b` · 선택)** | **83.3%** (25/30) | **6.7%** (2/30) | 16.7% (5/30, 이 중 보류 3건) | 5.70초/건 |

- `확인필요`에는 원래 보류가 정답인 일상 메모 2건이 포함됩니다.
- **`qwen3-embedding:0.6b` 실측:** 첫 호출(모델 로딩 + 폴더별 대표 문장) **9.43초**, 후속 문서 8건 **평균 0.79초**로 생성형 모델 대비 크게 빨랐습니다. Lite가 보류한 분류 가능 문서 6건 모두 **1위 후보는 정답**이었지만, 기본 임곗값(`min_score: 0.55`) 미만이라 추천 채택은 0건이었습니다. 임곗값 조정은 이 30건과 별개의 검증 표본에서 오추천 여부를 확인한 뒤 진행합니다.
- **Ollama(`qwen2.5:3b`) 실측:** 규칙이 `확인필요`로 보낸 8건에 호출되었습니다(호출 8건 평균 21.36초, 첫 호출 52.13초). 이 중 회의 초안 1건은 올바르게 분류했지만, 카카오페이 결제 문서(`일상/여행_예약`)와 제주 여행 메모(`업무/기획_보고`) 2건을 오분류했습니다.
- 즉, **일반 사용자는 Lite(규칙 전용) 또는 표준(규칙+OCR)을 기본으로 사용하고, 임베딩 추천·Ollama는 필요 시 선택적으로 켜는 것을 권장**합니다. (`local_only: true`에서는 비로컬 주소·환경 프록시·HTTP 리다이렉트를 모두 차단합니다.)

내 PC에서 직접 비교 측정하려면 아래 명령을 실행하세요(`--dataset`으로 별도 혼동/승인 표본 JSON 평가 및 정밀도·혼동 폴더 쌍·보류 감소량 확인 가능):

```bash
python -X utf8 benchmark_classification.py --mode embedding
python -X utf8 benchmark_classification.py --mode lite --dataset datasets/confusion_eval.json
python -X utf8 benchmark_classification.py --mode embedding --sweep --dataset tune_samples.json --eval-dataset eval_samples.json
```



