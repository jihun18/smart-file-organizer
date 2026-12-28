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
    load_config,
    log_message,
    resolve_path,
    run_once,
    run_undo,
)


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

    classifier = HybridClassifier(cfg, force_no_ai=args.no_ai, log_path=log_path)
    ai_ok = classifier.check_ollama()
    ai_label = cfg["ollama"].get("model", "qwen2.5:3b") if ai_ok else "가벼운 규칙모드"

    handler = DownloadEventHandler(
        cfg=cfg,
        classifier=classifier,
        history_path=history_path,
        dry_run=False,
        log_path=log_path,
    )
    observer = Observer()
    observer.schedule(handler, str(watch_dir), recursive=False)
    observer.start()

    log_message(f"[트레이 시작] 감시: {watch_dir} | AI: {ai_label}", log_path)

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
            run_once(cfg, classifier, history_path, dry_run=False, log_path=log_path)

        threading.Thread(target=_worker, daemon=True).start()

    def undo_last(_icon, _item) -> None:
        threading.Thread(
            target=lambda: run_undo(history_path, undo_all=False, log_path=log_path),
            daemon=True,
        ).start()

    def open_sorted_folder(_icon, _item) -> None:
        _open_path_in_os(target_root)

    def open_log_file(_icon, _item) -> None:
        _open_path_in_os(log_path)

    def quit_app(icon: pystray.Icon, _item) -> None:
        log_message("[트레이 종료] 자동 정리 비서를 종료합니다.", log_path)
        observer.stop()
        observer.join(timeout=3)
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem(get_status_text, None, enabled=False),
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
    icon.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
