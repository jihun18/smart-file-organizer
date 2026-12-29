"""다운로드 폴더 실시간 자동 정리 비서 (규칙 1차 + 로컬 Ollama AI 2차 + OCR + 가계부 CSV)."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
import yaml
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from extractors import DOCUMENT_EXTENSIONS, extract_text
from ledger import append_receipt_csv, parse_receipt_info, remove_receipt_csv_entry
from ocr import IMAGE_EXTENSIONS

import contextlib
import os
from collections.abc import Callable, Iterator

HISTORY_FILENAME = "history.jsonl"
LOG_FILENAME = "organizer.log"
LOCK_FILENAME = ".organizer.lock"
UNDO_IGNORE_FILENAME = ".undo_ignore.json"
UNDO_SUPPRESS_TTL_SECONDS = 86400.0  # 24시간 (동일 파일 mtime_ns+size 기준 유지)

INVALID_WIN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
DATE_PREFIX_RE = re.compile(r"^\d{4}[-_]\d{2}[-_]\d{2}_")

# 같은 프로세스 스레드 직렬화 + 별도 프로세스 간 파일 잠금(.organizer.lock)
OPERATION_LOCK = threading.RLock()
_THREAD_LOCK_STATE = threading.local()


@contextlib.contextmanager
def _acquire_state_lock(history_path: Path, timeout: float = 30.0) -> Iterator[None]:
    """같은 프로세스 스레드 및 별도 프로세스(트레이 vs .bat Undo) 간 이력·이동을 직렬화합니다."""
    with OPERATION_LOCK:
        depths: dict[str, int] = getattr(_THREAD_LOCK_STATE, "depths", None)
        if depths is None:
            depths = {}
            _THREAD_LOCK_STATE.depths = depths

        lock_path = (history_path.parent / LOCK_FILENAME).resolve()
        lock_key = str(lock_path)
        if depths.get(lock_key, 0) > 0:
            depths[lock_key] += 1
            try:
                yield
            finally:
                depths[lock_key] -= 1
            return

        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = lock_path.open("a+b")
        locked = False
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)

            deadline = time.monotonic() + timeout
            if os.name == "nt":
                import msvcrt

                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"잠금 파일 획득 시간 초과: {lock_path}")
                        time.sleep(0.05)
            else:
                import fcntl

                while True:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"잠금 파일 획득 시간 초과: {lock_path}")
                        time.sleep(0.05)

            depths[lock_key] = 1
            try:
                yield
            finally:
                depths[lock_key] = 0
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            fh.close()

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
    method: str  # "rule_ext" | "rule_keyword" | "embedding_recommend" | "embedding_deferred" | "embedding" | "ollama" | "unsorted"
    reason: str
    extracted_text: str = ""
    recommended_category: str | None = None
    embedding_top_category: str | None = None
    embedding_score: float | None = None
    embedding_margin: float | None = None


def _is_local_ollama_url(url: str) -> bool:
    """로컬 호스트(127.0.0.1 / localhost / ::1) 주소인지 검증합니다."""
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b):
        fa = float(a)
        fb = float(b)
        dot += fa * fb
        norm_a += fa * fa
        norm_b += fb * fb
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def load_config(config_path: Path) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def resolve_path(raw: str) -> Path:
    return Path(raw).expanduser().resolve()


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(str(tmp_path), str(path))
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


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


def _undo_ignore_path(history_path: Path) -> Path:
    return history_path.parent / UNDO_IGNORE_FILENAME


def mark_undo_suppressed(
    history_path: Path,
    target_path: Path,
    fingerprint_source: Path | None = None,
    ttl: float = UNDO_SUPPRESS_TTL_SECONDS,
) -> None:
    """복구된 파일의 (mtime_ns, size) 지문을 기록해 별도 프로세스 감시기에서도 재정리를 차단합니다."""
    ignore_file = _undo_ignore_path(history_path)
    now = time.time()
    data: dict[str, Any] = {}
    if ignore_file.exists():
        try:
            raw = json.loads(ignore_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict) and float(v.get("expires_at", 0.0)) > now:
                        data[k] = v
        except Exception:
            data = {}

    fp_path = fingerprint_source if fingerprint_source is not None else target_path
    mtime_ns: int | None = None
    size: int | None = None
    try:
        st = fp_path.stat()
        mtime_ns = st.st_mtime_ns
        size = st.st_size
    except OSError:
        pass

    data[str(target_path.resolve())] = {
        "mtime_ns": mtime_ns,
        "size": size,
        "expires_at": now + ttl,
        "grace_until": now + 10.0,
    }
    try:
        _atomic_write_text(ignore_file, json.dumps(data, ensure_ascii=False))
    except OSError:
        pass


def is_undo_suppressed(history_path: Path, path: Path) -> bool:
    """별도 프로세스 Undo로 복구된 동일 파일(지문 일치)이면 감시 이벤트가 지연되어도 억제합니다."""
    ignore_file = _undo_ignore_path(history_path)
    if not ignore_file.exists():
        return False
    now = time.time()
    try:
        raw = json.loads(ignore_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return False
        info = raw.get(str(path.resolve()))
        if not isinstance(info, dict):
            return False
        if float(info.get("expires_at", 0.0)) <= now:
            return False
        # 이동 직후 짧은 유예 구간
        if float(info.get("grace_until", 0.0)) > now:
            return True
        # 파일이 복구된 원본과 동일한 (mtime_ns, size)이면 15초 이상 지연되어도 계속 억제
        if path.exists():
            st = path.stat()
            if info.get("mtime_ns") == st.st_mtime_ns and info.get("size") == st.st_size:
                return True
        return False
    except Exception:
        return False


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


def _is_file_readable(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            f.read(1)
        return True
    except OSError:
        return False


def wait_until_settled(path: Path, settle_seconds: float) -> bool:
    """다운로드 중인 파일 크기가 2회 연속 안정화되고 읽기 가능할 때만 True를 반환합니다."""
    if settle_seconds <= 0:
        return path.exists() and _is_file_readable(path)
    try:
        prev_size = path.stat().st_size
    except OSError:
        return False

    step = max(settle_seconds / 2.0, 0.25)
    deadline = time.time() + max(settle_seconds * 5.0, 15.0)
    stable_hits = 0

    while time.time() < deadline:
        time.sleep(step)
        if not path.exists():
            return False
        try:
            curr_size = path.stat().st_size
        except OSError:
            return False

        if curr_size == prev_size and curr_size >= 0 and _is_file_readable(path):
            stable_hits += 1
            if stable_hits >= 2:
                return True
        else:
            stable_hits = 0
            prev_size = curr_size

    # 제한 시간 동안 계속 크기가 변하면 아직 다운로드 중으로 간주하고 건너뜀
    return False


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
        self.embedding_cfg: dict[str, Any] = cfg.get("embedding", {})
        self.ocr_cfg: dict[str, Any] = cfg.get("ocr", {})
        self.ai_enabled: bool = bool(self.ollama_cfg.get("enabled", False)) and not force_no_ai
        self.embedding_enabled: bool = (
            bool(self.embedding_cfg.get("enabled", False)) and not force_no_ai
        )
        self.log_path = log_path
        self._ollama_checked = False
        self._ollama_available = False
        self._embedding_checked = False
        self._embedding_available = False
        self._category_embeddings: list[tuple[str, list[float]]] | None = None
        self.embed_latencies_ms: list[float] = []
        # 로컬 전용 호출용 세션: 환경 프록시(HTTP_PROXY 등)와 .netrc를 무시
        self._local_session = requests.Session()
        self._local_session.trust_env = False

    def _log(self, msg: str) -> None:
        log_message(msg, self.log_path)

    def _is_endpoint_allowed(self, section_cfg: dict[str, Any], label: str) -> tuple[bool, str]:
        base_url = str(section_cfg.get("url", "http://127.0.0.1:11434")).strip().rstrip("/")
        local_only = bool(section_cfg.get("local_only", True))
        if local_only and not _is_local_ollama_url(base_url):
            self._log(
                f"[보안차단] {label} 로컬 전용 모드(local_only=true)에서 외부 주소 호출을 차단했습니다: {base_url}"
            )
            return False, base_url
        return True, base_url

    def _http_request(
        self,
        method: str,
        url: str,
        section_cfg: dict[str, Any],
        label: str,
        **kwargs: Any,
    ) -> requests.Response:
        local_only = bool(section_cfg.get("local_only", True))
        if local_only:
            if not _is_local_ollama_url(url):
                self._log(
                    f"[보안차단] {label} 로컬 전용 모드(local_only=true)에서 외부 주소 호출을 차단했습니다: {url}"
                )
                raise requests.RequestException(f"Blocked non-local URL: {url}")
            kwargs["allow_redirects"] = False
            resp = self._local_session.request(method, url, **kwargs)
            if 300 <= resp.status_code < 400:
                self._log(
                    f"[보안차단] {label} 로컬 전용 모드에서 HTTP 리다이렉트({resp.status_code})를 차단했습니다."
                )
                raise requests.RequestException(
                    f"Blocked HTTP redirect ({resp.status_code}) in local_only mode"
                )
            return resp
        return requests.request(method, url, **kwargs)

    def _check_local_model(self, section_cfg: dict[str, Any], default_model: str, label: str) -> bool:
        allowed, base_url = self._is_endpoint_allowed(section_cfg, label)
        if not allowed:
            return False
        target_model = str(section_cfg.get("model", default_model)).strip()
        if not target_model:
            return False
        try:
            resp = self._http_request("GET", f"{base_url}/api/tags", section_cfg, label, timeout=2)
            if resp.status_code != 200:
                return False
            models = [str(m.get("name", "")).strip() for m in resp.json().get("models", [])]
            if not models:
                self._log(
                    f"[안내] Ollama는 켜져 있지만 승인된 로컬 모델({target_model})이 설치되어 있지 않아 확인필요로 보류합니다."
                )
                return False
            accepted = {target_model}
            if ":" not in target_model:
                accepted.add(f"{target_model}:latest")
            if not any(m in accepted for m in models):
                self._log(
                    f"[안내] 승인된 로컬 모델({target_model})이 설치되어 있지 않아 다른 모델로 대체하지 않고 확인필요로 보류합니다."
                )
                return False
            return True
        except requests.RequestException:
            return False

    def check_ollama(self) -> bool:
        if not self.ai_enabled:
            return False
        if self._ollama_checked:
            return self._ollama_available
        self._ollama_checked = True
        self._ollama_available = self._check_local_model(
            self.ollama_cfg, "qwen2.5:3b", "Ollama LLM"
        )
        return self._ollama_available

    def check_embedding(self) -> bool:
        if not self.embedding_enabled:
            return False
        if self._embedding_checked:
            return self._embedding_available
        self._embedding_checked = True
        self._embedding_available = self._check_local_model(
            self.embedding_cfg, "qwen3-embedding:0.6b", "Ollama 임베딩"
        )
        return self._embedding_available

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
                logger=self._log,
            )
        text_lower = text.lower()
        non_empty_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        title_lower = " ".join(non_empty_lines[:2])[:160].lower()
        lead_lower = text_lower[:350]
        header_space = f"{filename_lower.replace('_', ' ')} {title_lower}"
        full_space = f"{filename_lower} {text_lower}"
        has_krw_amount = bool(re.search(r"\d{1,3}(?:,\d{3})+\s*원|\d{3,}\s*원", full_space))

        # 3) 문서 역할·위치 가중치 기반 키워드 점수 계산
        #    - role_signals(문서 역할 단서): 파일명/제목 +4, 도입부 +3, 본문 +2
        #    - combo_signals(복합 단서):    모든 조건 그룹(+선택적 금액)이 함께 일치할 때만 가산
        #    - keywords(일반 키워드):       파일명/제목 +3, 도입부 +2, 본문 +1
        #    - weak_keywords(약한 단서):    다른 주 단서가 1개 이상 일치할 때만 +1
        scored: list[tuple[int, str, list[str], int, dict[str, Any]]] = []
        for cat in self.categories:
            role_signals = cat.get("role_signals", [])
            combo_signals = cat.get("combo_signals", [])
            keywords = cat.get("keywords", [])
            weak_keywords = cat.get("weak_keywords", [])
            if not role_signals and not combo_signals and not keywords:
                continue

            score = 0
            role_hit_count = 0
            primary_hit_count = 0
            hits: list[str] = []
            seen_terms: set[str] = set()

            for combo in combo_signals:
                if not isinstance(combo, dict):
                    continue
                groups = combo.get("require_all_groups", [])
                if not groups:
                    continue
                if bool(combo.get("require_amount", False)) and not has_krw_amount:
                    continue
                excl_any = [str(t).lower() for t in combo.get("exclude_if_any", []) if str(t).strip()]
                if any(t in full_space for t in excl_any):
                    continue
                excl_hdr = [
                    str(t).lower() for t in combo.get("exclude_if_header_has", []) if str(t).strip()
                ]
                if any(t in header_space for t in excl_hdr):
                    continue
                matched_groups: list[str] = []
                all_matched = True
                for grp in groups:
                    hit_term = next(
                        (str(t) for t in grp if str(t).lower() and str(t).lower() in full_space),
                        None,
                    )
                    if hit_term is None:
                        all_matched = False
                        break
                    matched_groups.append(hit_term)
                if all_matched:
                    combo_score = int(combo.get("score", 4))
                    score += combo_score
                    role_hit_count += 1
                    primary_hit_count += 1
                    label = str(combo.get("label", "+".join(matched_groups)))
                    hits.append(f"조합역할:{label}({'+'.join(matched_groups[:2])})")

            for kw in role_signals:
                kw_l = str(kw).lower()
                if not kw_l or kw_l in seen_terms:
                    continue
                if kw_l in filename_lower:
                    score += 4
                    role_hit_count += 1
                    primary_hit_count += 1
                    seen_terms.add(kw_l)
                    hits.append(f"파일명역할:{kw}")
                elif kw_l in title_lower:
                    score += 4
                    role_hit_count += 1
                    primary_hit_count += 1
                    seen_terms.add(kw_l)
                    hits.append(f"제목역할:{kw}")
                elif kw_l in lead_lower:
                    score += 3
                    role_hit_count += 1
                    primary_hit_count += 1
                    seen_terms.add(kw_l)
                    hits.append(f"도입역할:{kw}")
                elif kw_l in text_lower:
                    score += 2
                    role_hit_count += 1
                    primary_hit_count += 1
                    seen_terms.add(kw_l)
                    hits.append(f"본문역할:{kw}")

            for kw in keywords:
                kw_l = str(kw).lower()
                if not kw_l or kw_l in seen_terms:
                    continue
                if kw_l in filename_lower:
                    score += 3
                    primary_hit_count += 1
                    seen_terms.add(kw_l)
                    hits.append(f"파일명:{kw}")
                elif kw_l in title_lower:
                    score += 3
                    primary_hit_count += 1
                    seen_terms.add(kw_l)
                    hits.append(f"제목:{kw}")
                elif kw_l in lead_lower:
                    score += 2
                    primary_hit_count += 1
                    seen_terms.add(kw_l)
                    hits.append(f"도입:{kw}")
                elif kw_l in text_lower:
                    score += 1
                    primary_hit_count += 1
                    seen_terms.add(kw_l)
                    hits.append(f"본문:{kw}")

            if primary_hit_count > 0:
                for kw in weak_keywords:
                    kw_l = str(kw).lower()
                    if not kw_l or kw_l in seen_terms:
                        continue
                    if kw_l in filename_lower or kw_l in text_lower:
                        score += 1
                        seen_terms.add(kw_l)
                        hits.append(f"보조:{kw}")

            if score > 0:
                scored.append((score, cat["name"], hits, role_hit_count, cat))

        tie_reason = ""
        if scored:
            scored.sort(key=lambda x: x[0], reverse=True)
            top_score = scored[0][0]
            top_matches = [item for item in scored if item[0] == top_score]
            if len(top_matches) == 1:
                _, best_cat, matched_words, role_hits, best_cat_cfg = top_matches[0]
                defer_terms = [str(t).lower() for t in best_cat_cfg.get("defer_if_title_has", [])]
                matched_defer = next((t for t in defer_terms if t and t in header_space), None)
                if matched_defer and role_hits == 0:
                    tie_reason = f"문서 역할 보류({best_cat} 후보이나 '{matched_defer}' 안내/체크리스트) - 확인필요"
                else:
                    return ClassificationResult(
                        category=best_cat,
                        suggested_stem=None,
                        method="rule_keyword",
                        reason=f"키워드 일치 ({', '.join(matched_words[:3])})",
                        extracted_text=text,
                    )
            else:
                # 동점이면 임의로 첫 카테고리를 고르지 않고 AI 또는 확인필요로 넘김
                tied_names = ", ".join(m[1] for m in top_matches[:3])
                tie_reason = f"키워드 동점({tied_names}) - 확인필요"

        # 4) 일반 이미지(영수증/문서 키워드 없음)는 이미지 폴더로 이동
        if is_image and not tie_reason:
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

        # 5-a) 2차(경량): 규칙에 안 걸리거나 동점인 문서에 로컬 임베딩 추천/분류
        if is_doc and self.embedding_enabled:
            if self.check_embedding():
                emb_res = self._classify_with_embedding(path, text)
                if emb_res is not None:
                    return emb_res
            # 추천 전용 모드에서는 임베딩 모델 누락·실패 시 생성형 모델로 넘어가지 않고 확인필요에서 종료
            if bool(self.embedding_cfg.get("recommend_only", True)):
                return ClassificationResult(
                    category=self.unsorted_folder,
                    suggested_stem=None,
                    method="unsorted",
                    reason=tie_reason or "임베딩 추천 불가 (확인필요 보류)",
                    extracted_text=text,
                )

        # 5-b) 2차(생성형): 규칙에 안 걸리거나 동점인 문서만 로컬 Ollama AI로 분류
        if is_doc and self.check_ollama():
            ai_res = self._classify_with_ollama(path, text)
            if ai_res is not None:
                return ai_res

        # 6) 분류 불가 시 안전한 미분류 폴더로
        return ClassificationResult(
            category=self.unsorted_folder,
            suggested_stem=None,
            method="unsorted",
            reason=tie_reason or "규칙 미일치 (확인필요)",
            extracted_text=text,
        )

    def _embed_texts(self, texts: list[str]) -> list[list[float]] | None:
        allowed, base_url = self._is_endpoint_allowed(self.embedding_cfg, "Ollama 임베딩")
        if not allowed:
            return None
        model = str(self.embedding_cfg.get("model", "qwen3-embedding:0.6b")).strip()
        timeout = int(self.embedding_cfg.get("timeout_seconds", 30))
        t0 = time.perf_counter()
        try:
            resp = self._http_request(
                "POST",
                f"{base_url}/api/embed",
                self.embedding_cfg,
                "Ollama 임베딩",
                json={"model": model, "input": texts},
                timeout=timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise ValueError("Ollama /api/embed 응답이 JSON 객체가 아닙니다.")
            embeddings = payload.get("embeddings")
            if not isinstance(embeddings, list) or len(embeddings) != len(texts):
                raise ValueError("임베딩 벡터 개수가 입력과 일치하지 않습니다.")
            self.embed_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            return embeddings
        except Exception as exc:
            self._log(f"[경고] Ollama 임베딩 호출 실패 ({exc}) -> 확인필요로 보류")
            return None

    def _ensure_category_embeddings(self) -> list[tuple[str, list[list[float]]]] | None:
        if self._category_embeddings is not None:
            return self._category_embeddings
        doc_cats = [c for c in self.categories if not c.get("extensions")]
        if not doc_cats:
            return None
        proto_texts: list[str] = []
        cat_slices: list[tuple[str, int, int]] = []
        for cat in doc_cats:
            name = str(cat["name"])
            desc = str(cat.get("description", "")).strip()
            examples = [str(e).strip() for e in cat.get("examples", []) if str(e).strip()]
            start = len(proto_texts)
            if examples:
                for ex in examples:
                    proto_texts.append(f"폴더: {name}\n대표 문서: {ex}")
            if desc or not examples:
                proto_texts.append(f"폴더: {name}\n설명: {desc}" if desc else f"폴더: {name}")
            cat_slices.append((name, start, len(proto_texts)))

        vectors = self._embed_texts(proto_texts)
        if vectors is None:
            return None
        self._category_embeddings = [
            (name, vectors[start:end]) for name, start, end in cat_slices
        ]
        return self._category_embeddings

    def _classify_with_embedding(self, path: Path, text: str) -> ClassificationResult | None:
        prototypes = self._ensure_category_embeddings()
        if not prototypes:
            return None
        snippet = text[:1200].strip() if text else ""
        doc_input = f"파일명: {path.stem}\n내용: {snippet}" if snippet else f"파일명: {path.stem}"
        doc_vecs = self._embed_texts([doc_input])
        if not doc_vecs:
            return None
        doc_vec = doc_vecs[0]

        # 카테고리별 다중 대표 예문 중 최고 유사도(max-pool)를 해당 카테고리 점수로 사용
        scores = [
            (max(_cosine_similarity(doc_vec, pv) for pv in proto_vecs), cat_name)
            for cat_name, proto_vecs in prototypes
            if proto_vecs
        ]
        if not scores:
            return None
        scores.sort(key=lambda x: x[0], reverse=True)
        best_score, best_cat = scores[0]
        second_score = scores[1][0] if len(scores) > 1 else 0.0
        margin = best_score - second_score

        min_score = float(self.embedding_cfg.get("min_score", 0.55))
        min_margin = float(self.embedding_cfg.get("min_margin", 0.05))
        recommend_only = bool(self.embedding_cfg.get("recommend_only", True))
        model = str(self.embedding_cfg.get("model", "qwen3-embedding:0.6b")).strip()

        if best_score < min_score or margin < min_margin:
            return ClassificationResult(
                category=self.unsorted_folder,
                suggested_stem=None,
                method="embedding_deferred",
                reason=(
                    f"임베딩 보류({model}, 최고 {best_cat} {best_score:.2f}, "
                    f"차이 +{margin:.2f} < 기준 {min_score:.2f}/+{min_margin:.2f})"
                ),
                extracted_text=text,
                recommended_category=None,
                embedding_top_category=best_cat,
                embedding_score=float(best_score),
                embedding_margin=float(margin),
            )

        if recommend_only:
            return ClassificationResult(
                category=self.unsorted_folder,
                suggested_stem=None,
                method="embedding_recommend",
                reason=(
                    f"[임베딩추천] 추천: {best_cat} "
                    f"({model}, 유사도 {best_score:.2f}, 차이 +{margin:.2f}) — 추천 폴더로 이동하지 않고 {self.unsorted_folder}로 보류"
                ),
                extracted_text=text,
                recommended_category=best_cat,
                embedding_top_category=best_cat,
                embedding_score=float(best_score),
                embedding_margin=float(margin),
            )

        return ClassificationResult(
            category=best_cat,
            suggested_stem=None,
            method="embedding",
            reason=f"임베딩({model}, 유사도 {best_score:.2f}, 차이 +{margin:.2f})",
            extracted_text=text,
            recommended_category=best_cat,
            embedding_top_category=best_cat,
            embedding_score=float(best_score),
            embedding_margin=float(margin),
        )

    def _classify_with_ollama(self, path: Path, text: str) -> ClassificationResult | None:
        allowed, base_url = self._is_endpoint_allowed(self.ollama_cfg, "Ollama LLM")
        if not allowed:
            return None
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
            "반드시 아래 JSON 객체 형식으로만 응답해라:\n"
            '{"category": "카테고리명", "confidence": 0.0, "suggested_name": "확장자 제외한 깔끔한 한국어 파일명(20자 이내, 공백은 _)", "reason": "본문 근거 한 줄 요약"}'
        )

        try:
            resp = self._http_request(
                "POST",
                f"{base_url}/api/generate",
                self.ollama_cfg,
                "Ollama LLM",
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
            if not isinstance(payload, dict):
                raise ValueError("Ollama 응답이 JSON 객체가 아닙니다.")
            data = json.loads(payload.get("response", "{}"))
            if not isinstance(data, dict):
                raise ValueError("AI 분류 결과가 JSON 객체(dict)가 아닙니다.")
        except Exception as exc:
            self._log(f"[경고] Ollama 호출/파싱 실패 ({exc}) -> 확인필요로 이동")
            return None

        category = str(data.get("category", "")).strip()
        raw_conf = data.get("confidence", None)
        try:
            confidence = float(raw_conf) if raw_conf is not None else 0.0
            if not math.isfinite(confidence) or not (0.0 <= confidence <= 1.0):
                confidence = 0.0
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
    reserved_paths: set[Path] | None = None,
) -> Path:
    dest_dir = target_root / Path(result.category)
    stem = result.suggested_stem if result.suggested_stem else src.stem
    stem = sanitize_filename_stem(stem, clean_clutter=clean_clutter)

    if rename_with_date and not DATE_PREFIX_RE.match(stem):
        mtime = datetime.fromtimestamp(src.stat().st_mtime).strftime("%Y-%m-%d")
        stem = f"{mtime}_{stem}"

    reserved = reserved_paths if reserved_paths is not None else set()
    candidate = dest_dir / f"{stem}{src.suffix.lower()}"
    counter = 2
    while candidate.exists() or candidate.resolve() in reserved:
        candidate = dest_dir / f"{stem}_{counter}{src.suffix.lower()}"
        counter += 1

    reserved.add(candidate.resolve())
    return candidate


def append_history(history_path: Path, entry: dict[str, Any]) -> None:
    history_path.parent.mkdir(parents=True, exist_ok=True)
    with history_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def _write_history_entries(history_path: Path, entries: list[dict[str, Any]]) -> None:
    content = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries)
    _atomic_write_text(history_path, content)


def _read_history_entries(history_path: Path) -> list[dict[str, Any]]:
    if not history_path.exists():
        return []
    entries: list[dict[str, Any]] = []
    for ln in history_path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                entries.append(obj)
        except json.JSONDecodeError:
            # 강제 종료로 마지막 줄이 잘린 경우 무시하고 정상 줄만 유지
            continue
    return entries


def _update_history_status(
    history_path: Path,
    op_id: str,
    new_status: str | None,
    fallback_record: dict[str, Any] | None = None,
    updated_dst: str | None = None,
    raise_on_error: bool = False,
) -> None:
    """op_id에 해당하는 이력 상태를 갱신하거나(new_status='committed'), None이면 제거합니다."""
    try:
        entries = _read_history_entries(history_path)
        changed = False
        found = False
        new_entries: list[dict[str, Any]] = []
        for rec in entries:
            if rec.get("op_id") == op_id:
                found = True
                changed = True
                if new_status is not None:
                    rec["status"] = new_status
                    if updated_dst is not None:
                        rec["dst"] = updated_dst
                    new_entries.append(rec)
            else:
                new_entries.append(rec)
        if not found and new_status is not None and fallback_record is not None:
            rec_copy = dict(fallback_record)
            rec_copy["status"] = new_status
            if updated_dst is not None:
                rec_copy["dst"] = updated_dst
            new_entries.append(rec_copy)
            changed = True
        if changed:
            _write_history_entries(history_path, new_entries)
    except Exception:
        if raise_on_error:
            raise


def _iter_conflict_candidates(desired: Path, conflict_suffix: str) -> Iterator[tuple[Path, bool]]:
    """첫 번째는 desired, 충돌 시 conflict_suffix(_복구 또는 _2)가 붙은 후보 경로를 순차 생성합니다."""
    yield desired, False
    stem = desired.stem
    suffix = desired.suffix
    if conflict_suffix:
        yield desired.parent / f"{stem}{conflict_suffix}{suffix}", True
        counter = 2
        while True:
            yield desired.parent / f"{stem}{conflict_suffix}_{counter}{suffix}", True
            counter += 1
    else:
        counter = 2
        while True:
            yield desired.parent / f"{stem}_{counter}{suffix}", True
            counter += 1


def _sha256_file(path: Path) -> str | None:
    """파일의 SHA-256 해시를 계산합니다 (크래시 복구 시 동일 작업 파일 검증용)."""
    try:
        h = hashlib.sha256()
        with path.open("rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


class HashMismatchError(OSError):
    """이동 직전 검증한 실제 파일 객체의 해시가 기대값과 일치하지 않을 때 발생합니다."""


def _stage_copy_from_stream(
    src_f: Any,
    dest_dir: Path,
    expected_sha256: str | None = None,
    stat_source: Path | None = None,
) -> Path:
    """이미 열어둔 파일 스트림에서 임시 파일로 복사하며 동시에 SHA-256을 검증합니다."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp_stage = dest_dir / f".sfo_copy_{uuid.uuid4().hex[:10]}.tmp"
    hasher = hashlib.sha256()
    try:
        with tmp_stage.open("wb") as dst_f:
            while True:
                chunk = src_f.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
                dst_f.write(chunk)
            dst_f.flush()
            os.fsync(dst_f.fileno())
        if expected_sha256 is not None and hasher.hexdigest() != expected_sha256:
            raise HashMismatchError("복사한 파일 객체의 해시가 기대값과 일치하지 않습니다.")
        if stat_source is not None:
            try:
                shutil.copystat(str(stat_source), str(tmp_stage))
            except OSError:
                pass
        return tmp_stage
    except Exception:
        try:
            if tmp_stage.exists():
                tmp_stage.unlink()
        except OSError:
            pass
        raise


