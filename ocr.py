"""스캔 PDF 및 이미지(영수증 사진 등)에서 로컬 OCR(RapidOCR 한국어 PP-OCRv5)로 텍스트를 추출합니다."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}

_OCR_ENGINE: Any | None = None
_OCR_INIT_FAILED = False
_OCR_LAST_ERROR: str | None = None


def get_last_ocr_error() -> str | None:
    return _OCR_LAST_ERROR


def _report_error(msg: str, logger: Callable[[str], None] | None = None) -> None:
    global _OCR_LAST_ERROR
    _OCR_LAST_ERROR = msg
    if logger is not None:
        logger(msg)
    else:
        try:
            print(msg, flush=True)
        except Exception:
            pass


def _get_engine(logger: Callable[[str], None] | None = None) -> Any | None:
    """RapidOCR 한국어 엔진(PP-OCRv5 우선, PP-OCRv4 폴백)을 필요할 때 1회 초기화합니다."""
    global _OCR_ENGINE, _OCR_INIT_FAILED
    if _OCR_ENGINE is not None:
        return _OCR_ENGINE
    if _OCR_INIT_FAILED:
        return None

    try:
        from rapidocr import RapidOCR
    except Exception as exc:
        _OCR_INIT_FAILED = True
        _report_error(f"[OCR 경고] rapidocr 패키지를 불러올 수 없습니다 ({exc})", logger)
        return None

    errors: list[str] = []
    try:
        from rapidocr import LangRec, ModelType, OCRVersion

        # RapidOCR 3.10+ 기본값(PP-OCRv6 / small)은 한국어를 지원하지 않으므로
        # PP-OCRv5 + mobile 조합(korean_PP-OCRv5_rec_mobile.onnx)을 명시 지정
        for version_name in ("PPOCRV5", "PPOCRV4"):
            ocr_ver = getattr(OCRVersion, version_name, None)
            if ocr_ver is None:
                continue
            try:
                _OCR_ENGINE = RapidOCR(
                    params={
                        "Rec.lang_type": LangRec.KOREAN,
                        "Rec.ocr_version": ocr_ver,
                        "Rec.model_type": ModelType.MOBILE,
                    }
                )
                return _OCR_ENGINE
            except Exception as exc:
                errors.append(f"{version_name}: {exc}")
    except Exception as exc:
        errors.append(f"LangRec/OCRVersion/ModelType import: {exc}")

    # 구버전 RapidOCR 호환 폴백
    try:
        _OCR_ENGINE = RapidOCR()
        _report_error(
            f"[OCR 안내] 한국어 전용 모델 초기화 실패({'; '.join(errors)}) -> 기본 OCR 모델로 폴백합니다.",
            logger,
        )
        return _OCR_ENGINE
    except Exception as exc:
        _OCR_INIT_FAILED = True
        errors.append(f"default: {exc}")
        _report_error(f"[OCR 오류] RapidOCR 초기화 실패: {'; '.join(errors)}", logger)
        return None


def _run_ocr_on_image_obj(img: Any, logger: Callable[[str], None] | None = None) -> str:
    engine = _get_engine(logger=logger)
    if engine is None:
        return ""
    try:
        result = engine(img)
    except Exception as exc:
        _report_error(f"[OCR 오류] 이미지 인식 중 오류 발생: {exc}", logger)
        return ""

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


def ocr_image_file(
    path: Path,
    max_chars: int = 1500,
    logger: Callable[[str], None] | None = None,
) -> str:
    """이미지 파일에서 텍스트를 추출합니다."""
    if path.suffix.lower() not in IMAGE_EXTENSIONS:
        return ""
    try:
        from PIL import Image

        with Image.open(path) as img:
            rgb = img.convert("RGB")
            return _run_ocr_on_image_obj(rgb, logger=logger)[:max_chars]
    except Exception as exc:
        _report_error(f"[OCR 오류] 이미지 열기 실패({path.name}): {exc}", logger)
        return ""


def ocr_scanned_pdf(
    path: Path,
    max_pages: int = 2,
    max_chars: int = 1500,
    logger: Callable[[str], None] | None = None,
) -> str:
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
                page_text = _run_ocr_on_image_obj(pil_img, logger=logger)
                if page_text:
                    chunks.append(page_text)
                    total += len(page_text)
                    if total >= max_chars:
                        break
        finally:
            pdf.close()
        return " ".join(chunks)[:max_chars]
    except Exception as exc:
        _report_error(f"[OCR 오류] 스캔 PDF 처리 실패({path.name}): {exc}", logger)
        return ""
