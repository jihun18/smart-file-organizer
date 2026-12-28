"""스캔 PDF 및 이미지(영수증 사진 등)에서 로컬 OCR로 텍스트를 추출합니다."""

from __future__ import annotations

from pathlib import Path
from typing import Any

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}

_OCR_ENGINE: Any | None = None
_OCR_INIT_FAILED = False


def _get_engine() -> Any | None:
    """RapidOCR 엔진을 필요할 때만 1회 초기화합니다."""
    global _OCR_ENGINE, _OCR_INIT_FAILED
    if _OCR_ENGINE is not None:
        return _OCR_ENGINE
    if _OCR_INIT_FAILED:
        return None

    try:
        from rapidocr import RapidOCR

        # RapidOCR v3+에서는 한국어 인식 모델 지정 시도, 미지원 버전이면 기본 엔진으로 폴백
        try:
            from rapidocr import LangRec

            _OCR_ENGINE = RapidOCR(params={"Rec.lang_type": LangRec.KOREAN})
        except Exception:
            _OCR_ENGINE = RapidOCR()
        return _OCR_ENGINE
    except Exception:
        _OCR_INIT_FAILED = True
        return None


def _run_ocr_on_image_obj(img: Any) -> str:
    engine = _get_engine()
    if engine is None:
        return ""
    try:
        result = engine(img)
    except Exception:
        return ""

    # RapidOCR v2/v3 반환 형식 호환 처리
    if result is None:
        return ""
    txts = getattr(result, "txts", None)
    if txts:
        return " ".join(str(t).strip() for t in txts if str(t).strip())

    if isinstance(result, tuple) and result[0]:
        lines = []
        for item in result[0]:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                lines.append(str(item[1]).strip())
        return " ".join(ln for ln in lines if ln)
    return ""


def ocr_image_file(path: Path, max_chars: int = 1500) -> str:
    """이미지 파일에서 텍스트를 추출합니다."""
    if path.suffix.lower() not in IMAGE_EXTENSIONS:
        return ""
    try:
        from PIL import Image

        with Image.open(path) as img:
            rgb = img.convert("RGB")
            return _run_ocr_on_image_obj(rgb)[:max_chars]
    except Exception:
        return ""


def ocr_scanned_pdf(path: Path, max_pages: int = 2, max_chars: int = 1500) -> str:
    """텍스트가 없는 스캔 PDF의 앞 페이지를 이미지로 렌더링해 OCR을 수행합니다."""
    try:
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(str(path))
        chunks: list[str] = []
        total = 0
        try:
            page_count = min(len(pdf), max_pages)
            for idx in range(page_count):
                page = pdf[idx]
                bitmap = page.render(scale=2.0)
                pil_img = bitmap.to_pil()
                page_text = _run_ocr_on_image_obj(pil_img)
                if page_text:
                    chunks.append(page_text)
                    total += len(page_text)
                    if total >= max_chars:
                        break
        finally:
            pdf.close()
        return " ".join(chunks)[:max_chars]
    except Exception:
        return ""