def _stage_copy_to_temp(
    src_file: Path, dest_dir: Path, expected_sha256: str | None = None
) -> Path:
    """볼륨 간(EXDEV) 복사 시 최종 이름이 아닌 숨김 임시 파일에 먼저 끝까지 복사·fsync·해시검증합니다."""
    with src_file.open("rb") as src_f:
        return _stage_copy_from_stream(
            src_f, dest_dir, expected_sha256=expected_sha256, stat_source=src_file
        )


def _publish_staged_no_overwrite(staged_tmp: Path, candidate: Path) -> bool:
    """임시 스테이징 파일을 덮어쓰기 없이 candidate로 공개합니다. 이미 존재하면 False를 반환합니다."""
    try:
        os.link(str(staged_tmp), str(candidate))
        try:
            staged_tmp.unlink()
        except OSError:
            pass
        return True
    except FileExistsError:
        return False
    except OSError:
        # Windows FAT32/exFAT 등 하드링크 미지원 볼륨: Windows의 os.rename은 대상 존재 시 원자적으로 FileExistsError 발생
        if os.name == "nt":
            try:
                os.rename(str(staged_tmp), str(candidate))
                return True
            except FileExistsError:
                return False
        raise


def _return_claimed_file(claimed_tmp: Path, original_path: Path) -> None:
    """검증 실패 또는 오류 시 선점한 임시 파일을 덮어쓰기 없이 원래 경로(충돌 시 _보존)로 되돌립니다."""
    if not claimed_tmp.exists():
        return
    for cand, _ in _iter_conflict_candidates(original_path, "_보존"):
        try:
            if _publish_staged_no_overwrite(claimed_tmp, cand):
                return
        except OSError:
            return


