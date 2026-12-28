"""다운로드 폴더 실시간 자동 정리 비서 (규칙 1차 + 로컬 Ollama AI 2차 + OCR + 가계부 CSV)."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
import yaml
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from extractors import DOCUMENT_EXTENSIONS, extract_text
from ledger import append_receipt_csv, parse_receipt_info
from ocr import IMAGE_EXTENSIONS

HISTORY_FILENAME = "history.jsonl"
LOG_FILENAME = "organizer.log"
INVALID_WIN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
DATE_PREFIX_RE = re.compile(r"^\d{4}[-_]\d{2}[-_]\d{2}_")

# 파일명 끝의 군더더기 패턴 (- 복사본, - 복사본 (2), (1), - Copy 등)
CLUTTER_PATTERNS = [
    re.compile(r"(?:\s*[-_]\s*복사본(?:\s*\(\d+\))?)+$", re.IGNORECASE),
    re.compile(r"(?:\s*[-_]\s*사본(?:\s*\(\d+\))?)+$", re.IGNORECASE),
    re.compile(r"(?:\s*[-_]\s*copy(?:\s*\(\d+\))?)+$", re.IGNORECASE),
    re.compile(r"(?:\s*\(\d+\))+$"),
]


@dataclass
class ClassificationResult:
    category: str
    suggested_stem: str | None
    method: str  # "rule_ext" | "rule_keyword" | "ollama" | "unsorted"
    reason: str
    extracted_text: str = ""


def load_config(config_path: Path) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def resolve_path(raw: str) -> Path:
    return Path(raw).expanduser().resolve()


def log_message(message: str, log_path: Path | None = None) -> None:
    try:
        print(message, flush=True)
    except Exception:
        pass
    if log_path is not None:
        try:
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"[{ts}] {message}\n")
        except OSError:
            pass


def strip_filename_clutter(stem: str) -> str:
    """'- 복사본', '(1)', '- Copy' 같은 반복 군더더기를 깔끔하게 제거합니다."""
    cleaned = stem.strip()
    changed = True
    while changed:
        changed = False
        for pattern in CLUTTER_PATTERNS:
            new_val = pattern.sub("", cleaned).strip(" _-")
            if new_val and new_val != cleaned:
                cleaned = new_val
                changed = True
    return cleaned or stem


def sanitize_filename_stem(stem: str, max_len: int = 80, clean_clutter: bool = False) -> str:
    if clean_clutter:
        stem = strip_filename_clutter(stem)
    cleaned = INVALID_WIN_CHARS.sub("_", stem).strip(" .")
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned)
    return cleaned[:max_len].strip("_") or "파일"


def should_ignore(path: Path, cfg: dict[str, Any]) -> bool:
    if not path.is_file():
        return True
    name = path.name
    for prefix in cfg.get("ignore_prefixes", []):
        if name.startswith(prefix):
            return True
    ext = path.suffix.lower()
    if ext in {e.lower() for e in cfg.get("ignore_extensions", [])}:
        return True
    return False


def wait_until_settled(path: Path, settle_seconds: float) -> bool:
    """다운로드 중인 파일의 크기가 멈출 때까지 안전하게 대기합니다."""
    if settle_seconds <= 0:
        return path.exists()
    try:
        prev_size = path.stat().st_size
    except OSError:
        return False

    deadline = time.time() + max(settle_seconds * 4, 10.0)
    while time.time() < deadline:
        time.sleep(settle_seconds)
        if not path.exists():
            return False
        try:
            curr_size = path.stat().st_size
        except OSError:
            return False
        if curr_size == prev_size and curr_size >= 0:
            return True
        prev_size = curr_size
    return path.exists()


class HybridClassifier:
    def __init__(
        self,
        cfg: dict[str, Any],
        force_no_ai: bool = False,
        log_path: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.categories: list[dict[str, Any]] = cfg.get("categories", [])
        self.unsorted_folder: str = cfg.get("unsorted_folder", "확인필요")
        self.ollama_cfg: dict[str, Any] = cfg.get("ollama", {})
        self.ocr_cfg: dict[str, Any] = cfg.get("ocr", {})
        self.ai_enabled: bool = bool(self.ollama_cfg.get("enabled", False)) and not force_no_ai
        self.log_path = log_path
        self._ollama_checked = False
        self._ollama_available = False

    def check_ollama(self) -> bool:
        if not self.ai_enabled:
            return False
        if self._ollama_checked:
            return self._ollama_available
        self._ollama_checked = True
        base_url = self.ollama_cfg.get("url", "http://localhost:11434").rstrip("/")
        target_model = str(self.ollama_cfg.get("model", "qwen2.5:3b")).strip()
        try:
            resp = requests.get(f"{base_url}/api/tags", timeout=2)
            if resp.status_code != 200:
                self._ollama_available = False
                return False
            models = [m.get("name", "") for m in resp.json().get("models", [])]
            if not models:
                log_message(
                    "[안내] Ollama는 켜져 있지만 설치된 모델이 없습니다. (예: ollama pull qwen2.5:3b)",
                    self.log_path,
                )
                self._ollama_available = False
                return False
            if target_model not in models and f"{target_model}:latest" not in models:
                log_message(
                    f"[안내] 설정된 모델({target_model})이 없어 설치된 모델({models[0]})을 대신 사용합니다.",
                    self.log_path,
                )
                self.ollama_cfg["model"] = models[0]
            self._ollama_available = True
        except requests.RequestException:
            self._ollama_available = False
        return self._ollama_available

    def classify(self, path: Path) -> ClassificationResult:
        ext = path.suffix.lower()
        filename_lower = path.stem.lower()

        ocr_enabled = bool(self.ocr_cfg.get("enabled", False))
        ocr_images = ocr_enabled and bool(self.ocr_cfg.get("images", False))
        ocr_pdf = ocr_enabled and bool(self.ocr_cfg.get("scanned_pdf", False))
        ocr_pdf_pages = int(self.ocr_cfg.get("max_pdf_pages", 2))

        is_image = ext in IMAGE_EXTENSIONS
        is_doc = ext in DOCUMENT_EXTENSIONS

        # 1) 비-이미지 확장자 전용 규칙 (.exe, .zip 등)은 즉시 처리
        if not is_image:
            for cat in self.categories:
                exts = {e.lower() for e in cat.get("extensions", [])}
                if exts and ext in exts:
                    return ClassificationResult(
                        category=cat["name"],
                        suggested_stem=None,
                        method="rule_ext",
                        reason=f"확장자({ext}) 규칙 일치",
                    )

        # 2) 문서 또는 OCR 대상 이미지에서 텍스트 추출
        text = ""
        if is_doc or (is_image and ocr_images):
            text = extract_text(
                path,
                ocr_scanned_pdf_enabled=ocr_pdf,
                ocr_images_enabled=ocr_images,
                ocr_pdf_pages=ocr_pdf_pages,
            )
        text_lower = text.lower()

        # 3) 키워드 점수 계산 (파일명 가중치 2, 본문/OCR 가중치 1)
        best_cat: str | None = None
        best_score = 0
        matched_words: list[str] = []

        for cat in self.categories:
            keywords = cat.get("keywords", [])
            if not keywords:
                continue
            score = 0
            hits: list[str] = []
            for kw in keywords:
                kw_l = kw.lower()
                if kw_l in filename_lower:
                    score += 2
                    hits.append(f"파일명:{kw}")
                elif kw_l in text_lower:
                    score += 1
                    hits.append(f"본문:{kw}")
            if score > best_score:
                best_score = score
                best_cat = cat["name"]
                matched_words = hits

        if best_cat and best_score >= 1:
            return ClassificationResult(
                category=best_cat,
                suggested_stem=None,
                method="rule_keyword",
                reason=f"키워드 일치 ({', '.join(matched_words[:3])})",
                extracted_text=text,
            )

        # 4) 일반 이미지(영수증/문서 키워드 없음)는 이미지 폴더로 이동
        if is_image:
            for cat in self.categories:
                exts = {e.lower() for e in cat.get("extensions", [])}
                if exts and ext in exts:
                    return ClassificationResult(
                        category=cat["name"],
                        suggested_stem=None,
                        method="rule_ext",
                        reason=f"확장자({ext}) 규칙 일치",
                        extracted_text=text,
                    )

        # 5) 2차: 규칙에 안 걸린 문서만 로컬 Ollama AI로 분류
        if is_doc and self.check_ollama():
            ai_res = self._classify_with_ollama(path, text)
            if ai_res is not None:
                return ai_res

        # 6) 분류 불가 시 안전한 미분류 폴더로
        return ClassificationResult(
            category=self.unsorted_folder,
            suggested_stem=None,
            method="unsorted",
            reason="규칙 미일치 (확인필요)",
            extracted_text=text,
        )

    def _classify_with_ollama(self, path: Path, text: str) -> ClassificationResult | None:
        base_url = self.ollama_cfg.get("url", "http://localhost:11434").rstrip("/")
        model = self.ollama_cfg.get("model", "qwen2.5:3b")
        timeout = int(self.ollama_cfg.get("timeout_seconds", 60))
        suggest_name = bool(self.ollama_cfg.get("suggest_filename", True))
        min_confidence = float(self.ollama_cfg.get("min_confidence", 0.7))

        doc_categories = [
            f"- {c['name']}: {c.get('description', '')}"
            for c in self.categories
            if not c.get("extensions")
        ]
        allowed_names = {c["name"] for c in self.categories if not c.get("extensions")}
        allowed_names.add(self.unsorted_folder)

        snippet = text[:1200] if text else "(본문 추출 불가 - 스캔 PDF이거나 이미지 문서일 수 있음)"
        prompt = (
            "너는 신중한 한국어 파일 자동 정리 비서다. 아래 파일명과 본문을 보고 가장 정확한 카테고리 1개를 골라 JSON으로만 답해라.\n"
            "중요 규칙:\n"
            "1. 카테고리 설명과 실제로 정확히 일치할 때만 해당 카테고리를 골라라.\n"
            f"2. 억지로 끼워 맞추지 말고, 애매하거나 맞는 카테고리가 없으면 반드시 '{self.unsorted_folder}'를 선택해라.\n"
            "3. 본문에서 근거를 찾을 수 없으면 추측하지 말고 confidence를 0.5 이하로 낮춰라.\n\n"
            "선택 가능한 카테고리 목록:\n"
            + "\n".join(doc_categories)
            + f"\n- {self.unsorted_folder}: 위 카테고리에 정확히 해당하지 않거나 애매한 경우\n\n"
            f"원래 파일명: {path.name}\n"
            f"본문 일부:\n{snippet}\n\n"
            "반드시 아래 JSON 형식으로만 응답해라:\n"
            '{"category": "카테고리명", "confidence": 0.0, "suggested_name": "확장자 제외한 깔끔한 한국어 파일명(20자 이내, 공백은 _)", "reason": "본문 근거 한 줄 요약"}'
        )

        try:
            resp = requests.post(
                f"{base_url}/api/generate",
                json={
                    "model": model,
                    "prompt": prompt,
                    "format": "json",
                    "stream": False,
                    "options": {"temperature": 0.1},
                },
                timeout=timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
            data = json.loads(payload.get("response", "{}"))
        except Exception as exc:
            log_message(f"[경고] Ollama 호출 실패 ({exc}) -> 확인필요로 이동", self.log_path)
            return None

        category = str(data.get("category", "")).strip()
        try:
            confidence = float(data.get("confidence", 0.8))
        except (TypeError, ValueError):
            confidence = 0.0

        if category not in allowed_names or confidence < min_confidence:
            category = self.unsorted_folder

        suggested_stem: str | None = None
        if suggest_name and category != self.unsorted_folder:
            raw_name = str(data.get("suggested_name", "")).strip()
            if raw_name:
                raw_name = Path(raw_name).stem if "." in raw_name else raw_name
                suggested_stem = sanitize_filename_stem(raw_name, max_len=40, clean_clutter=True)

        reason = str(data.get("reason", "로컬 AI 분류")).strip() or "로컬 AI 분류"
        return ClassificationResult(
            category=category,
            suggested_stem=suggested_stem,
            method="ollama",
            reason=f"Ollama({model}, 확신도 {confidence:.2f}): {reason}",
            extracted_text=text,
        )


def build_destination(
    src: Path,
    target_root: Path,
    result: ClassificationResult,
    rename_with_date: bool,
    clean_clutter: bool = True,
) -> Path:
    dest_dir = target_root / Path(result.category)
    stem = result.suggested_stem if result.suggested_stem else src.stem
    stem = sanitize_filename_stem(stem, clean_clutter=clean_clutter)

    if rename_with_date and not DATE_PREFIX_RE.match(stem):
        mtime = datetime.fromtimestamp(src.stat().st_mtime).strftime("%Y-%m-%d")
        stem = f"{mtime}_{stem}"

    candidate = dest_dir / f"{stem}{src.suffix.lower()}"
    counter = 2
    while candidate.exists():
        candidate = dest_dir / f"{stem}_{counter}{src.suffix.lower()}"
        counter += 1
    return candidate


def append_history(history_path: Path, entry: dict[str, Any]) -> None:
    with history_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def process_file(
    src: Path,
    cfg: dict[str, Any],
    classifier: HybridClassifier,
    history_path: Path,
    batch_id: str,
    dry_run: bool = False,
    wait_settle: bool = False,
    log_path: Path | None = None,
) -> dict[str, Any] | None:
    if should_ignore(src, cfg):
        return None

    target_root = resolve_path(cfg["target_root"])
    try:
        src.resolve().relative_to(target_root)
        return None
    except ValueError:
        pass

    if wait_settle:
        if not wait_until_settled(src, float(cfg.get("settle_seconds", 2.5))):
            return None

    if not src.exists():
        return None

    result = classifier.classify(src)
    dst = build_destination(
        src=src,
        target_root=target_root,
        result=result,
        rename_with_date=bool(cfg.get("rename_with_date", True)),
        clean_clutter=bool(cfg.get("clean_filename_clutter", True)),
    )

    rel_dst = dst.relative_to(target_root)
    tag = "[미리보기]" if dry_run else "[이동완료]"
    log_message(f"{tag} {src.name}  -->  {rel_dst}  ({result.method}: {result.reason})", log_path)

    record = {
        "batch_id": batch_id,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "src": str(src.resolve()),
        "dst": str(dst.resolve()),
        "method": result.method,
        "reason": result.reason,
    }

    if not dry_run:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        append_history(history_path, record)

        # 영수증·명세서 가계부 CSV 자동 기록
        ledger_cfg = cfg.get("receipt_ledger", {})
        ledger_cats = set(ledger_cfg.get("categories", ["일상/금융_영수증"]))
        if ledger_cfg.get("enabled", False) and result.category in ledger_cats:
            csv_name = ledger_cfg.get("csv_filename", "가계부_영수증.csv")
            csv_path = target_root / csv_name
            entry = parse_receipt_info(result.extracted_text, dst)
            if append_receipt_csv(csv_path, entry, result.category, dst):
                amt_msg = f"{entry.amount:,}원" if entry.amount is not None else "금액 미감지"
                log_message(
                    f"[가계부기록] {csv_name} 추가 ({entry.tx_date} / {amt_msg} / {entry.label})",
                    log_path,
                )

    return record


def run_once(
    cfg: dict[str, Any],
    classifier: HybridClassifier,
    history_path: Path,
    dry_run: bool,
    log_path: Path | None = None,
) -> int:
    watch_dir = resolve_path(cfg["watch_dir"])
    if not watch_dir.exists():
        log_message(f"감시 폴더를 찾을 수 없습니다: {watch_dir}", log_path)
        return 1

    batch_id = uuid.uuid4().hex[:8]
    files = sorted(p for p in watch_dir.iterdir() if p.is_file())
    count = 0
    for file_path in files:
        rec = process_file(
            src=file_path,
            cfg=cfg,
            classifier=classifier,
            history_path=history_path,
            batch_id=batch_id,
            dry_run=dry_run,
            wait_settle=False,
            log_path=log_path,
        )
        if rec:
            count += 1

    mode_label = "미리보기(실제 이동 안 함)" if dry_run else "정리 완료"
    log_message(f"\n총 {count}개 파일 {mode_label}.", log_path)
    return 0


class DownloadEventHandler(FileSystemEventHandler):
    def __init__(
        self,
        cfg: dict[str, Any],
        classifier: HybridClassifier,
        history_path: Path,
        dry_run: bool,
        log_path: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.classifier = classifier
        self.history_path = history_path
        self.dry_run = dry_run
        self.log_path = log_path
        self.paused = False

    def on_created(self, event) -> None:  # type: ignore[override]
        if not self.paused and not event.is_directory:
            self._handle(Path(event.src_path))

    def on_moved(self, event) -> None:  # type: ignore[override]
        if not self.paused and not event.is_directory:
            self._handle(Path(event.dest_path))

    def _handle(self, path: Path) -> None:
        batch_id = f"watch-{datetime.now().strftime('%H%M%S')}"
        process_file(
            src=path,
            cfg=self.cfg,
            classifier=self.classifier,
            history_path=self.history_path,
            batch_id=batch_id,
            dry_run=self.dry_run,
            wait_settle=True,
            log_path=self.log_path,
        )


def run_watch(
    cfg: dict[str, Any],
    classifier: HybridClassifier,
    history_path: Path,
    dry_run: bool,
    log_path: Path | None = None,
) -> int:
    watch_dir = resolve_path(cfg["watch_dir"])
    watch_dir.mkdir(parents=True, exist_ok=True)

    ai_status = (
        f"연결됨 ({cfg['ollama'].get('model', 'qwen2.5:3b')})"
        if classifier.check_ollama()
        else "미연결 (규칙 기반 모드로 동작)"
    )
    ocr_status = "켜짐" if cfg.get("ocr", {}).get("enabled", False) else "꺼짐"
    ledger_status = "켜짐" if cfg.get("receipt_ledger", {}).get("enabled", False) else "꺼짐"

    log_message("==============================================", log_path)
    log_message("  다운로드 폴더 실시간 자동 정리 비서 실행 중", log_path)
    log_message(f"  - 감시 폴더 : {watch_dir}", log_path)
    log_message(f"  - 정리 폴더 : {resolve_path(cfg['target_root'])}", log_path)
    log_message(f"  - 로컬 AI  : {ai_status}", log_path)
    log_message(f"  - 로컬 OCR : {ocr_status} | 가계부 CSV: {ledger_status}", log_path)
    log_message("  - 종료하려면 Ctrl+C 를 누르세요.", log_path)
    log_message("==============================================\n", log_path)

    handler = DownloadEventHandler(cfg, classifier, history_path, dry_run, log_path=log_path)
    observer = Observer()
    observer.schedule(handler, str(watch_dir), recursive=False)
    observer.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log_message("\n자동 정리 비서를 종료합니다.", log_path)
        observer.stop()
    observer.join()
    return 0


def run_undo(history_path: Path, undo_all: bool = False, log_path: Path | None = None) -> int:
    if not history_path.exists():
        log_message("되돌릴 이동 기록이 없습니다.", log_path)
        return 0

    lines = [ln for ln in history_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        log_message("되돌릴 이동 기록이 없습니다.", log_path)
        return 0

    entries = [json.loads(ln) for ln in lines]
    if undo_all:
        to_undo = list(reversed(entries))
        remaining: list[dict[str, Any]] = []
    else:
        last_batch = entries[-1]["batch_id"]
        to_undo = [e for e in reversed(entries) if e["batch_id"] == last_batch]
        remaining = [e for e in entries if e["batch_id"] != last_batch]

    restored = 0
    for entry in to_undo:
        src = Path(entry["src"])
        dst = Path(entry["dst"])
        if dst.exists():
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst), str(src))
            log_message(f"[복구완료] {dst.name}  -->  {src}", log_path)
            restored += 1
        else:
            log_message(f"[건너뜀] 파일이 이미 이동되었거나 삭제됨: {dst}", log_path)

    with history_path.open("w", encoding="utf-8") as f:
        for entry in remaining:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    log_message(f"\n총 {restored}개 파일을 원래 위치로 되돌렸습니다.", log_path)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="다운로드 폴더 하이브리드 자동 정리 비서")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).parent / "config.yaml",
        help="설정 파일 경로 (기본: config.yaml)",
    )
    parser.add_argument("--once", action="store_true", help="현재 폴더의 파일만 1회 정리 후 종료")
    parser.add_argument("--watch", action="store_true", help="실시간 감시 모드 (기본값)")
    parser.add_argument("--dry-run", action="store_true", help="실제로 옮기지 않고 결과만 미리보기")
    parser.add_argument("--no-ai", action="store_true", help="Ollama 로컬 AI를 끄고 규칙 기반으로만 실행")
    parser.add_argument("--undo", action="store_true", help="가장 최근 정리 1회 되돌리기")
    parser.add_argument("--undo-all", action="store_true", help="기록된 모든 이동 되돌리기")

    args = parser.parse_args()
    history_path = args.config.parent / HISTORY_FILENAME
    log_path = args.config.parent / LOG_FILENAME

    if args.undo or args.undo_all:
        return run_undo(history_path, undo_all=args.undo_all, log_path=log_path)

    cfg = load_config(args.config)
    classifier = HybridClassifier(cfg, force_no_ai=args.no_ai, log_path=log_path)

    if args.once:
        return run_once(cfg, classifier, history_path, dry_run=args.dry_run, log_path=log_path)
    return run_watch(cfg, classifier, history_path, dry_run=args.dry_run, log_path=log_path)


if __name__ == "__main__":
    sys.exit(main())
