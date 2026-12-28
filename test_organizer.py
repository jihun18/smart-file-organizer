"""전체 기능(문서 추출, 파일명 정돈, 하이브리드 분류, OCR 이미지 영수증, 가계부 CSV, 되돌리기, 트레이 아이콘) 검증."""

from __future__ import annotations

import csv
import json
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from docx import Document
import openpyxl
from PIL import Image
from pptx import Presentation

import organizer
from extractors import extract_text
from tray_app import _create_tray_icon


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


def _create_dummy_image(path: Path) -> None:
    Image.new("RGB", (40, 40), color=(240, 240, 240)).save(str(path))


def run_tests() -> None:
    # 0) 파일명 군더더기 정리 및 트레이 아이콘 생성 테스트
    assert (
        organizer.strip_filename_clutter("[공개자료]임베디드SW개발_L5_20V1 - 복사본 (2)")
        == "[공개자료]임베디드SW개발_L5_20V1"
    )
    assert organizer.strip_filename_clutter("견적서(1)") == "견적서"
    assert organizer.strip_filename_clutter("report - Copy") == "report"
    assert _create_tray_icon(True).size == (64, 64)
    assert _create_tray_icon(False).size == (64, 64)

    base_cfg = organizer.load_config(Path(__file__).parent / "config.yaml")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        watch_dir = tmp_path / "Downloads"
        target_root = tmp_path / "Sorted"
        history_path = tmp_path / "history.jsonl"
        log_path = tmp_path / "organizer.log"
        watch_dir.mkdir()

        f_docx = watch_dir / "final_v2 - 복사본.docx"
        _create_sample_docx(f_docx, "2026년 12월 OO프로젝트 공급가액 및 견적서입니다.")

        f_pptx = watch_dir / "deck_01 (1).pptx"
        _create_sample_pptx(f_pptx, "2027 신규 서비스 기획안 발표자료")

        f_hwpx = watch_dir / "doc_99.hwpx"
        _create_sample_hwpx(f_hwpx, "사내 보안 규정 개정 안내문 및 협조전")

        f_xlsx = watch_dir / "export_12.xlsx"
        _create_sample_xlsx(f_xlsx, "2026-12-20 현대카드 명세서 승인금액 125,000원")

        f_ambiguous = watch_dir / "scan_0042.txt"
        f_ambiguous.write_text("제주도 서귀포 숙소 2박 3일 가족 일정 메모", encoding="utf-8")

        f_receipt_img = watch_dir / "KakaoTalk_receipt.jpg"
        _create_dummy_image(f_receipt_img)

        f_plain_img = watch_dir / "screenshot_01.png"
        _create_dummy_image(f_plain_img)

        f_temp = watch_dir / "downloading.crdownload"
        f_temp.write_text("partial", encoding="utf-8")

        # 1) 문서 텍스트 추출 검증
        assert "견적서" in extract_text(f_docx)
        assert "기획안" in extract_text(f_pptx)
        assert "안내문" in extract_text(f_hwpx)
        assert "명세서" in extract_text(f_xlsx)

        cfg = dict(base_cfg)
        cfg["watch_dir"] = str(watch_dir)
        cfg["target_root"] = str(target_root)

        # 2) OCR 목(mock) + Ollama 목으로 하이브리드 분류 & 가계부 CSV 검증
        def fake_ocr_image(p: Path, max_chars: int = 1500) -> str:
            if "receipt" in p.name:
                return "스타벅스 영수증 2026.12.25 합계: 14,500원"
            return ""

        classifier_ai = organizer.HybridClassifier(cfg, force_no_ai=False, log_path=log_path)
        classifier_ai._ollama_checked = True
        classifier_ai._ollama_available = True

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "response": json.dumps(
                {
                    "category": "일상/여행_예약",
                    "confidence": 0.92,
                    "suggested_name": "제주도_가족여행_메모",
                    "reason": "제주도 숙소 및 여행 일정 내용",
                },
                ensure_ascii=False,
            )
        }

        with (
            patch("extractors.ocr_image_file", side_effect=fake_ocr_image),
            patch("organizer.requests.post", return_value=mock_resp),
        ):
            organizer.run_once(cfg, classifier_ai, history_path, dry_run=False, log_path=log_path)

        # 파일명 군더더기("- 복사본", "(1)") 제거 확인
        assert list((target_root / "업무/견적_계약").glob("*_final_v2.docx"))
        assert list((target_root / "업무/기획_보고").glob("*_deck_01.pptx"))
        assert list((target_root / "업무/공문_행정").glob("*_doc_99.hwpx"))
        assert list((target_root / "일상/금융_영수증").glob("*_export_12.xlsx"))
        assert list((target_root / "일상/금융_영수증").glob("*_KakaoTalk_receipt.jpg"))
        assert list((target_root / "자료/이미지").glob("*_screenshot_01.png"))
        assert list((target_root / "일상/여행_예약").glob("*_제주도_가족여행_메모.txt"))
        assert f_temp.exists(), "임시 다운로드 파일은 무시되어야 함"
        assert log_path.exists(), "활동 로그 파일이 생성되어야 함"

        # 3) 가계부 CSV 기록 검증 (영수증 2건: 125000원, 14500원)
        csv_path = target_root / "가계부_영수증.csv"
        assert csv_path.exists()
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        assert len(rows) == 3  # 헤더 1 + 영수증 2건
        amounts = {r[2] for r in rows[1:]}
        dates = {r[1] for r in rows[1:]}
        assert amounts == {"125000", "14500"}
        assert dates == {"2026-12-20", "2026-12-25"}

        # 4) 되돌리기(Undo) 검증
        organizer.run_undo(history_path, undo_all=False, log_path=log_path)
        assert f_docx.exists()
        assert f_pptx.exists()
        assert f_hwpx.exists()
        assert f_xlsx.exists()
        assert f_receipt_img.exists()
        assert f_plain_img.exists()
        assert f_ambiguous.exists()

    print("\n✅ 모든 검증 테스트 통과 (파일명 정돈, OCR 이미지 분류, 가계부 CSV, 트레이 아이콘, 되돌리기)")


if __name__ == "__main__":
    run_tests()