def _safe_move_no_overwrite(
    src_file: Path,
    desired_dst: Path,
    conflict_suffix: str = "",
    before_claim: Callable[[Path], None] | None = None,
    expected_sha256: str | None = None,
    claim_path: Path | None = None,
) -> tuple[Path, bool]:
    """원본을 먼저 전용 임시 경로로 원자적 선점(os.rename)한 뒤 검증·이동해 공개 경로 삭제와 덮어쓰기를 모두 차단합니다."""
    desired_dst.parent.mkdir(parents=True, exist_ok=True)
    claimed_tmp: Path | None = None
    staged_tmp: Path | None = None
    moved_success = False

    # 1) expected_sha256 검증이 필요한 경우, 먼저 os.rename으로 원본을 우리 전용 경로(.sfo_claim_*)로 원자적 분리.
    #    이 시점 이후로는 공개 경로(src_file)를 절대 unlink하지 않으므로, 새로 들어온 다른 파일을 삭제할 수 없음.
    if expected_sha256 is not None:
        target_claim = claim_path if claim_path is not None else (
            src_file.parent / f".sfo_claim_{uuid.uuid4().hex[:10]}.tmp"
        )
        os.rename(str(src_file), str(target_claim))
        claimed_tmp = target_claim

    move_source = claimed_tmp if claimed_tmp is not None else src_file

    try:
        if expected_sha256 is not None:
            if _sha256_file(move_source) != expected_sha256:
                raise HashMismatchError("선점한 파일 객체의 해시가 기대값과 일치하지 않습니다.")

        for candidate, had_conflict in _iter_conflict_candidates(desired_dst, conflict_suffix):
            if before_claim is not None:
                before_claim(candidate)

            # 2) 동일 볼륨: os.link로 덮어쓰기 불가능한 원자적 공개
            if staged_tmp is None:
                try:
                    os.link(str(move_source), str(candidate))
                    move_source.unlink()
                    moved_success = True
                    return candidate, had_conflict
                except FileExistsError:
                    continue
                except OSError:
                    # 3) 다른 볼륨(EXDEV) 또는 하드링크 미지원: 대상 폴더의 임시 파일에 복사+fsync+해시검증
                    staged_tmp = _stage_copy_to_temp(
                        move_source, candidate.parent, expected_sha256=expected_sha256
                    )

            # 스테이징 완료된 임시 파일을 최종 후보 이름으로 덮어쓰기 없이 공개
            if _publish_staged_no_overwrite(staged_tmp, candidate):
                staged_tmp = None
                move_source.unlink()
                moved_success = True
                return candidate, had_conflict
    except Exception:
        if claimed_tmp is not None and not moved_success:
            _return_claimed_file(claimed_tmp, src_file)
            claimed_tmp = None
        raise
    finally:
        if staged_tmp is not None and staged_tmp.exists():
            try:
                staged_tmp.unlink()
            except OSError:
                pass
        if claimed_tmp is not None and claimed_tmp.exists() and moved_success:
            try:
                claimed_tmp.unlink()
            except OSError:
                pass

    raise OSError(f"충돌 없는 이동 경로를 찾을 수 없습니다: {desired_dst}")


