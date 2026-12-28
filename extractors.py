"""문서 파일(PDF, DOCX, PPTX, XLSX, HWPX, HWP, TXT)에서 앞부분 텍스트를 빠르게 추출합니다."""

from __future__ import annotations

import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path

from typing import Callable

from ocr import IMAGE_EXTENSIONS, ocr_image_file, ocr_scanned_pdf

TEXT_EXTENSIONS = {".txt", ".md", ".csv", ".log", ".json"}
DOCUMENT_EXTENSIONS = {
    ".pdf",
    ".docx",
    ".pptx",
    ".xlsx",
    ".hwpx",
    ".hwp",
    *TEXT_EXTENSIONS,
}


def extract_text(
    path: Path,
    max_chars: int = 1500,
    ocr_scanned_pdf_enabled: bool = False,
    ocr_images_enabled: bool = False,
    ocr_pdf_pages: int = 2,
    logger: Callable[[str], None] | None = None,
) -> str:
    """파일 확장자에 맞는 추출기로 최대 max_chars 글자의 텍스트를 반환합니다."""
    ext = path.suffix.lower()
    try:
        if ext == ".pdf":
            text = _extract_pdf(path, max_chars)
            if ocr_scanned_pdf_enabled and len(_clean_whitespace(text)) < 30:
                ocr_txt = ocr_scanned_pdf(
                    path, max_pages=ocr_pdf_pages, max_chars=max_chars, logger=logger
                )
                if ocr_txt:
                    text = ocr_txt
        elif ext == ".docx":
            text = _extract_docx(path, max_chars)
        elif ext == ".pptx":
            text = _extract_pptx(path, max_chars)
        elif ext == ".xlsx":
            text = _extract_xlsx(path, max_chars)
        elif ext == ".hwpx":
            text = _extract_hwpx(path, max_chars)
        elif ext == ".hwp":
            text = _extract_hwp(path, max_chars)
        elif ext in TEXT_EXTENSIONS:
            text = _extract_plain_text(path, max_chars)
        elif ext in IMAGE_EXTENSIONS and ocr_images_enabled:
            text = ocr_image_file(path, max_chars=max_chars, logger=logger)
        else:
            return ""
    except Exception:
        # 손상되거나 암호가 걸린 문서는 에러로 멈추지 않고 빈 문자열로 안전하게 처리
        return ""

    return _clean_whitespace(text)[:max_chars]


def _clean_whitespace(text: str) -> str:
    cleaned_lines: list[str] = []
    for raw_line in text.replace("\x00", " ").splitlines():
        line = " ".join(raw_line.split())
        if line:
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def _extract_plain_text(path: Path, max_chars: int) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
        try:
            with path.open("r", encoding=encoding, errors="strict") as f:
                return f.read(max_chars * 2)
        except UnicodeDecodeError:
            continue
    with path.open("r", encoding="utf-8", errors="ignore") as f:
        return f.read(max_chars * 2)


def _extract_pdf(path: Path, max_chars: int) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            return ""

    chunks: list[str] = []
    total = 0
    for page in reader.pages[:5]:
        page_text = page.extract_text() or ""
        if page_text:
            chunks.append(page_text)
            total += len(page_text)
            if total >= max_chars:
                break
    return "\n".join(chunks)


def _extract_docx(path: Path, max_chars: int) -> str:
    from docx import Document

    doc = Document(str(path))
    chunks: list[str] = []
    total = 0

    for para in doc.paragraphs:
        if para.text.strip():
            chunks.append(para.text.strip())
            total += len(para.text)
            if total >= max_chars:
                return "\n".join(chunks)

    for table in doc.tables:
        for row in table.rows:
            row_text = " ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
            if row_text:
                chunks.append(row_text)
                total += len(row_text)
                if total >= max_chars:
                    return "\n".join(chunks)

    return "\n".join(chunks)


def _extract_pptx(path: Path, max_chars: int) -> str:
    from pptx import Presentation

    prs = Presentation(str(path))
    chunks: list[str] = []
    total = 0
    for slide_idx, slide in enumerate(prs.slides):
        if slide_idx >= 10:
            break
        for shape in slide.shapes:
            if shape.has_text_frame:
                txt = shape.text_frame.text.strip()
                if txt:
                    chunks.append(txt)
                    total += len(txt)
                    if total >= max_chars:
                        return "\n".join(chunks)
            elif shape.has_table:
                for row in shape.table.rows:
                    row_txt = " ".join(c.text.strip() for c in row.cells if c.text.strip())
                    if row_txt:
                        chunks.append(row_txt)
                        total += len(row_txt)
                        if total >= max_chars:
                            return "\n".join(chunks)
    return "\n".join(chunks)


def _extract_xlsx(path: Path, max_chars: int) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    chunks: list[str] = []
    total = 0
    try:
        for sheet_name in wb.sheetnames[:3]:
            ws = wb[sheet_name]
            chunks.append(sheet_name)
            for row_idx, row in enumerate(ws.iter_rows(values_only=True)):
                if row_idx >= 30:
                    break
                vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                if vals:
                    line = " ".join(vals)
                    chunks.append(line)
                    total += len(line)
                    if total >= max_chars:
                        return "\n".join(chunks)
    finally:
        wb.close()
    return "\n".join(chunks)


