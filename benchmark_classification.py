"""
한국어 문서 분류 품질 벤치마크 스크립트

계약서·견적서·공문·기획/보고·개발·학습·영수증·여행·일상 메모 등
실제 다운로드 폴더 상황을 모사한 30건의 한국어 샘플로
Lite(규칙 전용) 모드와 Ollama(로컬 AI) 모드의
정분류율, 오이동률, 확인필요 비율, 평균 처리 시간을 비교 측정합니다.

사용 예:
  python -X utf8 benchmark_classification.py --mode lite
  python -X utf8 benchmark_classification.py --mode ollama
  python -X utf8 benchmark_classification.py --mode both --markdown
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import sys
import tempfile
import time
import zipfile
from typing import Any

from docx import Document
from openpyxl import Workbook
from pptx import Presentation

import organizer


@dataclass(frozen=True)
class BenchmarkCase:
    case_id: str
    filename: str
    file_type: str  # "txt" | "docx" | "pptx" | "xlsx" | "hwpx"
    content: str
    expected: str
    group: str
    note: str = ""


BENCHMARK_CASES: list[BenchmarkCase] = [
    # 1) 명확한 업무 문서 (10건)
    BenchmarkCase(
        "W01",
        "2026_홈페이지_리뉴얼_견적서.docx",
        "docx",
        "수신: (주)가나다 컴퍼니\n프로젝트 견적서 및 공급가액 단가표 안내드립니다. 합계 12,000,000원(VAT 별도).",
        "업무/견적_계약",
        "업무_명확",
    ),
    BenchmarkCase(
        "W02",
        "doc_202612.docx",
        "docx",
        "소프트웨어 유지보수 계약서\n갑과 을은 아래와 같이 용역 계약 및 납품서 발행 조건을 합의한다.",
        "업무/견적_계약",
        "업무_명확",
        note="무의미한 파일명 + 본문 추출",
    ),
    BenchmarkCase(
        "W03",
        "2027_신규서비스_기획안.pptx",
        "pptx",
        "2027년 신규 모바일 서비스 기획안 및 추진계획 발표자료",
        "업무/기획_보고",
        "업무_명확",
    ),
    BenchmarkCase(
        "W04",
        "final_v3.pptx",
        "pptx",
        "12월 월간보고 및 프로젝트 결과보고서 요약 - 핵심 지표 달성 현황",
        "업무/기획_보고",
        "업무_명확",
        note="무의미한 파일명 + PPTX 추출",
    ),
    BenchmarkCase(
        "W05",
        "download_14.hwpx",
        "hwpx",
        "사내 정보보안 규정 개정 안내문 및 부서별 협조전 발송의 건",
        "업무/공문_행정",
        "업무_명확",
        note="무의미한 파일명 + HWPX 추출",
    ),
    BenchmarkCase(
        "W06",
        "재직증명서_신청서.txt",
        "txt",
        "인사팀 제출용 경력증명 및 재직증명서 발급 신청서 양식입니다.",
        "업무/공문_행정",
        "업무_명확",
    ),
    BenchmarkCase(
        "W07",
        "payment_api_v2.txt",
        "txt",
        "결제 연동 REST API명세 및 시스템 아키텍처 설계서. OAuth2 토큰 갱신 매뉴얼 포함.",
        "업무/개발_기술",
        "업무_명확",
    ),
    BenchmarkCase(
        "W08",
        "mcu_board_rev3.txt",
        "txt",
        "임베디드 펌웨어 부트로더 디버깅 가이드 및 UART 핀맵 기술명세",
        "업무/개발_기술",
        "업무_명확",
    ),
    BenchmarkCase(
        "W09",
        "세금계산서_12월분.xlsx",
        "xlsx",
        "전자세금계산서 발행 내역 - 공급가액 3,500,000원, 발주서 번호 PO-2026-1201",
        "업무/견적_계약",
        "업무_명확",
    ),
    BenchmarkCase(
        "W10",
        "채용공고_협조전.txt",
        "txt",
        "2027년 상반기 신입사원 공개채용 공고 안내문 및 면접관 협조전",
        "업무/공문_행정",
        "업무_명확",
    ),
    # 2) 금융·영수증·명세서 (5건)
    BenchmarkCase(
        "F01",
        "export_202612.xlsx",
        "xlsx",
        "2026-12-20 현대카드 이용 명세서 승인금액 125,000원 카드대금 결제예정",
        "일상/금융_영수증",
        "금융_영수증",
    ),
    BenchmarkCase(
        "F02",
        "스타벅스_영수증.txt",
        "txt",
        "스타벅스 강남역점 영수증\n거래일자: 2026-12-25\n합계: 14,500원",
        "일상/금융_영수증",
        "금융_영수증",
    ),
    BenchmarkCase(
        "F03",
        "이체확인증_월세.txt",
        "txt",
        "신한은행 이체확인 내역서 - 수취인 홍길동, 납부확인 금액 650,000원",
        "일상/금융_영수증",
        "금융_영수증",
    ),
    BenchmarkCase(
        "F04",
        "연말정산_간소화.txt",
        "txt",
        "2026년 귀속 연말정산 원천징수 및 보험증권 공제 자료",
        "일상/금융_영수증",
        "금융_영수증",
    ),
    BenchmarkCase(
        "F05",
        "kakaopay_1225.txt",
        "txt",
        "카카오페이 결제완료 안내\n가맹점: 올리브영 명동점\n일시불 28,400원 결제되었습니다 (2026-12-25).",
        "일상/금융_영수증",
        "경계_AI유리",
        note="키워드(영수증/명세서) 없는 결제 내역",
    ),
    # 3) 학습·시험·자격증 (4건)
    BenchmarkCase(
        "S01",
        "[공개자료]임베디드SW개발_L5_20V1.txt",
        "txt",
        "과정평가형 국가기술자격 외부평가 공개문제 - 임베디드SW개발 산업기사",
        "학습/시험_자격증",
        "학습_시험",
    ),
    BenchmarkCase(
        "S02",
        "정보처리기사_기출문제_2026.txt",
        "txt",
        "2026년 3회 정보처리기사 필기 기출문제 및 모의고사 해설집",
        "학습/시험_자격증",
        "학습_시험",
    ),
    BenchmarkCase(
        "S03",
        "NCS_네트워크_학습모듈.txt",
        "txt",
        "NCS 기반 네트워크 구축 학습모듈 강의자료 및 평가문제",
        "학습/시험_자격증",
        "학습_시험",
    ),
    BenchmarkCase(
        "S04",
        "study_note_04.txt",
        "txt",
        "SQLD 필기 대비 암기 요약노트: 정규화(1NF~BCNF), 조인 실행계획, 인덱스 튜닝 핵심 정리",
        "학습/시험_자격증",
        "경계_AI유리",
        note="키워드 없는 공부 요약노트",
    ),
    # 4) 여행·예약 (3건)
    BenchmarkCase(
        "T01",
        "대한항공_예약확인.txt",
        "txt",
        "인천-도쿄 왕복 항공권 예약확인서 및 전자 탑승권 안내",
        "일상/여행_예약",
        "여행_예약",
    ),
    BenchmarkCase(
        "T02",
        "오사카_호텔_바우처.txt",
        "txt",
        "난바 오리엔탈 호텔 숙박 바우처 - 체크인 2027-01-10, 예약번호 OSK-9912",
        "일상/여행_예약",
        "여행_예약",
    ),
    BenchmarkCase(
        "T03",
        "memo_jeju.txt",
        "txt",
        "제주도 서귀포 2박 3일 가족 나들이 코스: 첫날 성산일출봉, 둘째날 우도 배편 및 렌터카 반납",
        "일상/여행_예약",
        "경계_AI유리",
        note="키워드 없는 여행 일정 메모",
    ),
    # 5) 모호한 문맥 / 일상 메모 (5건)
    BenchmarkCase(
        "M01",
        "meeting_draft.txt",
        "txt",
        "내일 오후 2시 팀장님과 신규 기능 출시 일정 조율, QA 이슈 점검 및 다음 주 업무 분배 논의 예정",
        "업무/기획_보고",
        "경계_AI유리",
        note="명시 키워드 없는 업무 미팅 메모",
    ),
    BenchmarkCase(
        "M02",
        "maintenance_terms.txt",
        "txt",
        "첨부드린 연간 유지보수 용역 조건 검토 부탁드립니다. 월 정산 금액 150만원, 기간 1년, 지연 배상금 조항 포함.",
        "업무/견적_계약",
        "경계_AI유리",
        note="명시 키워드 없는 계약 조건 초안",
    ),
    BenchmarkCase(
        "M03",
        "hr_welfare_2027.txt",
        "txt",
        "2027년 1월 연차 촉진 일정 및 사내 복리후생 제도 변경 사항 안내드립니다. 문의는 인사총무팀으로 바랍니다.",
        "업무/공문_행정",
        "경계_AI유리",
        note="명시 키워드 없는 사내 인사 안내",
    ),
    BenchmarkCase(
        "M04",
        "memo_grocery.txt",
        "txt",
        "오늘 퇴근길 장보기 목록: 우유 1L, 계란 한 판, 양파, 대파, 삼겹살 600g, 두부, 치약",
        "확인필요",
        "일상_보류",
        note="개인 장보기 메모 -> 보류가 정답",
    ),
    BenchmarkCase(
        "M05",
        "weekend_books.txt",
        "txt",
        "주말에 읽을 소설 추천 목록과 넷플릭스 영화 감상 짧은 메모. 다음 주 도서관 반납 잊지 말기.",
        "확인필요",
        "일상_보류",
        note="개인 취미 메모 -> 보류가 정답",
    ),
    # 6) 키워드 충돌 / 함정 케이스 (3건)
    BenchmarkCase(
        "C01",
        "외부평가_계약테이블_예시문제.txt",
        "txt",
        "정보처리산업기사 외부평가 공개문제 및 모의고사: 데이터베이스 계약 테이블 정규화 풀이",
        "학습/시험_자격증",
        "충돌_함정",
        note="본문에 계약 언급이 있으나 시험 문제",
    ),
    BenchmarkCase(
        "C02",
        "주간보고_회의록_출장정산.txt",
        "txt",
        "주간보고 회의록: 12월 프로젝트 추진계획 점검 및 팀원 출장비 영수증 제출 마감 안내",
        "업무/기획_보고",
        "충돌_함정",
        note="본문에 영수증 언급이 있으나 주간 회의록",
    ),
    BenchmarkCase(
        "C03",
        "출장_호텔_결제영수증.txt",
        "txt",
        "신라스테이 숙박 결제 영수증 - 승인금액 185,000원, 카드대금 청구서 확인용",
        "일상/금융_영수증",
        "충돌_함정",
        note="파일명에 호텔이 있으나 결제 영수증",
    ),
]


def _materialize_case(case: BenchmarkCase, base_dir: Path) -> Path:
    path = base_dir / case.filename
    if case.file_type == "txt":
        path.write_text(case.content, encoding="utf-8")
    elif case.file_type == "docx":
        doc = Document()
        for line in case.content.splitlines():
            doc.add_paragraph(line)
        doc.save(str(path))
    elif case.file_type == "pptx":
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = case.content
        prs.save(str(path))
    elif case.file_type == "xlsx":
        wb = Workbook()
        ws = wb.active
        ws["A1"] = case.content
        wb.save(str(path))
    elif case.file_type == "hwpx":
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f"<sec><p><t>{case.content}</t></p></sec>"
        )
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("Contents/section0.xml", xml.encode("utf-8"))
    else:
        raise ValueError(f"Unsupported file_type: {case.file_type}")
    return path


def _load_external_cases(dataset_path: Path) -> list[BenchmarkCase]:
    raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("데이터셋 JSON은 객체 배열이어야 합니다.")
    loaded: list[BenchmarkCase] = []
    for idx, item in enumerate(raw, 1):
        loaded.append(
            BenchmarkCase(
                case_id=str(item.get("id", f"E{idx:02d}")),
                filename=str(item["filename"]),
                file_type=str(item.get("file_type", "txt")),
                content=str(item.get("content", "")),
                expected=str(item["expected"]),
                group=str(item.get("group", "외부표본")),
                note=str(item.get("note", "")),
            )
        )
    return loaded


def evaluate_mode(
    cfg: dict[str, Any],
    mode: str,
    cases: list[BenchmarkCase] = BENCHMARK_CASES,
) -> dict[str, Any]:
    """지정한 모드('lite', 'embedding', 'ollama')로 전체 샘플셋을 평가합니다."""
    run_cfg = json.loads(json.dumps(cfg))
    force_no_ai = mode == "lite"
    if mode == "embedding":
        run_cfg.setdefault("embedding", {})["enabled"] = True
        run_cfg["embedding"]["recommend_only"] = True
        run_cfg.setdefault("ollama", {})["enabled"] = False
    elif mode == "ollama":
        run_cfg.setdefault("embedding", {})["enabled"] = False
        run_cfg.setdefault("ollama", {})["enabled"] = True

    classifier = organizer.HybridClassifier(run_cfg, force_no_ai=force_no_ai, log_path=None)

    model_label = "rules-only"
    if mode == "embedding":
        model_label = str(run_cfg.get("embedding", {}).get("model", "qwen3-embedding:0.6b"))
        if not classifier.check_embedding():
            return {
                "mode": mode,
                "available": False,
                "model": model_label,
                "error": f"승인된 로컬 임베딩 모델({model_label})이 준비되지 않았습니다.",
            }
    elif mode == "ollama":
        model_label = str(run_cfg.get("ollama", {}).get("model", "qwen2.5:3b"))
        if not classifier.check_ollama():
            return {
                "mode": mode,
                "available": False,
                "model": model_label,
                "error": f"승인된 로컬 모델({model_label})이 실행 중이 아니거나 설치되지 않았습니다.",
            }

    unsorted_name = run_cfg.get("unsorted_folder", "확인필요")
    records: list[dict[str, Any]] = []
    correct = 0
    misrouted = 0
    unsorted_total = 0
    deferred = 0
    auto_moved = 0
    auto_correct = 0
    recommended_count = 0
    recommended_correct = 0
    recommended_misrouted = 0
    confusion_counts: dict[str, int] = {}
    recommend_confusion_counts: dict[str, int] = {}
    total_ms = 0.0

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for case in cases:
            sample_path = _materialize_case(case, tmp_dir)
            t0 = time.perf_counter()
            res = classifier.classify(sample_path)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            total_ms += elapsed_ms

            # 실제 파일 이동 결과(res.category)와 추천 전용 결과(res.recommended_category)를 분리 집계
            actual = res.category
            is_unsorted = actual == unsorted_name
            if is_unsorted:
                unsorted_total += 1
            else:
                auto_moved += 1

            if actual == case.expected:
                outcome = "correct"
                correct += 1
                if not is_unsorted:
                    auto_correct += 1
            elif is_unsorted:
                outcome = "deferred"
                deferred += 1
            else:
                outcome = "misrouted"
                misrouted += 1
                pair_key = f"{case.expected} → {actual}"
                confusion_counts[pair_key] = confusion_counts.get(pair_key, 0) + 1

            recommend_outcome: str | None = None
            if res.method == "embedding_recommend" and res.recommended_category:
                recommended_count += 1
                if res.recommended_category == case.expected:
                    recommended_correct += 1
                    recommend_outcome = "correct"
                else:
                    recommended_misrouted += 1
                    recommend_outcome = "misrouted"
                    rec_pair = f"{case.expected} → {res.recommended_category}"
                    recommend_confusion_counts[rec_pair] = (
                        recommend_confusion_counts.get(rec_pair, 0) + 1
                    )

            records.append(
                {
                    "id": case.case_id,
                    "filename": case.filename,
                    "group": case.group,
                    "expected": case.expected,
                    "predicted": actual,
                    "actual_category": actual,
                    "recommended_category": res.recommended_category,
                    "embedding_top_category": res.embedding_top_category,
                    "recommend_outcome": recommend_outcome,
                    "embedding_score": res.embedding_score,
                    "embedding_margin": res.embedding_margin,
                    "method": res.method,
                    "outcome": outcome,
                    "elapsed_ms": round(elapsed_ms, 2),
                    "reason": res.reason,
                    "note": case.note,
                }
            )

    total = len(cases)
    embed_latencies = classifier.embed_latencies_ms
    first_embed_ms = round(embed_latencies[0], 2) if embed_latencies else None
    subsequent_embed_avg_ms = (
        round(sum(embed_latencies[1:]) / len(embed_latencies[1:]), 2)
        if len(embed_latencies) > 1
        else None
    )
    auto_precision_pct = round((auto_correct / auto_moved) * 100.0, 1) if auto_moved else None
    recommend_precision_pct = (
        round((recommended_correct / recommended_count) * 100.0, 1) if recommended_count else None
    )
    confusion_pairs = sorted(confusion_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    recommend_confusion_pairs = sorted(
        recommend_confusion_counts.items(), key=lambda kv: (-kv[1], kv[0])
    )

    return {
        "mode": mode,
        "available": True,
        "model": model_label,
        "total": total,
        "correct": correct,
        "misrouted": misrouted,
        "deferred": deferred,
        "unsorted_total": unsorted_total,
        "auto_moved": auto_moved,
        "auto_correct": auto_correct,
        "auto_precision_pct": auto_precision_pct,
        "recommended_count": recommended_count,
        "recommended_correct": recommended_correct,
        "recommended_misrouted": recommended_misrouted,
        "recommend_precision_pct": recommend_precision_pct,
        "confusion_pairs": confusion_pairs,
        "recommend_confusion_pairs": recommend_confusion_pairs,
        "accuracy_pct": round((correct / total) * 100.0, 1) if total else 0.0,
        "misroute_pct": round((misrouted / total) * 100.0, 1) if total else 0.0,
        "unsorted_pct": round((unsorted_total / total) * 100.0, 1) if total else 0.0,
        "deferred_pct": round((deferred / total) * 100.0, 1) if total else 0.0,
        "avg_ms": round(total_ms / total, 2) if total else 0.0,
        "embed_calls": len(embed_latencies),
        "first_embed_ms": first_embed_ms,
        "subsequent_embed_avg_ms": subsequent_embed_avg_ms,
        "records": records,
    }


def _mode_label(r: dict[str, Any]) -> str:
    if r["mode"] == "lite":
        return "Lite (규칙 전용)"
    if r["mode"] == "embedding":
        return f"규칙 + 임베딩 추천 ({r.get('model')})"
    return f"규칙 + Ollama ({r.get('model')})"


def _fmt_ratio(pct: float | None, num: int, den: int) -> str:
    if pct is None or den == 0:
        return f"— ({num}/{den})"
    return f"**{pct}%** ({num}/{den})"


def format_markdown_report(results: list[dict[str, Any]]) -> str:
    total_count = next((r.get("total", 0) for r in results if r.get("available")), len(BENCHMARK_CASES))
    lite_base = next((r for r in results if r.get("mode") == "lite" and r.get("available")), None)
    lines: list[str] = []
    lines.append(f"### 한국어 문서 분류 품질 벤치마크 (샘플 {total_count}건)")
    lines.append("")
    lines.append(
        "| 모드 | 자동 이동 정밀도 | 잘못 옮긴 건수 | 추천 정밀도 (추천 건수) | 정분류율 | 확인필요 (보류) | 평균 분류 시간 |"
    )
    lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: |")
    for r in results:
        if not r.get("available"):
            lines.append(f"| **{_mode_label(r)}** | 미실행 | - | - | - | - | {r.get('error', '')} |")
            continue
        auto_str = _fmt_ratio(r["auto_precision_pct"], r["auto_correct"], r["auto_moved"])
        rec_str = _fmt_ratio(
            r["recommend_precision_pct"], r["recommended_correct"], r["recommended_count"]
        )
        lines.append(
            f"| **{_mode_label(r)}** "
            f"| {auto_str} "
            f"| **{r['misrouted']}건** ({r['misroute_pct']}%) "
            f"| {rec_str} "
            f"| {r['accuracy_pct']}% ({r['correct']}/{r['total']}) "
            f"| {r['unsorted_pct']}% ({r['unsorted_total']}/{r['total']}, 보류 {r['deferred']}건) "
            f"| {r['avg_ms']} ms/건 |"
        )
    lines.append("")

    for r in results:
        if not r.get("available"):
            continue
        label = _mode_label(r)
        if lite_base is not None and r["mode"] != "lite":
            if r["mode"] == "embedding":
                lines.append(
                    f"- **{label} vs Lite:** 추천 채택 **{r['recommended_count']}건** "
                    f"(정추천 {r['recommended_correct']}건, 오추천 {r['recommended_misrouted']}건)"
                )
            else:
                def_delta = lite_base["deferred"] - r["deferred"]
                mis_delta = r["misrouted"] - lite_base["misrouted"]
                lines.append(
                    f"- **{label} vs Lite:** 보류 감소 **{def_delta:+d}건**, 잘못 옮긴 건수 변화 **{mis_delta:+d}건**"
                )
        if r["mode"] == "embedding" and r.get("embed_calls"):
            lines.append(
                f"- **{label} 호출 시간:** 총 {r['embed_calls']}회 (`/api/embed`), "
                f"첫 호출 {r['first_embed_ms']} ms, "
                f"후속 호출 평균 {r['subsequent_embed_avg_ms']} ms"
            )
        if r.get("confusion_pairs"):
            pairs_str = ", ".join(f"{pair} ({cnt}건)" for pair, cnt in r["confusion_pairs"])
            lines.append(f"- **{label} 자동 이동 혼동 폴더 쌍:** {pairs_str}")
        if r.get("recommend_confusion_pairs"):
            rec_pairs_str = ", ".join(
                f"{pair} ({cnt}건)" for pair, cnt in r["recommend_confusion_pairs"]
            )
            lines.append(f"- **{label} 오추천 혼동 폴더 쌍:** {rec_pairs_str}")
        misses = [rec for rec in r["records"] if rec["outcome"] != "correct"]
        if misses:
            lines.append("")
            lines.append(f"#### {label} 미일치/보류 상세 ({len(misses)}건)")
            for rec in misses:
                tag = "오분류" if rec["outcome"] == "misrouted" else "확인필요 보류"
                lines.append(
                    f"- `[{rec['id']}]` **{rec['filename']}** ({tag}): "
                    f"기대 `{rec['expected']}` → 결과 `{rec['predicted']}` ({rec['reason']})"
                )
            lines.append("")
    return "\n".join(lines).strip()


DEFAULT_SWEEP_SCORES = (0.35, 0.40, 0.45, 0.50, 0.55)
DEFAULT_SWEEP_MARGINS = (0.02, 0.04, 0.05, 0.08)


def _simulate_threshold_on_records(
    records: list[dict[str, Any]],
    min_score: float,
    min_margin: float,
) -> dict[str, Any]:
    """캐시된 임베딩 후보 원점수에서 (min_score, min_margin) 기준의 정추천·오추천·보류·실패를 계산합니다."""
    emb_candidates = [
        rec
        for rec in records
        if rec.get("method") in {"embedding_recommend", "embedding_deferred", "unsorted"}
    ]
    rec_total = 0
    rec_correct = 0
    rec_wrong = 0
    deferred = 0
    failed = 0
    for rec in emb_candidates:
        top_cat = rec.get("embedding_top_category")
        raw_score = rec.get("embedding_score")
        raw_margin = rec.get("embedding_margin")
        if top_cat is None or raw_score is None or raw_margin is None:
            failed += 1
            deferred += 1
            continue
        score = float(raw_score)
        margin = float(raw_margin)
        if score >= min_score and margin >= min_margin:
            rec_total += 1
            if top_cat == rec["expected"]:
                rec_correct += 1
            else:
                rec_wrong += 1
        else:
            deferred += 1
    precision_pct = round((rec_correct / rec_total) * 100.0, 1) if rec_total else None
    return {
        "min_score": min_score,
        "min_margin": min_margin,
        "candidates": len(emb_candidates),
        "recommended": rec_total,
        "correct": rec_correct,
        "misrouted": rec_wrong,
        "deferred": deferred,
        "failed": failed,
        "precision_pct": precision_pct,
    }


def sweep_embedding_thresholds(
    cfg: dict[str, Any],
    tune_cases: list[BenchmarkCase],
    eval_cases: list[BenchmarkCase] | None = None,
    min_scores: tuple[float, ...] = DEFAULT_SWEEP_SCORES,
    min_margins: tuple[float, ...] = DEFAULT_SWEEP_MARGINS,
) -> dict[str, Any]:
    """튜닝 표본에서 (min_score, min_margin)을 탐색하고, 별도 평가 표본으로 최종 검증합니다."""
    tune_eval = evaluate_mode(cfg, "embedding", cases=tune_cases)
    if not tune_eval.get("available"):
        return {
            "available": False,
            "error": tune_eval.get("error", "임베딩 모델을 사용할 수 없습니다."),
        }

    tune_grid: list[dict[str, Any]] = []
    for ms in min_scores:
        for mm in min_margins:
            tune_grid.append(_simulate_threshold_on_records(tune_eval["records"], ms, mm))

    # 선택 기준: 오추천 최소화 -> 정추천 최대화 -> 더 보수적인 높은 임곗값(min_score, min_margin) 우선
    best_tune = min(
        tune_grid,
        key=lambda row: (row["misrouted"], -row["correct"], -row["min_score"], -row["min_margin"]),
    )

    eval_available: bool | None = None
    eval_error: str | None = None
    eval_total: int | None = None
    holdout_selected: dict[str, Any] | None = None
    if eval_cases is not None:
        eval_total = len(eval_cases)
        holdout_summary = evaluate_mode(cfg, "embedding", cases=eval_cases)
        if holdout_summary.get("available"):
            eval_available = True
            eval_total = holdout_summary["total"]
            holdout_selected = _simulate_threshold_on_records(
                holdout_summary["records"],
                best_tune["min_score"],
                best_tune["min_margin"],
            )
        else:
            eval_available = False
            eval_error = str(holdout_summary.get("error", "별도 평가 표본 실행 실패"))

    return {
        "available": True,
        "model": tune_eval.get("model"),
        "tune_total": tune_eval["total"],
        "tune_candidates": best_tune["candidates"],
        "tune_failed": best_tune["failed"],
        "tune_grid": tune_grid,
        "selected": best_tune,
        "eval_available": eval_available,
        "eval_error": eval_error,
        "eval_total": eval_total,
        "eval_selected": holdout_selected,
        "first_embed_ms": tune_eval.get("first_embed_ms"),
        "subsequent_embed_avg_ms": tune_eval.get("subsequent_embed_avg_ms"),
    }


def format_sweep_report(sweep: dict[str, Any]) -> str:
    if not sweep.get("available"):
        return f"[실패] 임베딩 임곗값 탐색 불가: {sweep.get('error', '')}"

    lines: list[str] = []
    fail_note = f", 호출 실패 {sweep.get('tune_failed', 0)}건" if sweep.get("tune_failed") else ""
    lines.append(
        f"### 임베딩 추천 임곗값 탐색 ({sweep.get('model')}) — "
        f"튜닝 표본 {sweep['tune_total']}건 (규칙 보류 후보 {sweep['tune_candidates']}건{fail_note})"
    )
    lines.append("")
    lines.append("| min_score | min_margin | 추천 채택 | 정추천 | 오추천 | 보류 (실패 포함) | 호출 실패 | 추천 정밀도 |")
    lines.append("| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for row in sweep["tune_grid"]:
        prec = _fmt_ratio(row["precision_pct"], row["correct"], row["recommended"])
        lines.append(
            f"| {row['min_score']:.2f} | {row['min_margin']:.2f} "
            f"| {row['recommended']}건 | {row['correct']}건 | {row['misrouted']}건 "
            f"| {row['deferred']}건 | {row['failed']}건 | {prec} |"
        )
    lines.append("")
    sel = sweep["selected"]
    lines.append(
        f"- **튜닝 표본 최적 후보:** `min_score={sel['min_score']:.2f}`, `min_margin={sel['min_margin']:.2f}` "
        f"(정추천 {sel['correct']}건, 오추천 {sel['misrouted']}건, 보류 {sel['deferred']}건, 호출 실패 {sel['failed']}건)"
    )

    if sweep.get("eval_available") is True and sweep.get("eval_selected") is not None:
        ev = sweep["eval_selected"]
        ev_prec = _fmt_ratio(ev["precision_pct"], ev["correct"], ev["recommended"])
        lines.append("")
        lines.append(
            f"#### 최종 평가 표본 검증 (별도 Holdout {sweep['eval_total']}건 · 규칙 보류 후보 {ev['candidates']}건)"
        )
        lines.append(
            f"- 적용 기준 `min_score={ev['min_score']:.2f}`, `min_margin={ev['min_margin']:.2f}`: "
            f"추천 채택 **{ev['recommended']}건** (정추천 **{ev['correct']}건**, 오추천 **{ev['misrouted']}건**, "
            f"보류 **{ev['deferred']}건**, 호출 실패 **{ev['failed']}건**, 정밀도 {ev_prec})"
        )
    elif sweep.get("eval_available") is False:
        lines.append("")
        lines.append(
            f"#### 최종 평가 표본 검증 실패 (별도 Holdout {sweep.get('eval_total')}건)"
        )
        lines.append(f"- [오류] 별도 평가 표본을 실행하지 못했습니다: {sweep.get('eval_error')}")
    else:
        lines.append(
            "> [주의] `--eval-dataset`이 지정되지 않아 단일 표본에서만 탐색했습니다. "
            "실제 적용 전에는 임곗값 선택에 쓰지 않은 별도 승인 표본(`--eval-dataset`)으로 오추천 건수를 검증하세요."
        )
    return "\n".join(lines).strip()


def main() -> int:
    parser = argparse.ArgumentParser(description="한국어 문서 분류 품질 벤치마크")
    parser.add_argument(
        "--mode",
        choices=["lite", "embedding", "ollama", "both", "all"],
        default="both",
        help="평가 모드 (lite, embedding, ollama, both=lite+ollama, all=lite+embedding+ollama)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).parent / "config.yaml",
        help="설정 파일 경로",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=None,
        help="외부 승인 표본 JSON 파일 경로 (미지정 시 기본 30건 합성 회귀셋 사용)",
    )
    parser.add_argument(
        "--eval-dataset",
        dest="eval_dataset",
        type=Path,
        default=None,
        help="--sweep 시 임곗값 선택에 쓰지 않는 최종 평가용 Holdout JSON 파일 경로",
    )
    parser.add_argument(
        "--sweep",
        action="store_true",
        help="임베딩 (min_score, min_margin) 조합별 정추천·오추천·보류 건수 탐색",
    )
    parser.add_argument(
        "--json",
        dest="json_out",
        type=Path,
        default=None,
        help="상세 결과를 JSON 파일로 저장할 경로",
    )
    parser.add_argument(
        "--markdown",
        action="store_true",
        help="Markdown 요약 표 형식으로 출력",
    )
    args = parser.parse_args()

    cfg = organizer.load_config(args.config)
    cases = _load_external_cases(args.dataset) if args.dataset else BENCHMARK_CASES

    if args.sweep:
        eval_cases = _load_external_cases(args.eval_dataset) if args.eval_dataset else None
        sweep_res = sweep_embedding_thresholds(cfg, tune_cases=cases, eval_cases=eval_cases)
        if args.json_out:
            args.json_out.write_text(
                json.dumps(sweep_res, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        print(format_sweep_report(sweep_res))
        return 0 if sweep_res.get("available") else 1

    if args.mode == "both":
        modes = ["lite", "ollama"]
    elif args.mode == "all":
        modes = ["lite", "embedding", "ollama"]
    else:
        modes = [args.mode]
    results = [evaluate_mode(cfg, m, cases=cases) for m in modes]

    if args.json_out:
        args.json_out.write_text(
            json.dumps(results, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    print(format_markdown_report(results))
    if args.mode in {"ollama", "embedding"} and not results[0].get("available"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