def _is_same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(str(a), str(b))
    except OSError:
        return False


def reconcile_history(history_path: Path, log_path: Path | None = None) -> int:
    """강제 종료로 남은 'pending' 이력을 src·dst 해시 및 samefile 검증으로 안전하게 정리합니다."""
    with _acquire_state_lock(history_path):
        if not history_path.exists():
            return 0
        entries = _read_history_entries(history_path)
        if not entries:
            return 0

        reconciled: list[dict[str, Any]] = []
        fixed = 0
        for rec in entries:
            if rec.get("status") == "pending":
                src = Path(rec.get("src", ""))
                dst = Path(rec.get("dst", ""))
                expected_sha = rec.get("src_sha256")
                src_exists = src.exists()
                dst_exists = dst.exists()

                if expected_sha:
                    dst_match = dst_exists and (_sha256_file(dst) == expected_sha)
                    src_match = src_exists and (_sha256_file(src) == expected_sha)

                    if dst_match and not src_match:
                        # 원본이 없거나 원래 경로에 다른 새 파일이 생긴 경우:
                        # dst가 이전 원본의 유일한 사본이므로 committed로 확정해 보존
                        rec["status"] = "committed"
                        reconciled.append(rec)
                        fixed += 1
                        log_message(f"[이력복구] 이동 완료된 미확정 기록 확정: {dst.name}", log_path)
                    elif dst_match and src_match:
                        if _is_same_file(src, dst):
                            # 두 경로가 실제로 같은 파일(하드 링크)임이 증명된 경우에만 중복 링크 정리
                            try:
                                dst.unlink()
                            except OSError:
                                pass
                            fixed += 1
                            log_message(f"[이력정리] 하드 링크 정리 후 잔여 기록 제거: {src.name}", log_path)
                        else:
                            # 내용이 같더라도 별개의 독립 파일이면 절대 삭제하지 않고 확인 필요로 보존
                            rec["status"] = "needs_review"
                            reconciled.append(rec)
                            fixed += 1
                            log_message(
                                f"[이력보존] 동일 내용의 독립 파일이 존재해 자동 정리를 보류합니다: {dst.name}",
                                log_path,
                            )
                    elif src_exists:
                        fixed += 1
                        log_message(f"[이력정리] 이동 전 중단된 잔여 기록 제거: {src.name}", log_path)
                    else:
                        fixed += 1
                        log_message(
                            f"[이력제외] 목적지 파일 해시 불일치로 미확정 기록 제외: {dst.name}",
                            log_path,
                        )
                else:
                    # 해시가 없는 pending 기록: 목적지 파일 소유를 증명할 수 없으므로 자동 Undo 대상에서 제외하고 보존
                    if dst_exists:
                        rec["status"] = "needs_review"
                        reconciled.append(rec)
                        fixed += 1
                        log_message(
                            f"[이력보존] 해시 없는 미확정 기록은 자동 복구에서 제외하고 보존합니다: {dst.name}",
                            log_path,
                        )
                    else:
                        fixed += 1
                        log_message(f"[이력정리] 이동 전 중단된 잔여 기록 제거: {src.name}", log_path)
            elif rec.get("status") == "undoing":
                # Undo 도중 강제 종료된 기록 복구: 선점 임시 파일(.sfo_claim_*)이 남아 있으면 원위치로 되돌리거나 경로 유지
                claim_raw = rec.get("undo_claim_path")
                claim_p = Path(claim_raw) if claim_raw else None
                dst = Path(rec.get("dst", ""))

                if claim_p is not None and claim_p.exists():
                    # 원래 dst가 비어 있으면 덮어쓰기 없이 복귀, 새 파일이 이미 있으면 claim_p를 dst로 유지해 다음 Undo로 복구
                    restored_to_dst = False
                    if not dst.exists():
                        try:
                            restored_to_dst = _publish_staged_no_overwrite(claim_p, dst)
                        except OSError:
                            restored_to_dst = False
                    if not restored_to_dst:
                        if rec.get("ledger_csv") and not rec.get("ledger_dst"):
                            rec["ledger_dst"] = str(dst.resolve())
                        rec["dst"] = str(claim_p.resolve())
                    rec["status"] = "committed"
                    rec.pop("undo_claim_path", None)
                    reconciled.append(rec)
                    fixed += 1
                    log_message(
                        f"[이력복구] 중단된 되돌리기 임시 파일 복구 완료: {Path(rec['dst']).name}",
                        log_path,
                    )
                elif dst.exists():
                    # 임시 경로로 바꾸기 전에 종료된 경우 -> 정상 committed로 복원
                    rec["status"] = "committed"
                    rec.pop("undo_claim_path", None)
                    reconciled.append(rec)
                    fixed += 1
                    log_message(f"[이력복구] 미시작 되돌리기 기록 복원: {dst.name}", log_path)
                else:
                    # 복구 완료 후 이력 정리 전에 종료된 경우 -> 가계부 CSV 및 완료된 undoing 기록 정리
                    ledger_csv_raw = rec.get("ledger_csv")
                    if ledger_csv_raw:
                        ledger_target = Path(rec.get("ledger_dst") or rec.get("dst", ""))
                        if remove_receipt_csv_entry(Path(ledger_csv_raw), ledger_target):
                            log_message(
                                f"[가계부정리] 중단된 되돌리기 영수증 기록 제거: {ledger_target.name}",
                                log_path,
                            )
                    fixed += 1
            else:
                reconciled.append(rec)

        if fixed > 0:
            _write_history_entries(history_path, reconciled)
        return fixed


