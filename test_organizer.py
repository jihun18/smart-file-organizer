"""샘플 문서(DOCX, PPTX, XLSX, HWPX, TXT)로 추출·분류·미리보기·되돌리기·Ollama 폴백을 검증합니다."""

from __future__ import annotations

import json
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from docx import Document
from pptx import Presentation
import openpyxl

import organizer
from extractors import extract_text


def _create_sample_hwpx(path: Path, text: str) -> None:
    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<hs:sec xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" '
        'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph">'
        f"<hp:p><hp:run><hp:t>{text}</hp:t></hp:run></hp:p>"
        "</hs:sec>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Contents/section0.xml", xml_body.encode("utf-8"))


def _create_sample_docx(path: Path, text: str) -> None:
    doc = Document()
    doc.add_paragraph(text)
    doc.save(str(path))


def _create_sample_pptx(path: Path, text: str) -> None:
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = text
    prs.save(str(path))


def _create_sample_xlsx(path: Path, text: str) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = text
    wb.save(str(path))


def run_tests() -> None:
    base_cfg = organizer.load_config(Path(__file__).parent / "config.yaml")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        watch_dir = tmp_path / "Downloads"
        target_root = tmp_path / "Sorted"
        history_path = tmp_path / "history.jsonl"
        watch_dir.mkdir()

        # 애매한 파일명이지만 본문에 한국어 핵심 내용이 들어 있는 샘플 생성
        f_docx = watch_dir / "final_v2.docx"
        _create_sample_docx(f_docx, "2026년 12월 OO프로젝트 공급가액 및 견적서입니다.")

        f_pptx = watch_dir / "deck_01.pptx"
        _create_sample_pptx(f_pptx, "2027 신규 서비스 기획안 발표자료")

        f_hwpx = watch_dir / "doc_99.hwpx"
        _create_sample_hwpx(f_hwpx, "사내 보안 규정 개정 안내문 및 협조전")

        f_xlsx = watch_dir / "export_12.xlsx"
        _create_sample_xlsx(f_xlsx, "12월 현대카드 명세서 승인금액 합계")

        f_ambiguous = watch_dir / "scan_0042.txt"
        f_ambiguous.write_text("제주도 서귀포 숙소 2박 3일 가족 일정 메모", encoding="utf-8")

        f_temp = watch_dir / "downloading.crdownload"
        f_temp.write_text("partial", encoding="utf-8")

        # 1) 텍스트 추출 검증
        assert "견적서" in extract_text(f_docx)
        assert "기획안" in extract_text(f_pptx)
        assert "안내문" in extract_text(f_hwpx)
        assert "명세서" in extract_text(f_xlsx)

        cfg = dict(base_cfg)
        cfg["watch_dir"] = str(watch_dir)
        cfg["target_root"] = str(target_root)

        # 2) 미리보기(dry-run) 검증: 파일이 실제로 움직이지 않아야 함
        classifier_no_ai = organizer.HybridClassifier(cfg, force_no_ai=True)
        organizer.run_once(cfg, classifier_no_ai, history_path, dry_run=True)
        assert f_docx.exists() and f_hwpx.exists() and not history_path.exists()

        # 3) 하이브리드 실제 정리 검증 (규칙 1차 + 애매한 파일은 Mock Ollama 2차)
        classifier_ai = organizer.HybridClassifier(cfg, force_no_ai=False)
        classifier_ai._ollama_checked = True
        classifier_ai._ollama_available = True

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "response": json.dumps(
                {
                    "category": "일상/여행_예약",
                    "suggested_name": "제주도_가족여행_메모",
                    "reason": "제주도 숙소 및 여행 일정 내용",
                },
                ensure_ascii=False,
            )
        }

        with patch("organizer.requests.post", return_value=mock_resp):
            organizer.run_once(cfg, classifier_ai, history_path, dry_run=False)

        assert not f_docx.exists()
        assert not f_pptx.exists()
        assert not f_hwpx.exists()
        assert not f_xlsx.exists()
        assert not f_ambiguous.exists()
        assert f_temp.exists(), "임시 다운로드 파일은 무시되어야 함"

        assert list((target_root / "업무/견적_계약").glob("*final_v2.docx"))
        assert list((target_root / "업무/기획_보고").glob("*deck_01.pptx"))
        assert list((target_root / "업무/공문_행정").glob("*doc_99.hwpx"))
        assert list((target_root / "일상/금융_영수증").glob("*export_12.xlsx"))
        assert list((target_root / "일상/여행_예약").glob("*제주도_가족여행_메모.txt"))

        # 4) 되돌리기(Undo) 검증
        organizer.run_undo(history_path, undo_all=False)
        assert f_docx.exists()
        assert f_pptx.exists()
        assert f_hwpx.exists()
        assert f_xlsx.exists()
        assert f_ambiguous.exists()

    print("\n✅ 모든 검증 테스트 통과 (DOCX/PPTX/XLSX/HWPX 추출, 하이브리드 분류, 미리보기, 되돌리기)")


if __name__ == "__main__":
    run_tests()
