"""영수증·명세서에서 날짜·금액·내용을 추출해 엑셀 호환 CSV(UTF-8 BOM)로 자동 기록합니다."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

DATE_PATTERNS = [
    re.compile(r"(20\d{2})[.\-/년\s]+(1[0-2]|0?[1-9])[.\-/월\s]+(3[01]|[12]\d|0?[1-9])(?!\d)"),
]

# 합계/결제금액/승인금액 등 핵심 금액 키워드 우선 매칭
PRIORITY_AMOUNT_RE = re.compile(
    r"(?:합\s*계|총\s*액|결제\s*금액|승인\s*금액|청구\s*금액|받을\s*금액|이용\s*금액|카드\s*결제)\s*[:：]?\s*₩?\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{3,9})\s*원?",
    re.IGNORECASE,
)
GENERAL_AMOUNT_RE = re.compile(r"([0-9]{1,3}(?:,[0-9]{3})+)\s*원?")

CSV_HEADERS = ["기록일시", "거래일자", "금액(원)", "항목/파일명", "분류", "저장경로"]


@dataclass
class ReceiptEntry:
    tx_date: str
    amount: int | None
    label: str


def parse_receipt_info(text: str, fallback_path: Path) -> ReceiptEntry:
    """본문 텍스트에서 거래일자·금액을 추출합니다."""
    tx_date = _extract_date(text) or datetime.fromtimestamp(
        fallback_path.stat().st_mtime
    ).strftime("%Y-%m-%d")
    amount = _extract_amount(text)
    label = fallback_path.stem
    return ReceiptEntry(tx_date=tx_date, amount=amount, label=label)


def _extract_date(text: str) -> str | None:
    if not text:
        return None
    for pattern in DATE_PATTERNS:
        m = pattern.search(text)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if 2000 <= y <= 2099 and 1 <= mo <= 12 and 1 <= d <= 31:
                return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def _extract_amount(text: str) -> int | None:
    if not text:
        return None

    priority_matches = PRIORITY_AMOUNT_RE.findall(text)
    if priority_matches:
        nums = [_to_int(val) for val in priority_matches]
        nums = [n for n in nums if 100 <= n <= 100_000_000]
        if nums:
            return max(nums)

    general_matches = GENERAL_AMOUNT_RE.findall(text)
    if general_matches:
        nums = [_to_int(val) for val in general_matches]
        nums = [n for n in nums if 100 <= n <= 100_000_000]
        if nums:
            return max(nums)

    return None


def _to_int(raw: str) -> int:
    try:
        return int(raw.replace(",", "").strip())
    except ValueError:
        return 0


def append_receipt_csv(
    csv_path: Path,
    entry: ReceiptEntry,
    category: str,
    saved_path: Path,
) -> bool:
    """영수증 정보를 엑셀에서 한글 깨짐 없이 열리는 UTF-8 BOM CSV에 추가합니다."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    file_exists = csv_path.exists() and csv_path.stat().st_size > 0

    # 동일 경로 중복 기록 방지
    saved_str = str(saved_path.resolve())
    if file_exists:
        try:
            with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
                for row in csv.reader(f):
                    if len(row) >= 6 and row[5] == saved_str:
                        return False
        except OSError:
            pass

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    amount_str = str(entry.amount) if entry.amount is not None else ""

    with csv_path.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(CSV_HEADERS)
        writer.writerow([now_str, entry.tx_date, amount_str, entry.label, category, saved_str])
    return True