def process_file(
    src: Path,
    cfg: dict[str, Any],
    classifier: HybridClassifier,
    history_path: Path,
    batch_id: str,
    dry_run: bool = False,
    wait_settle: bool = False,
    log_path: Path | None = None,
    reserved_paths: set[Path] | None = None,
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

    with _acquire_state_lock(history_path):
        if not src.exists():
            return None

        if wait_settle and is_undo_suppressed(history_path, src):
            return None

        result = classifier.classify(src)
        dst = build_destination(
            src=src,
            target_root=target_root,
            result=result,
            rename_with_date=bool(cfg.get("rename_with_date", True)),
            clean_clutter=bool(cfg.get("clean_filename_clutter", True)),
            reserved_paths=reserved_paths,
        )

        rel_dst = dst.relative_to(target_root)
        ledger_cfg = cfg.get("receipt_ledger", {})
        ledger_cats = set(ledger_cfg.get("categories", ["일상/금융_영수증"]))
        will_record_ledger = bool(ledger_cfg.get("enabled", False)) and result.category in ledger_cats
        csv_name = ledger_cfg.get("csv_filename", "가계부_영수증.csv")
        csv_path = target_root / csv_name

        op_id = uuid.uuid4().hex[:12]
        src_sha256 = None if dry_run else _sha256_file(src)
        record: dict[str, Any] = {
            "op_id": op_id,
            "status": "pending",
            "batch_id": batch_id,
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "src": str(src.resolve()),
            "dst": str(dst.resolve()),
            "method": result.method,
            "reason": result.reason,
        }
        if src_sha256:
            record["src_sha256"] = src_sha256
        if will_record_ledger:
            record["ledger_csv"] = str(csv_path.resolve())

        if dry_run:
            log_message(
                f"[미리보기] {src.name}  -->  {rel_dst}  ({result.method}: {result.reason})",
                log_path,
            )
            return record

        # 1) 안전성: 이동 전에 pending 이력(원본 SHA-256 포함)을 먼저 기록+fsync
        try:
            append_history(history_path, record)
        except OSError as exc:
            log_message(
                f"[이동중단] 이력 파일({history_path.name}) 기록 실패로 파일을 이동하지 않았습니다: {exc}",
                log_path,
            )
            return None

        # 2) 덮어쓰기 불가능한 원자적 이동 수행
        # 이름 충돌로 대체 후보(_2 등)를 시도할 때 이동 전에 pending.dst를 먼저 갱신
        last_recorded_dst = [record["dst"]]

        def _sync_pending_candidate(cand: Path) -> None:
            cand_str = str(cand.resolve())
            if cand_str != last_recorded_dst[0]:
                _update_history_status(
                    history_path,
                    op_id,
                    "pending",
                    fallback_record=record,
                    updated_dst=cand_str,
                    raise_on_error=True,
                )
                record["dst"] = cand_str
                last_recorded_dst[0] = cand_str

        try:
            actual_dst, _ = _safe_move_no_overwrite(
                src,
                dst,
                conflict_suffix="",
                before_claim=_sync_pending_candidate,
            )
        except OSError as exc:
            _update_history_status(history_path, op_id, None)
            log_message(f"[이동실패] {src.name} 이동 중 오류 발생: {exc}", log_path)
            return None

        # 3) 이동 완료 후 이력을 committed로 확정 (실제 디스크 저장 성공 여부에 따라 상태와 로그를 정직하게 보고)
        actual_dst_str = str(actual_dst.resolve())
        record["dst"] = actual_dst_str
        rel_actual = actual_dst.relative_to(target_root)
        try:
            _update_history_status(
                history_path,
                op_id,
                "committed",
                fallback_record=record,
                updated_dst=actual_dst_str,
                raise_on_error=True,
            )
            record["status"] = "committed"
            log_message(
                f"[이동완료] {src.name}  -->  {rel_actual}  ({result.method}: {result.reason})",
                log_path,
            )
        except OSError as exc:
            record["status"] = "pending"
            log_message(
                f"[이동완료-이력미확정] {src.name}  -->  {rel_actual} "
                f"(이력 확정 저장 실패: {exc} — 재시작/Undo 시 자동 확정됩니다)",
                log_path,
            )

        # 5) 영수증·명세서 가계부 CSV 자동 기록
        if will_record_ledger:
            entry = parse_receipt_info(result.extracted_text, actual_dst)
            if append_receipt_csv(csv_path, entry, result.category, actual_dst):
                amt_msg = f"{entry.amount:,}원" if entry.amount is not None else "금액 미감지"
                log_message(
                    f"[가계부기록] {csv_name} 추가 ({entry.tx_date} / {amt_msg} / {entry.label})",
                    log_path,
                )

        return record


def get_recent_committed_moves(history_path: Path, limit: int = 5) -> list[dict[str, Any]]:
    """history.jsonl에서 확정된 이동 기록(committed 및 구버전 완료 기록)만 최신순으로 논블로킹 조회합니다."""
    if limit <= 0 or not history_path.exists():
        return []
    try:
        records = _read_history_entries(history_path)
    except OSError:
        return []
    recent: list[dict[str, Any]] = []
    for rec in reversed(records):
        status = rec.get("status")
        if status is not None and status != "committed":
            continue
        dst = str(rec.get("dst", "")).strip()
        if not dst:
            continue
        recent.append(rec)
        if len(recent) >= limit:
            break
    return recent


def run_once(
    cfg: dict[str, Any],
    classifier: HybridClassifier,
    history_path: Path,
    dry_run: bool,
    log_path: Path | None = None,
    on_committed: Any = None,
    on_batch_start: Any = None,
    on_batch_end: Any = None,
) -> int:
    watch_dir = resolve_path(cfg["watch_dir"])
    if not watch_dir.exists():
        log_message(f"감시 폴더를 찾을 수 없습니다: {watch_dir}", log_path)
        return 1

    if not dry_run:
        reconcile_history(history_path, log_path=log_path)

    batch_id = uuid.uuid4().hex[:8]
    reserved_paths: set[Path] = set()
    files = sorted(p for p in watch_dir.iterdir() if p.is_file())
    count = 0
    if on_batch_start is not None:
        on_batch_start()
    try:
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
                reserved_paths=reserved_paths,
            )
            if rec:
                count += 1
                if not dry_run and rec.get("status") == "committed" and on_committed is not None:
                    on_committed(rec)
    finally:
        if on_batch_end is not None:
            on_batch_end()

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
        on_committed: Any = None,
        on_activity_start: Any = None,
        on_activity_end: Any = None,
    ) -> None:
        self.cfg = cfg
        self.classifier = classifier
        self.history_path = history_path
        self.dry_run = dry_run
        self.log_path = log_path
        self.paused = False
        self.on_committed = on_committed
        self.on_activity_start = on_activity_start
        self.on_activity_end = on_activity_end

    def on_created(self, event) -> None:  # type: ignore[override]
        if not self.paused and not event.is_directory:
            self._handle(Path(event.src_path))

    def on_moved(self, event) -> None:  # type: ignore[override]
        if not self.paused and not event.is_directory:
            self._handle(Path(event.dest_path))

    def _handle(self, path: Path) -> None:
        if is_undo_suppressed(self.history_path, path):
            return
        batch_id = f"watch-{datetime.now().strftime('%H%M%S')}"
        if self.on_activity_start is not None:
            self.on_activity_start()
        try:
            rec = process_file(
                src=path,
                cfg=self.cfg,
                classifier=self.classifier,
                history_path=self.history_path,
                batch_id=batch_id,
                dry_run=self.dry_run,
                wait_settle=True,
                log_path=self.log_path,
            )
            if not self.dry_run and rec and rec.get("status") == "committed" and self.on_committed is not None:
                self.on_committed(rec)
        finally:
            if self.on_activity_end is not None:
                self.on_activity_end()