def _extract_hwpx(path: Path, max_chars: int) -> str:
    """HWPX(OWPML)는 ZIP 기반 XML 구조이므로 별도 한컴 프로그램 없이 텍스트 추출 가능."""
    chunks: list[str] = []
    total = 0
    with zipfile.ZipFile(path, "r") as zf:
        names = zf.namelist()
        # 1) Preview/PrvText.txt가 있으면 가장 빠름
        if "Preview/PrvText.txt" in names:
            raw = zf.read("Preview/PrvText.txt")
            preview = raw.decode("utf-8", errors="ignore").strip()
            if preview:
                return preview[:max_chars]

        # 2) Contents/section*.xml 파싱 (문단 <p> 단위로 줄바꿈 보존)
        section_files = sorted(
            n for n in names if n.startswith("Contents/section") and n.endswith(".xml")
        )
        for sec in section_files[:3]:
            root = ET.fromstring(zf.read(sec))
            paragraphs = [
                elem for elem in root.iter() if elem.tag.endswith("}p") or elem.tag == "p"
            ]
            if paragraphs:
                for p_elem in paragraphs:
                    runs = [
                        t_elem.text.strip()
                        for t_elem in p_elem.iter()
                        if (t_elem.tag.endswith("}t") or t_elem.tag == "t")
                        and t_elem.text
                        and t_elem.text.strip()
                    ]
                    if runs:
                        para_text = " ".join(runs)
                        chunks.append(para_text)
                        total += len(para_text) + 1
                        if total >= max_chars:
                            return "\n".join(chunks)
            else:
                for elem in root.iter():
                    if elem.tag.endswith("}t") or elem.tag == "t":
                        if elem.text and elem.text.strip():
                            chunks.append(elem.text.strip())
                            total += len(elem.text) + 1
                            if total >= max_chars:
                                return "\n".join(chunks)
    return "\n".join(chunks)


def _extract_hwp(path: Path, max_chars: int) -> str:
    """HWP v5(OLE2)에서 PrvText 또는 BodyText/Section0 텍스트를 추출합니다."""
    import olefile

    if not olefile.isOleFile(str(path)):
        return ""

    with olefile.OleFileIO(str(path)) as ole:
        # 1) PrvText 스트림(UTF-16LE 미리보기 텍스트)이 가장 빠르고 안정적
        if ole.exists("PrvText"):
            raw = ole.openstream("PrvText").read()
            preview = raw.decode("utf-16le", errors="ignore").strip()
            if preview:
                return preview[:max_chars]

        # 2) FileHeader에서 압축/암호화 여부 확인 후 BodyText/Section* 디코딩
        is_compressed = True
        if ole.exists("FileHeader"):
            header = ole.openstream("FileHeader").read()
            if len(header) >= 40:
                props = struct.unpack_from("<I", header, 36)[0]
                is_compressed = bool(props & 0x01)
                is_encrypted = bool(props & 0x02)
                if is_encrypted:
                    return ""

        sections = sorted(
            "/".join(entry)
            for entry in ole.listdir()
            if len(entry) == 2 and entry[0] == "BodyText" and entry[1].startswith("Section")
        )

        chunks: list[str] = []
        total = 0
        for sec in sections[:2]:
            data = ole.openstream(sec).read()
            if is_compressed:
                try:
                    data = zlib.decompress(data, -15)
                except zlib.error:
                    continue

            text = _parse_hwp_section_records(data, max_chars - total)
            if text:
                chunks.append(text)
                total += len(text)
                if total >= max_chars:
                    break
        return " ".join(chunks)


def _parse_hwp_section_records(data: bytes, limit: int) -> str:
    """HWP v5 바이너리 레코드 중 문단 텍스트(HWPTAG_PARA_TEXT = 67)만 추출합니다."""
    out: list[str] = []
    pos = 0
    length = len(data)
    total = 0

    while pos + 4 <= length and total < limit:
        header = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        tag_id = header & 0x3FF
        size = (header >> 20) & 0xFFF
        if size == 0xFFF:
            if pos + 4 > length:
                break
            size = struct.unpack_from("<I", data, pos)[0]
            pos += 4

        if pos + size > length:
            break

        if tag_id == 67:  # HWPTAG_PARA_TEXT
            rec = data[pos : pos + size]
            i = 0
            chars: list[str] = []
            while i + 2 <= len(rec):
                code = struct.unpack_from("<H", rec, i)[0]
                i += 2
                # HWP 제어 문자 처리 (확장 제어 문자는 14바이트 추가 건너뜀)
                if code in (1, 2, 3, 11, 12, 14, 15, 16, 17, 18, 21, 22, 23):
                    i += 12
                elif code in (0, 4, 5, 6, 7, 8, 9, 10, 13, 19, 20, 24, 25, 26, 27, 28, 29, 30, 31):
                    if code in (10, 13):
                        chars.append(" ")
                else:
                    chars.append(chr(code))
            line = "".join(chars).strip()
            if line:
                out.append(line)
                total += len(line)

        pos += size

    return " ".join(out)
