"""검은 CMD 창 없이 윈도우 시스템 트레이(시계 옆 아이콘)로 조용히 실행하는 앱."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw
from watchdog.observers import Observer

from organizer import (
    HISTORY_FILENAME,
    LOG_FILENAME,
    DownloadEventHandler,
    HybridClassifier,
    get_recent_committed_moves,
    load_config,
    log_message,
    resolve_path,
    run_once,
    run_undo,
)

VALID_NOTIFICATION_MODES = ("count", "detail", "off")
NOTIFICATION_TITLE = "자동 정리 비서"
MISSING_FILE_MESSAGE = "현재 위치에서 파일을 찾을 수 없습니다"


def normalize_notification_mode(mode: Any) -> str:
    value = str(mode or "count").strip().lower()
    return value if value in VALID_NOTIFICATION_MODES else "count"


def extract_display_folder(record: dict[str, Any], target_root: Path | None = None) -> str:
    """이동 기록에서 표시할 분류 폴더명을 계산합니다 (category 미기록/구버전 이력은 dst에서 계산)."""
    category = str(record.get("category") or "").strip()
    if category:
        return category
    dst_raw = str(record.get("dst") or "").strip()
    if not dst_raw:
        return "확인필요"
    dst_parent = Path(dst_raw).parent
    if target_root is not None:
        try:
            rel = dst_parent.resolve().relative_to(target_root.resolve())
            rel_str = rel.as_posix()
            if rel_str and rel_str != ".":
                return rel_str
        except (ValueError, OSError):
            try:
                rel = dst_parent.relative_to(target_root)
                rel_str = rel.as_posix()
                if rel_str and rel_str != ".":
                    return rel_str
            except ValueError:
                pass
    return dst_parent.name or "확인필요"


def format_recent_move_label(record: dict[str, Any], target_root: Path | None = None) -> str:
    dst_name = Path(str(record.get("dst", ""))).name or "(알 수 없는 파일)"
    folder = extract_display_folder(record, target_root=target_root)
    return f"{dst_name} — {folder}"


def format_move_notification(
    records: list[dict[str, Any]],
    mode: str,
    target_root: Path | None = None,
) -> str | None:
    resolved_mode = normalize_notification_mode(mode)
    if resolved_mode == "off" or not records:
        return None
    if len(records) == 1 and resolved_mode == "detail":
        dst_name = Path(str(records[0].get("dst", ""))).name or "(알 수 없는 파일)"
        folder = extract_display_folder(records[0], target_root=target_root)
        return f"{dst_name} → {folder}"
    return f"{len(records)}개 파일 정리 완료 · 트레이에서 확인"


class MoveNotificationBatcher:
    """확정된 이동 건을 활성 작업 단위로 묶어 디바운스 후 1회 알림으로 전송합니다."""

    def __init__(
        self,
        mode: str = "count",
        debounce_seconds: float = 1.5,
        notify_fn: Any = None,
        on_committed_fn: Any = None,
        target_root: Path | None = None,
    ) -> None:
        self.mode = normalize_notification_mode(mode)
        self.debounce_seconds = max(0.05, float(debounce_seconds))
        self.notify_fn = notify_fn
        self.on_committed_fn = on_committed_fn
        self.target_root = target_root
        self._lock = threading.Lock()
        self._pending_records: list[dict[str, Any]] = []
        self._active_tasks = 0
        self._timer: threading.Timer | None = None
        self._stopped = False

    def set_mode(self, mode: str) -> None:
        with self._lock:
            self.mode = normalize_notification_mode(mode)

    def begin_activity(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._active_tasks += 1
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def record_committed(self, record: dict[str, Any]) -> None:
        if not isinstance(record, dict) or record.get("status") != "committed":
            return
        with self._lock:
            if self._stopped:
                return
            self._pending_records.append(dict(record))
            if self._active_tasks == 0:
                self._schedule_flush_locked()
        if self.on_committed_fn is not None:
            try:
                self.on_committed_fn()
            except Exception:
                pass

    def end_activity(self) -> None:
        with self._lock:
            if self._active_tasks > 0:
                self._active_tasks -= 1
            if not self._stopped and self._active_tasks == 0 and self._pending_records:
                self._schedule_flush_locked()

    def _schedule_flush_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        timer = threading.Timer(self.debounce_seconds, self._flush)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _flush(self) -> None:
        with self._lock:
            if self._stopped or self._active_tasks > 0:
                return
            records = list(self._pending_records)
            self._pending_records.clear()
            self._timer = None
            mode = self.mode

        message = format_move_notification(records, mode, target_root=self.target_root)
        if message and self.notify_fn is not None:
            try:
                self.notify_fn(NOTIFICATION_TITLE, message)
            except Exception:
                pass

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._pending_records.clear()


def _create_tray_icon(active: bool = True) -> Image.Image:
    """외부 .ico 파일 없이 깔끔한 폴더형 트레이 아이콘을 생성합니다."""
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    bg_color = (37, 99, 235, 255) if active else (148, 163, 184, 255)
    accent = (34, 197, 94, 255) if active else (245, 158, 11, 255)

    # 폴더 모양
    draw.rounded_rectangle([6, 12, 30, 24], radius=4, fill=bg_color)
    draw.rounded_rectangle([6, 18, 58, 54], radius=8, fill=bg_color)
    # 상태 점 (초록=감시중, 주황=일시정지)
    draw.ellipse([40, 36, 56, 52], fill=accent, outline=(255, 255, 255, 255), width=3)
    return img


def _open_path_in_os(path: Path) -> None:
    if not path.exists():
        if path.suffix:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        else:
            path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def reveal_file_in_os(
    path: Path,
    notify_fn: Any = None,
    log_path: Path | None = None,
) -> bool:
    """실제 파일을 복사하거나 열지 않고 탐색기/Finder에서 선택해 보여줍니다."""
    if not path.exists():
        log_message(f"[최근 정리] {MISSING_FILE_MESSAGE}: {path}", log_path)
        if notify_fn is not None:
            try:
                notify_fn(NOTIFICATION_TITLE, MISSING_FILE_MESSAGE)
            except Exception:
                pass
        return False
    if sys.platform == "win32":
        subprocess.Popen(["explorer", f"/select,{path}"])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])
    return True


def main() -> int:
    import pystray

    parser = argparse.ArgumentParser(description="다운로드 폴더 자동 정리 비서 (시스템 트레이)")
    parser.add_argument("--no-ai", action="store_true", help="Ollama 로컬 AI 없이 규칙 기반으로만 가볍게 실행")
    args = parser.parse_args()

    base_dir = Path(__file__).parent
    config_path = base_dir / "config.yaml"
    history_path = base_dir / HISTORY_FILENAME
    log_path = base_dir / LOG_FILENAME

    cfg = load_config(config_path)
    watch_dir = resolve_path(cfg["watch_dir"])
    target_root = resolve_path(cfg["target_root"])
    watch_dir.mkdir(parents=True, exist_ok=True)
    target_root.mkdir(parents=True, exist_ok=True)

    notif_cfg = cfg.get("notifications", {}) or {}
    notif_mode = normalize_notification_mode(notif_cfg.get("mode", "count"))
    debounce_seconds = float(notif_cfg.get("debounce_seconds", 1.5))

    classifier = HybridClassifier(cfg, force_no_ai=args.no_ai, log_path=log_path)
    ai_ok = classifier.check_ollama()
    ai_label = cfg["ollama"].get("model", "qwen2.5:3b") if ai_ok else "가벼운 규칙모드"

    icon_holder: list[Any] = [None]

    def send_notification(title: str, message: str) -> None:
        tray_icon = icon_holder[0]
        if tray_icon is None:
            return
        try:
            tray_icon.notify(message, title)
        except Exception as exc:
            log_message(f"[알림 오류] {exc}", log_path)

    def refresh_menu() -> None:
        tray_icon = icon_holder[0]
        if tray_icon is None:
            return
        try:
            tray_icon.update_menu()
        except Exception:
            pass

    batcher = MoveNotificationBatcher(
        mode=notif_mode,
        debounce_seconds=debounce_seconds,
        notify_fn=send_notification,
        on_committed_fn=refresh_menu,
        target_root=target_root,
    )

    handler = DownloadEventHandler(
        cfg=cfg,
        classifier=classifier,
        history_path=history_path,
        dry_run=False,
        log_path=log_path,
        on_committed=batcher.record_committed,
        on_activity_start=batcher.begin_activity,
        on_activity_end=batcher.end_activity,
    )
    observer = Observer()
    observer.schedule(handler, str(watch_dir), recursive=False)
    observer.start()

    log_message(f"[트레이 시작] 감시: {watch_dir} | AI: {ai_label} | 알림: {batcher.mode}", log_path)

    def get_status_text(_item: Any) -> str:
        state = "일시정지됨" if handler.paused else f"감시 중 ({ai_label})"
        return f"상태: {state}"

    def toggle_pause(icon: Any, _item: Any) -> None:
        handler.paused = not handler.paused
        icon.icon = _create_tray_icon(active=not handler.paused)
        icon.title = (
            "자동 정리 비서 (일시정지)"
            if handler.paused
            else f"자동 정리 비서 (실행 중 · {ai_label})"
        )
        log_message("[트레이] " + ("일시정지됨" if handler.paused else "감시 재개됨"), log_path)
        icon.update_menu()

    def organize_existing_now(_icon, _item) -> None:
        def _worker() -> None:
            log_message("[트레이] 기존 다운로드 파일 1회 정리 시작...", log_path)
            run_once(
                cfg,
                classifier,
                history_path,
                dry_run=False,
                log_path=log_path,
                on_committed=batcher.record_committed,
                on_batch_start=batcher.begin_activity,
                on_batch_end=batcher.end_activity,
            )
            refresh_menu()

        threading.Thread(target=_worker, daemon=True).start()

    def undo_last(_icon, _item) -> None:
        def _worker() -> None:
            run_undo(history_path, undo_all=False, log_path=log_path)
            refresh_menu()

        threading.Thread(target=_worker, daemon=True).start()

    last_recent_moves: list[dict[str, Any]] = []

    def build_recent_menu_items() -> list[Any]:
        nonlocal last_recent_moves
        try:
            recent = get_recent_committed_moves(history_path, limit=5)
            last_recent_moves = recent
        except Exception:
            recent = last_recent_moves
        if not recent:
            return [pystray.MenuItem("최근 정리 기록 없음", None, enabled=False)]
        items = []
        for rec in recent:
            label = format_recent_move_label(rec, target_root=target_root)
            dst_path = Path(str(rec["dst"]))

            def _make_action(target: Path):
                return lambda _icon, _item: reveal_file_in_os(
                    target,
                    notify_fn=send_notification,
                    log_path=log_path,
                )

            items.append(pystray.MenuItem(label, _make_action(dst_path)))
        return items

    def set_notif_mode(mode: str):
        def _action(icon: Any, _item: Any) -> None:
            batcher.set_mode(mode)
            log_message(f"[트레이] 알림 모드 변경: {mode}", log_path)
            icon.update_menu()

        return _action

    def open_sorted_folder(_icon, _item) -> None:
        _open_path_in_os(target_root)

    def open_log_file(_icon, _item) -> None:
        _open_path_in_os(log_path)

    def quit_app(icon: pystray.Icon, _item) -> None:
        log_message("[트레이 종료] 자동 정리 비서를 종료합니다.", log_path)
        batcher.stop()
        observer.stop()
        observer.join(timeout=3)
        icon.stop()

    notification_menu = pystray.Menu(
        pystray.MenuItem(
            "건수만 표시 (기본)",
            set_notif_mode("count"),
            checked=lambda _item: batcher.mode == "count",
            radio=True,
        ),
        pystray.MenuItem(
            "파일명 표시",
            set_notif_mode("detail"),
            checked=lambda _item: batcher.mode == "detail",
            radio=True,
        ),
        pystray.MenuItem(
            "알림 끄기",
            set_notif_mode("off"),
            checked=lambda _item: batcher.mode == "off",
            radio=True,
        ),
    )

    menu = pystray.Menu(
        pystray.MenuItem(get_status_text, None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("최근 정리", pystray.Menu(build_recent_menu_items)),
        pystray.MenuItem("알림 설정", notification_menu),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            lambda _item: "감시 다시 시작" if handler.paused else "일시정지",
            toggle_pause,
        ),
        pystray.MenuItem("기존 다운로드 파일 지금 1회 정리", organize_existing_now),
        pystray.MenuItem("방금 정리 되돌리기 (Undo)", undo_last),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("정리 폴더 열기", open_sorted_folder),
        pystray.MenuItem("활동 로그 보기", open_log_file),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("종료", quit_app),
    )

    icon = pystray.Icon(
        "smart_file_organizer",
        _create_tray_icon(active=True),
        f"자동 정리 비서 (실행 중 · {ai_label})",
        menu,
    )
    icon_holder[0] = icon
    icon.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