def run_watch(
    cfg: dict[str, Any],
    classifier: HybridClassifier,
    history_path: Path,
    dry_run: bool,
    log_path: Path | None = None,
) -> int:
    watch_dir = resolve_path(cfg["watch_dir"])
    watch_dir.mkdir(parents=True, exist_ok=True)
    reconcile_history(history_path, log_path=log_path)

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


def _build_safe_restore_path(src: Path) -> tuple[Path, bool]:
    """복구 대상 경로에 이미 새 파일이 있으면 덮어쓰지 않고 '_복구' 이름으로 보존합니다."""
    if not src.exists():
        return src, False
    stem = src.stem
    suffix = src.suffix
    candidate = src.parent / f"{stem}_복구{suffix}"
    counter = 2
    while candidate.exists():
        candidate = src.parent / f"{stem}_복구_{counter}{suffix}"
        counter += 1
    return candidate, True


def run_undo(history_path: Path, undo_all: bool = False, log_path: Path | None = None) -> int:
    with _acquire_state_lock(history_path):
        if not history_path.exists():
            log_message("되돌릴 이동 기록이 없습니다.", log_path)
            return 0

        # 강제 종료로 남은 pending 이력을 먼저 실제 디스크 상태와 정합성 맞춤
        reconcile_history(history_path, log_path=log_path)
        entries = _read_history_entries(history_path)
        undoable = [e for e in entries if e.get("status", "committed") == "committed"]
        preserved_review = [e for e in entries if e.get("status", "committed") != "committed"]

        if not undoable:
            if preserved_review:
                log_message(
                    f"자동 되돌리기 가능한 기록이 없습니다. (소유 확인이 필요한 보류 기록 {len(preserved_review)}건은 이력에 보존됨)",
                    log_path,
                )
            else:
                log_message("되돌릴 이동 기록이 없습니다.", log_path)
            return 0

        if undo_all:
            to_undo = list(reversed(undoable))
            remaining_undoable: list[dict[str, Any]] = []
        else:
            last_batch = undoable[-1]["batch_id"]
            to_undo = [e for e in reversed(undoable) if e["batch_id"] == last_batch]
            remaining_undoable = [e for e in undoable if e["batch_id"] != last_batch]

        remaining = preserved_review + remaining_undoable

        restored = 0
        # 현재 실행 중인 Undo 배치가 강제 종료돼도 복구할 수 있도록 각 항목의 선점 경로를 이동 전에 이력에 기록
        pending_undo_map = {id(e): e for e in to_undo}
        for idx, entry in enumerate(to_undo):
            src = Path(entry["src"])
            dst = Path(entry["dst"])
            if dst.exists():
                expected_sha = entry.get("src_sha256")
                claim_path: Path | None = None
                if expected_sha is not None:
                    claim_path = dst.parent / f".sfo_claim_{uuid.uuid4().hex[:10]}.tmp"
                    undoing_entry = dict(entry)
                    undoing_entry["status"] = "undoing"
                    undoing_entry["undo_claim_path"] = str(claim_path.resolve())
                    # 아직 처리되지 않은 나머지 배치 항목들과 함께 원자적으로 이력 선기록
                    in_progress_snapshot = remaining + list(reversed(to_undo[idx + 1 :])) + [undoing_entry]
                    try:
                        _write_history_entries(history_path, in_progress_snapshot)
                    except OSError as exc:
                        remaining.append(entry)
                        log_message(
                            f"[복구중단] 이력 파일 기록 실패로 복구를 중단했습니다({dst.name}): {exc}",
                            log_path,
                        )
                        continue

                # 전용 경로 선점(os.rename) + 해시 검증 + 원자적 이동 수행
                try:
                    restore_target, had_conflict = _safe_move_no_overwrite(
                        dst,
                        src,
                        conflict_suffix="_복구",
                        before_claim=lambda cand, _d=dst: mark_undo_suppressed(
                            history_path, cand, fingerprint_source=_d
                        ),
                        expected_sha256=expected_sha,
                        claim_path=claim_path,
                    )
                except HashMismatchError:
                    review_entry = dict(entry)
                    review_entry["status"] = "needs_review"
                    if claim_path is not None and claim_path.exists():
                        review_entry["undo_claim_path"] = str(claim_path.resolve())
                    else:
                        review_entry.pop("undo_claim_path", None)
                    remaining.append(review_entry)
                    log_message(
                        f"[복구보류-해시불일치] 목적지 파일이 원본과 달라 이동을 보류하고 이력을 보존합니다: {dst.name}",
                        log_path,
                    )
                    continue
                except OSError as exc:
                    keep_entry = dict(entry)
                    if claim_path is not None and claim_path.exists():
                        # 임시 파일을 원래 정리 위치로 되돌리는 데도 실패한 경우: undoing + 임시 경로를 그대로 보존
                        keep_entry["status"] = "undoing"
                        keep_entry["undo_claim_path"] = str(claim_path.resolve())
                    else:
                        keep_entry["status"] = "committed"
                        keep_entry.pop("undo_claim_path", None)
                    remaining.append(keep_entry)
                    log_message(
                        f"[복구실패] {dst.name} 복구 중 오류 발생(이력 보존): {exc}",
                        log_path,
                    )
                    continue

                mark_undo_suppressed(history_path, restore_target, fingerprint_source=restore_target)
                if had_conflict:
                    log_message(
                        f"[복구충돌-보존] 기존 파일({src.name})을 보호하기 위해 {restore_target.name} 으로 복구했습니다.",
                        log_path,
                    )
                else:
                    log_message(f"[복구완료] {dst.name}  -->  {restore_target}", log_path)
                restored += 1

                ledger_csv_raw = entry.get("ledger_csv")
                if ledger_csv_raw:
                    ledger_target = Path(entry.get("ledger_dst") or entry["dst"])
                    removed = remove_receipt_csv_entry(Path(ledger_csv_raw), ledger_target)
                    if not removed and ledger_target != dst:
                        removed = remove_receipt_csv_entry(Path(ledger_csv_raw), dst)
                    if removed:
                        log_message(f"[가계부정리] 되돌린 영수증 기록 제거: {ledger_target.name}", log_path)
            else:
                log_message(f"[건너뜀] 파일이 이미 이동되었거나 삭제됨: {dst}", log_path)

        _write_history_entries(history_path, remaining)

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
