"""전체 기능 및 P0/P1 안전성 회귀 테스트 (충돌 보존 Undo, 감시 중 Undo 억제, 이력 선기록, 동점 처리, AI 검증, 가계부 동기화, 실제 OCR)."""

from __future__ import annotations

import csv
import json
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from docx import Document
import openpyxl
from PIL import Image, ImageDraw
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


def test_p0_safety_and_p1_regressions(base_cfg: dict) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        watch_dir = tmp_path / "Downloads"
        target_root = tmp_path / "Sorted"
        history_path = tmp_path / "history.jsonl"
        log_path = tmp_path / "organizer.log"
        watch_dir.mkdir()

        cfg = dict(base_cfg)
        cfg["watch_dir"] = str(watch_dir)
        cfg["target_root"] = str(target_root)

        classifier_no_ai = organizer.HybridClassifier(cfg, force_no_ai=True, log_path=log_path)

        # P0-1: 되돌리기 시 원래 경로에 새 파일이 있으면 덮어쓰지 않고 양쪽 보존
        orig_file = watch_dir / "견적서_샘플.txt"
        orig_file.write_text("OLD_CONTENT", encoding="utf-8")
        organizer.run_once(cfg, classifier_no_ai, history_path, dry_run=False, log_path=log_path)
        assert not orig_file.exists()

        # 같은 이름으로 새 파일 생성
        orig_file.write_text("NEW_IMPORTANT_CONTENT", encoding="utf-8")
        organizer.run_undo(history_path, undo_all=False, log_path=log_path)

        assert orig_file.read_text(encoding="utf-8") == "NEW_IMPORTANT_CONTENT"
        restored_copy = watch_dir / "견적서_샘플_복구.txt"
        assert restored_copy.exists()
        assert restored_copy.read_text(encoding="utf-8") == "OLD_CONTENT"

        # P0-2: 방금 복구된 파일은 실시간 감시기 이벤트에서 억제되어야 함
        assert organizer.is_undo_suppressed(history_path, restored_copy)
        handler = organizer.DownloadEventHandler(
            cfg, classifier_no_ai, history_path, dry_run=False, log_path=log_path
        )
        handler._handle(restored_copy)
        assert restored_copy.exists(), "복구된 파일이 감시기에 의해 재이동되면 안 됨"

        # 정리 후 다음 테스트 준비
        orig_file.unlink()
        restored_copy.unlink()

        # P0-3: 이력 파일 기록 불가 시 파일 이동을 중단하고 원본을 보존해야 함
        unwritable_history = tmp_path / "history_as_dir"
        unwritable_history.mkdir()
        keep_file = watch_dir / "견적서_보존.txt"
        keep_file.write_text("KEEP_ME", encoding="utf-8")
        rec = organizer.process_file(
            src=keep_file,
            cfg=cfg,
            classifier=classifier_no_ai,
            history_path=unwritable_history,
            batch_id="b-err",
            dry_run=False,
            log_path=log_path,
        )
        assert rec is None
        assert keep_file.exists(), "이력 저장 실패 시 원본 파일이 이동되면 안 됨"
        keep_file.unlink()

        # P1-2: 미리보기(dry-run)에서 이름 충돌 파일이 서로 다른 최종 경로(_2)로 표시되어야 함
        dup1 = watch_dir / "견적서_중복.txt"
        dup2 = watch_dir / "견적서_중복 (1).txt"
        dup1.write_text("A", encoding="utf-8")
        dup2.write_text("B", encoding="utf-8")
        reserved: set[Path] = set()
        r1 = organizer.process_file(
            dup1, cfg, classifier_no_ai, history_path, "dry", dry_run=True, reserved_paths=reserved
        )
        r2 = organizer.process_file(
            dup2, cfg, classifier_no_ai, history_path, "dry", dry_run=True, reserved_paths=reserved
        )
        assert r1 is not None and r2 is not None
        assert r1["dst"] != r2["dst"]
        assert r2["dst"].endswith("_2.txt")
        dup1.unlink()
        dup2.unlink()

        # P1-3: 되돌리기 시 가계부 CSV에서 이전 항목 제거 + 재정리 시 새 금액(19,000원) 반영
        receipt = watch_dir / "카드영수증.txt"
        receipt.write_text("2026-12-21 영수증 합계: 12,000원", encoding="utf-8")
        organizer.run_once(cfg, classifier_no_ai, history_path, dry_run=False, log_path=log_path)
        csv_path = target_root / "가계부_영수증.csv"
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        assert len(rows) == 2 and rows[1][2] == "12000"

        organizer.run_undo(history_path, undo_all=False, log_path=log_path)
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        assert len(rows) == 1, "되돌리기 후 가계부 CSV 항목이 제거되어야 함"

        receipt.write_text("2026-12-22 영수증 합계: 19,000원", encoding="utf-8")
        organizer.run_once(cfg, classifier_no_ai, history_path, dry_run=False, log_path=log_path)
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        assert len(rows) == 2 and rows[1][2] == "19000"
        organizer.run_undo(history_path, undo_all=False, log_path=log_path)
        receipt.unlink()

        # 규칙 동점 처리: "계약서 작성 가이드"는 동점이므로 임의 분류 대신 확인필요로 이동
        tie_file = watch_dir / "계약서 작성 가이드.txt"
        tie_file.write_text("내용 없음", encoding="utf-8")
        tie_res = classifier_no_ai.classify(tie_file)
        assert tie_res.category == cfg["unsorted_folder"]
        assert "동점" in tie_res.reason
        tie_file.unlink()

        # 기본 config.yaml은 생성형 AI·임베딩 모두 비활성화(opt-in)여야 함
        assert base_cfg.get("ollama", {}).get("enabled") is False
        assert base_cfg.get("embedding", {}).get("enabled") is False

        # AI 응답 검증: JSON 배열, NaN 확신도, 확신도 누락 모두 안전하게 확인필요 처리
        ai_cfg = json.loads(json.dumps(cfg))
        ai_cfg["ollama"]["enabled"] = True
        classifier_ai = organizer.HybridClassifier(ai_cfg, force_no_ai=False, log_path=log_path)
        classifier_ai._ollama_checked = True
        classifier_ai._ollama_available = True
        memo = watch_dir / "random_memo.txt"
        memo.write_text("냉장고 정리하고 산책 다녀옴", encoding="utf-8")

        for bad_payload in [
            "[1, 2, 3]",
            json.dumps({"category": "일상/여행_예약", "confidence": "NaN"}),
            json.dumps({"category": "일상/여행_예약"}),  # confidence 누락
        ]:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"response": bad_payload}
            with patch("organizer.requests.Session.request", return_value=mock_resp) as mock_req:
                res = classifier_ai.classify(memo)
            assert mock_req.call_count == 1, "모의 Session.request가 실제로 호출되어야 함"
            assert res.category == cfg["unsorted_folder"]

        # 크래시 복구 시나리오 A (pending 기록 직후, 이동 전 강제 종료)
        crash_src_a = watch_dir / "crash_before_move.txt"
        crash_dst_a = target_root / "업무/견적_계약/2026-12-28_crash_before_move.txt"
        crash_src_a.write_text("before move", encoding="utf-8")
        crash_hist = tmp_path / "crash_history.jsonl"
        organizer.append_history(
            crash_hist,
            {
                "op_id": "op-a",
                "status": "pending",
                "batch_id": "b-crash-a",
                "src": str(crash_src_a.resolve()),
                "dst": str(crash_dst_a.resolve()),
            },
        )
        organizer.reconcile_history(crash_hist, log_path=log_path)
        assert organizer._read_history_entries(crash_hist) == [], "이동 전 중단 pending은 제거되어야 함"
        assert crash_src_a.exists()

        # 크래시 복구 시나리오 B (이동 완료 직후, committed 갱신 전 강제 종료)
        crash_src_b = watch_dir / "crash_after_move.txt"
        crash_dst_b = target_root / "업무/견적_계약/2026-12-28_crash_after_move.txt"
        crash_dst_b.parent.mkdir(parents=True, exist_ok=True)
        crash_dst_b.write_text("after move", encoding="utf-8")
        organizer.append_history(
            crash_hist,
            {
                "op_id": "op-b",
                "status": "pending",
                "batch_id": "b-crash-b",
                "src": str(crash_src_b.resolve()),
                "dst": str(crash_dst_b.resolve()),
                "src_sha256": organizer._sha256_file(crash_dst_b),
            },
        )
        organizer.run_undo(crash_hist, undo_all=False, log_path=log_path)
        assert crash_src_b.exists() and not crash_dst_b.exists(), "이동 후 미확정 기록도 복구되어야 함"

        # 별도 프로세스 Undo + 15초 이상 지연된 감시 이벤트에서도 동일 파일은 계속 억제되어야 함
        ignore_file = crash_hist.parent / organizer.UNDO_IGNORE_FILENAME
        raw_ignore = json.loads(ignore_file.read_text(encoding="utf-8"))
        key = str(crash_src_b.resolve())
        raw_ignore[key]["grace_until"] = 0.0  # 유예 시간 만료 시뮬레이션 (>15초 지연)
        ignore_file.write_text(json.dumps(raw_ignore), encoding="utf-8")
        assert organizer.is_undo_suppressed(crash_hist, crash_src_b), "지문 일치 시 지연 후에도 억제 유지"

        # 같은 경로에 완전히 다른 새 파일이 저장되면 억제 해제되어 정상 정리 가능
        crash_src_b.write_text("BRAND NEW DOWNLOAD CONTENT WITH DIFFERENT SIZE", encoding="utf-8")
        assert not organizer.is_undo_suppressed(crash_hist, crash_src_b)

        # P0 동시성 회귀 테스트 1: 별도 프로세스 --undo가 진행 중인 pending 이동 이력을 지우지 않는지 검증
        import subprocess
        import sys
        import time as _time
        import yaml as _yaml

        cp_dir = tmp_path / "cross_proc"
        cp_watch = cp_dir / "Downloads"
        cp_target = cp_dir / "Sorted"
        cp_watch.mkdir(parents=True)
        cp_cfg = dict(base_cfg)
        cp_cfg["watch_dir"] = str(cp_watch)
        cp_cfg["target_root"] = str(cp_target)
        cp_cfg_path = cp_dir / "config.yaml"
        cp_cfg_path.write_text(_yaml.safe_dump(cp_cfg, allow_unicode=True), encoding="utf-8")
        cp_hist = cp_dir / organizer.HISTORY_FILENAME
        cp_log = cp_dir / organizer.LOG_FILENAME

        in_flight_file = cp_watch / "견적서_동시성.txt"
        in_flight_file.write_text("IN_FLIGHT_DATA", encoding="utf-8")
        cp_classifier = organizer.HybridClassifier(cp_cfg, force_no_ai=True, log_path=cp_log)

        orig_safe_move = organizer._safe_move_no_overwrite
        undo_proc_holder: list[subprocess.Popen] = []

        def delayed_move_hook(src_f, dst_f, **kwargs):
            # pending 이력 기록 직후, 실제 이동 직전에 별도 프로세스로 --undo 실행
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(Path(__file__).parent / "organizer.py"),
                    "--config",
                    str(cp_cfg_path),
                    "--undo",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            undo_proc_holder.append(proc)
            _time.sleep(0.5)  # 별도 프로세스가 잠금을 기다리도록 충분히 지연
            return orig_safe_move(src_f, dst_f, **kwargs)

        with patch("organizer._safe_move_no_overwrite", side_effect=delayed_move_hook):
            rec = organizer.process_file(
                src=in_flight_file,
                cfg=cp_cfg,
                classifier=cp_classifier,
                history_path=cp_hist,
                batch_id="b-inflight",
                dry_run=False,
                log_path=cp_log,
            )
        assert rec is not None
        assert len(undo_proc_holder) == 1
        out, err = undo_proc_holder[0].communicate(timeout=15)
        assert undo_proc_holder[0].returncode == 0, f"별도 Undo 프로세스 실패: {err.decode('utf-8', 'ignore')}"
        # 잠금으로 직렬화되었으므로: 이동 완료 -> 이력 확정 -> 대기하던 Undo가 안전하게 원위치 복구 (고아 파일 0개)
        assert in_flight_file.exists(), "직렬화된 별도 Undo가 이동 완료된 파일을 복구해야 함"
        assert in_flight_file.read_text(encoding="utf-8") == "IN_FLIGHT_DATA"
        assert not Path(rec["dst"]).exists()

        # P0 동시성 회귀 테스트 2 (TOCTOU): 복구 경로 확인 직후, 이동 직전에 같은 이름의 새 파일이 생겨도 덮어쓰기 차단
        toctou_src = cp_watch / "견적서_레이스.txt"
        toctou_src.write_text("OLD_ARCHIVED_DATA", encoding="utf-8")
        organizer.run_once(cp_cfg, cp_classifier, cp_hist, dry_run=False, log_path=cp_log)
        assert not toctou_src.exists()

        orig_os_link = organizer.os.link
        injected = {"done": False}

        def race_inject_link(src_str, dst_str):
            # 첫 번째 시도(원래 경로) 직전에 새 파일이 끼어드는 TOCTOU 경합 시뮬레이션
            if not injected["done"] and Path(dst_str).name == "견적서_레이스.txt":
                injected["done"] = True
                Path(dst_str).write_text("BRAND_NEW_USER_FILE", encoding="utf-8")
            return orig_os_link(src_str, dst_str)

        with patch("organizer.os.link", side_effect=race_inject_link):
            organizer.run_undo(cp_hist, undo_all=False, log_path=cp_log)

        assert toctou_src.read_text(encoding="utf-8") == "BRAND_NEW_USER_FILE", "새 파일이 덮어씌워지면 안 됨"
        restored_race = cp_watch / "견적서_레이스_복구.txt"
        assert restored_race.exists(), "충돌 시 _복구 경로로 재시도해 예전 파일도 보존해야 함"
        assert restored_race.read_text(encoding="utf-8") == "OLD_ARCHIVED_DATA"

        # 크래시 회귀 테스트 3: 이름 충돌로 대체 경로(_2)에 이동한 직후 committed 기록 전 종료
        col_dir = tmp_path / "crash_collision"
        col_watch = col_dir / "Downloads"
        col_target = col_dir / "Sorted"
        col_watch.mkdir(parents=True)
        col_cfg = dict(base_cfg)
        col_cfg["watch_dir"] = str(col_watch)
        col_cfg["target_root"] = str(col_target)
        col_hist = col_dir / organizer.HISTORY_FILENAME
        col_log = col_dir / organizer.LOG_FILENAME
        col_classifier = organizer.HybridClassifier(col_cfg, force_no_ai=True, log_path=col_log)

        col_src = col_watch / "견적서_충돌.txt"
        col_src.write_text("MY_REAL_ORIGINAL_FILE", encoding="utf-8")

        orig_link2 = organizer.os.link
        orig_update_status = organizer._update_history_status
        col_injected = {"done": False, "other_path": None}

        def inject_collision_at_dest(src_str, dst_str):
            if not col_injected["done"] and Path(dst_str).name.endswith("견적서_충돌.txt"):
                col_injected["done"] = True
                col_injected["other_path"] = Path(dst_str)
                Path(dst_str).write_text("OTHER_UNRELATED_FILE", encoding="utf-8")
            return orig_link2(src_str, dst_str)

        def crash_before_commit(h_path, op_id, new_status, **kwargs):
            if new_status == "committed":
                raise RuntimeError("SIMULATED_CRASH_BEFORE_COMMIT")
            return orig_update_status(h_path, op_id, new_status, **kwargs)

        try:
            with (
                patch("organizer.os.link", side_effect=inject_collision_at_dest),
                patch("organizer._update_history_status", side_effect=crash_before_commit),
            ):
                organizer.process_file(
                    src=col_src,
                    cfg=col_cfg,
                    classifier=col_classifier,
                    history_path=col_hist,
                    batch_id="b-col-crash",
                    dry_run=False,
                    log_path=col_log,
                )
        except RuntimeError as exc:
            assert "SIMULATED_CRASH_BEFORE_COMMIT" in str(exc)

        other_file = col_injected["other_path"]
        assert other_file is not None and other_file.exists()
        assert not col_src.exists(), "원본은 _2 경로로 이동 완료된 상태여야 함"

        # 재시작 후 Undo: 다른 파일(other_file)은 건드리지 않고, 실제 _2 파일만 정확히 복구해야 함
        organizer.run_undo(col_hist, undo_all=False, log_path=col_log)
        assert other_file.exists() and other_file.read_text(encoding="utf-8") == "OTHER_UNRELATED_FILE"
        assert col_src.exists() and col_src.read_text(encoding="utf-8") == "MY_REAL_ORIGINAL_FILE"
        assert not list((col_target / "업무/견적_계약").glob("*_2.txt"))

        # 크래시 회귀 테스트 4: 볼륨 간 복사(EXDEV) 도중 3바이트만 쓰고 자식 프로세스 강제 종료
        exdev_dir = tmp_path / "crash_exdev"
        exdev_watch = exdev_dir / "Downloads"
        exdev_target = exdev_dir / "Sorted"
        exdev_watch.mkdir(parents=True)
        exdev_cfg = dict(base_cfg)
        exdev_cfg["watch_dir"] = str(exdev_watch)
        exdev_cfg["target_root"] = str(exdev_target)
        exdev_cfg_path = exdev_dir / "config.yaml"
        exdev_cfg_path.write_text(_yaml.safe_dump(exdev_cfg, allow_unicode=True), encoding="utf-8")
        exdev_hist = exdev_dir / organizer.HISTORY_FILENAME
        exdev_log = exdev_dir / organizer.LOG_FILENAME

        exdev_src = exdev_watch / "견적서_볼륨간.txt"
        exdev_src.write_text("COMPLETE_100_PERCENT_ORIGINAL_CONTENT", encoding="utf-8")

        child_code = (
            "import errno, os, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
            "import organizer\n"
            "orig_link = os.link\n"
            "def fake_link(s, d):\n"
            "    if Path(s).name == '견적서_볼륨간.txt':\n"
            "        raise OSError(errno.EXDEV, 'Invalid cross-device link')\n"
            "    return orig_link(s, d)\n"
            "def crash_stage(src_f, dest_dir, expected_sha256=None, stat_source=None):\n"
            "    dest_dir.mkdir(parents=True, exist_ok=True)\n"
            "    tmp = dest_dir / '.sfo_copy_crash.tmp'\n"
            "    with tmp.open('wb') as f:\n"
            "        f.write(src_f.read(3))\n"
            "        f.flush()\n"
            "    os._exit(137)\n"
            "os.link = fake_link\n"
            "organizer._stage_copy_from_stream = crash_stage\n"
            f"cfg = organizer.load_config(Path({str(exdev_cfg_path)!r}))\n"
            f"hist = Path({str(exdev_hist)!r})\n"
            f"logp = Path({str(exdev_log)!r})\n"
            "clf = organizer.HybridClassifier(cfg, force_no_ai=True, log_path=logp)\n"
            f"organizer.process_file(Path({str(exdev_src)!r}), cfg, clf, hist, 'b-exdev', False, False, logp)\n"
        )
        child = subprocess.run([sys.executable, "-X", "utf8", "-c", child_code], timeout=15)
        assert child.returncode == 137

        # 최종 목적지 파일은 공개되지 않았어야 하고, 원본은 온전히 남아 있어야 함
        assert exdev_src.exists()
        assert exdev_src.read_text(encoding="utf-8") == "COMPLETE_100_PERCENT_ORIGINAL_CONTENT"
        assert not list((exdev_target / "업무/견적_계약").glob("*견적서_볼륨간*.txt"))

        # 재시작 후 Undo: 3바이트 미완성 파일을 _복구로 옮기지 않고, 잔여 pending만 정리해야 함
        organizer.run_undo(exdev_hist, undo_all=False, log_path=exdev_log)
        assert exdev_src.read_text(encoding="utf-8") == "COMPLETE_100_PERCENT_ORIGINAL_CONTENT"
        assert not list(exdev_watch.glob("*_복구*"))
        assert organizer._read_history_entries(exdev_hist) == []

        # 크래시 회귀 테스트 5: 이동 직후 committed 전 강제 종료 + 원래 경로에 같은 이름의 새 파일 생성 후 Undo
        redl_dir = tmp_path / "crash_redownload"
        redl_watch = redl_dir / "Downloads"
        redl_target = redl_dir / "Sorted"
        redl_watch.mkdir(parents=True)
        redl_cfg = dict(base_cfg)
        redl_cfg["watch_dir"] = str(redl_watch)
        redl_cfg["target_root"] = str(redl_target)
        redl_cfg_path = redl_dir / "config.yaml"
        redl_cfg_path.write_text(_yaml.safe_dump(redl_cfg, allow_unicode=True), encoding="utf-8")
        redl_hist = redl_dir / organizer.HISTORY_FILENAME
        redl_log = redl_dir / organizer.LOG_FILENAME

        redl_src = redl_watch / "견적서_재다운로드.txt"
        redl_src.write_text("PREVIOUS_IMPORTANT_FILE_V1", encoding="utf-8")

        kill_before_commit_code = (
            "import os, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
            "import organizer\n"
            "orig_update = organizer._update_history_status\n"
            "def kill_on_commit(h, op_id, new_status, **kwargs):\n"
            "    if new_status == 'committed':\n"
            "        os._exit(137)\n"
            "    return orig_update(h, op_id, new_status, **kwargs)\n"
            "organizer._update_history_status = kill_on_commit\n"
            f"cfg = organizer.load_config(Path({str(redl_cfg_path)!r}))\n"
            f"hist = Path({str(redl_hist)!r})\n"
            f"logp = Path({str(redl_log)!r})\n"
            "clf = organizer.HybridClassifier(cfg, force_no_ai=True, log_path=logp)\n"
            f"organizer.process_file(Path({str(redl_src)!r}), cfg, clf, hist, 'b-redl', False, False, logp)\n"
        )
        child2 = subprocess.run([sys.executable, "-X", "utf8", "-c", kill_before_commit_code], timeout=15)
        assert child2.returncode == 137
        assert not redl_src.exists(), "이전 파일은 정리 폴더로 이동 완료된 상태여야 함"

        # 같은 이름으로 내용이 다른 새 파일 다운로드 시뮬레이션
        redl_src.write_text("NEWLY_DOWNLOADED_FILE_V2", encoding="utf-8")

        # Undo 실행: 이전 파일을 삭제하지 않고 _복구 이름으로 두 파일 모두 보존해야 함
        organizer.run_undo(redl_hist, undo_all=False, log_path=redl_log)
        assert redl_src.read_text(encoding="utf-8") == "NEWLY_DOWNLOADED_FILE_V2", "새 파일 보존"
        redl_restored = redl_watch / "견적서_재다운로드_복구.txt"
        assert redl_restored.exists(), "이전 파일이 삭제되지 않고 _복구로 보존되어야 함"
        assert redl_restored.read_text(encoding="utf-8") == "PREVIOUS_IMPORTANT_FILE_V1"

        # 크래시 회귀 테스트 6: 내용이 같은 독립 파일(not samefile)은 절대 삭제하지 않고 needs_review로 이력 보존
        ind_dir = tmp_path / "independent_same_content"
        ind_watch = ind_dir / "Downloads"
        ind_dst_dir = ind_dir / "Sorted/업무/견적_계약"
        ind_watch.mkdir(parents=True)
        ind_dst_dir.mkdir(parents=True)
        ind_hist = ind_dir / organizer.HISTORY_FILENAME
        ind_log = ind_dir / organizer.LOG_FILENAME

        ind_src = ind_watch / "견적서_동일내용.txt"
        ind_dst = ind_dst_dir / "2026-12-28_견적서_동일내용.txt"
        ind_src.write_text("IDENTICAL_CONTENT_BUT_SEPARATE_FILES", encoding="utf-8")
        ind_dst.write_text("IDENTICAL_CONTENT_BUT_SEPARATE_FILES", encoding="utf-8")
        assert not organizer._is_same_file(ind_src, ind_dst)

        organizer.append_history(
            ind_hist,
            {
                "op_id": "op-ind",
                "status": "pending",
                "batch_id": "b-ind",
                "src": str(ind_src.resolve()),
                "dst": str(ind_dst.resolve()),
                "src_sha256": organizer._sha256_file(ind_src),
            },
        )
        organizer.run_undo(ind_hist, undo_all=False, log_path=ind_log)
        assert ind_src.exists() and ind_dst.exists(), "내용이 같은 독립 파일은 삭제되면 안 됨"
        ind_entries = organizer._read_history_entries(ind_hist)
        assert len(ind_entries) == 1 and ind_entries[0]["status"] == "needs_review"

        # 실제 하드 링크(samefile == True)인 경우에만 중복 링크가 정리되어야 함
        hl_hist = ind_dir / "hl_history.jsonl"
        hl_src = ind_watch / "견적서_하드링크.txt"
        hl_dst = ind_dst_dir / "2026-12-28_견적서_하드링크.txt"
        hl_src.write_text("HARDLINK_PAIR_CONTENT", encoding="utf-8")
        organizer.os.link(str(hl_src), str(hl_dst))
        assert organizer._is_same_file(hl_src, hl_dst)
        organizer.append_history(
            hl_hist,
            {
                "op_id": "op-hl",
                "status": "pending",
                "batch_id": "b-hl",
                "src": str(hl_src.resolve()),
                "dst": str(hl_dst.resolve()),
                "src_sha256": organizer._sha256_file(hl_src),
            },
        )
        organizer.reconcile_history(hl_hist, log_path=ind_log)
        assert hl_src.exists() and not hl_dst.exists(), "증명된 하드 링크만 정리되어야 함"
        assert organizer._read_history_entries(hl_hist) == []

        # 크래시 회귀 테스트 7: 해시 없는 pending 이력은 무관한 dst를 Undo로 옮기지 않고 needs_review로 보존
        nohash_dir = tmp_path / "hashless_pending"
        nohash_watch = nohash_dir / "Downloads"
        nohash_dst_dir = nohash_dir / "Sorted/업무/견적_계약"
        nohash_watch.mkdir(parents=True)
        nohash_dst_dir.mkdir(parents=True)
        nohash_hist = nohash_dir / organizer.HISTORY_FILENAME
        nohash_log = nohash_dir / organizer.LOG_FILENAME

        nohash_src = nohash_watch / "원본_다른파일.txt"
        nohash_src.write_text("CURRENT_SRC_FILE", encoding="utf-8")
        nohash_dst = nohash_dst_dir / "2026-12-28_무관한파일.txt"
        nohash_dst.write_text("UNRELATED_DST_FILE", encoding="utf-8")

        organizer.append_history(
            nohash_hist,
            {
                "op_id": "op-nohash",
                "status": "pending",
                "batch_id": "b-nohash",
                "src": str(nohash_src.resolve()),
                "dst": str(nohash_dst.resolve()),
            },
        )
        organizer.run_undo(nohash_hist, undo_all=False, log_path=nohash_log)
        assert nohash_dst.exists() and nohash_dst.read_text(encoding="utf-8") == "UNRELATED_DST_FILE"
        assert not list(nohash_watch.glob("*_복구*"))
        nohash_entries = organizer._read_history_entries(nohash_hist)
        assert len(nohash_entries) == 1 and nohash_entries[0]["status"] == "needs_review"

        # 크래시 회귀 테스트 8: 정리 폴더의 파일이 다른 파일로 교체되면 Undo가 그 파일을 옮기지 않고 이력 보존
        rep_dir = tmp_path / "replaced_dst_undo"
        rep_watch = rep_dir / "Downloads"
        rep_target = rep_dir / "Sorted"
        rep_watch.mkdir(parents=True)
        rep_cfg = dict(base_cfg)
        rep_cfg["watch_dir"] = str(rep_watch)
        rep_cfg["target_root"] = str(rep_target)
        rep_hist = rep_dir / organizer.HISTORY_FILENAME
        rep_log = rep_dir / organizer.LOG_FILENAME
        rep_clf = organizer.HybridClassifier(rep_cfg, force_no_ai=True, log_path=rep_log)

        rep_src = rep_watch / "견적서_교체.txt"
        rep_src.write_text("ORIGINAL_SORTED_CONTENT", encoding="utf-8")
        rep_rec = organizer.process_file(
            rep_src, rep_cfg, rep_clf, rep_hist, "b-rep", dry_run=False, log_path=rep_log
        )
        assert rep_rec is not None
        rep_dst = Path(rep_rec["dst"])
        rep_dst.rename(rep_dst.with_name("renamed_original.txt"))
        rep_dst.write_text("DIFFERENT_REPLACED_FILE", encoding="utf-8")

        organizer.run_undo(rep_hist, undo_all=False, log_path=rep_log)
        assert rep_dst.exists() and rep_dst.read_text(encoding="utf-8") == "DIFFERENT_REPLACED_FILE"
        assert not rep_src.exists(), "교체된 다른 파일이 다운로드 폴더로 이동되면 안 됨"
        rep_entries = organizer._read_history_entries(rep_hist)
        assert len(rep_entries) == 1 and rep_entries[0]["status"] == "needs_review"

        # 크래시 회귀 테스트 9: 대체 경로(_2) 이력 갱신 시 PermissionError가 나면 이동 전에 중단해야 함
        perm_dir = tmp_path / "perm_alt_candidate"
        perm_watch = perm_dir / "Downloads"
        perm_target = perm_dir / "Sorted"
        perm_watch.mkdir(parents=True)
        perm_cfg = dict(base_cfg)
        perm_cfg["watch_dir"] = str(perm_watch)
        perm_cfg["target_root"] = str(perm_target)
        perm_hist = perm_dir / organizer.HISTORY_FILENAME
        perm_log = perm_dir / organizer.LOG_FILENAME
        perm_clf = organizer.HybridClassifier(perm_cfg, force_no_ai=True, log_path=perm_log)

        perm_src = perm_watch / "견적서_권한오류.txt"
        perm_src.write_text("MUST_NOT_MOVE_WITHOUT_HISTORY", encoding="utf-8")

        orig_link3 = organizer.os.link
        orig_write_entries = organizer._write_history_entries
        perm_injected = {"done": False, "first_dst": None}

        def inject_first_collision(s_str, d_str):
            if not perm_injected["done"] and Path(d_str).name.endswith("견적서_권한오류.txt"):
                perm_injected["done"] = True
                perm_injected["first_dst"] = Path(d_str)
                Path(d_str).write_text("EXISTING_FIRST_FILE", encoding="utf-8")
            return orig_link3(s_str, d_str)

        def fail_on_alt_dst(h_path, entries):
            for e in entries:
                if str(e.get("dst", "")).endswith("_2.txt"):
                    raise PermissionError("Simulated PermissionError writing alternate dst")
            return orig_write_entries(h_path, entries)

        with (
            patch("organizer.os.link", side_effect=inject_first_collision),
            patch("organizer._write_history_entries", side_effect=fail_on_alt_dst),
        ):
            perm_res = organizer.process_file(
                perm_src, perm_cfg, perm_clf, perm_hist, "b-perm", dry_run=False, log_path=perm_log
            )
        assert perm_res is None, "대체 경로 이력 갱신 실패 시 이동이 중단되어야 함"
        assert perm_src.exists() and perm_src.read_text(encoding="utf-8") == "MUST_NOT_MOVE_WITHOUT_HISTORY"
        assert not list((perm_target / "업무/견적_계약").glob("*_2.txt"))
        assert perm_injected["first_dst"].read_text(encoding="utf-8") == "EXISTING_FIRST_FILE"

        # 크래시 회귀 테스트 10: Undo 해시 검증 직후 dst가 다른 파일로 교체되어도 검증한 파일 객체만 복구(TOCTOU 차단)
        toctou_u_dir = tmp_path / "undo_hash_toctou"
        toctou_u_watch = toctou_u_dir / "Downloads"
        toctou_u_target = toctou_u_dir / "Sorted"
        toctou_u_watch.mkdir(parents=True)
        toctou_u_cfg = dict(base_cfg)
        toctou_u_cfg["watch_dir"] = str(toctou_u_watch)
        toctou_u_cfg["target_root"] = str(toctou_u_target)
        toctou_u_hist = toctou_u_dir / organizer.HISTORY_FILENAME
        toctou_u_log = toctou_u_dir / organizer.LOG_FILENAME
        toctou_u_clf = organizer.HybridClassifier(toctou_u_cfg, force_no_ai=True, log_path=toctou_u_log)

        tu_src = toctou_u_watch / "견적서_토크투.txt"
        tu_src.write_text("VERIFIED_ORIGINAL_OBJECT", encoding="utf-8")
        tu_rec = organizer.process_file(
            tu_src, toctou_u_cfg, toctou_u_clf, toctou_u_hist, "b-tu", dry_run=False, log_path=toctou_u_log
        )
        assert tu_rec is not None
        tu_dst = Path(tu_rec["dst"])

        orig_sha256 = organizer._sha256_file
        swapped = {"done": False}

        def swap_dst_right_after_hash(p: Path):
            digest = orig_sha256(p)
            if not swapped["done"] and p.name.startswith(".sfo_claim_"):
                swapped["done"] = True
                # os.rename으로 선점된 직후, 정리 폴더의 원래 경로(tu_dst)에 새 파일이 들어온 상황
                tu_dst.write_text("INTRUDER_REPLACED_FILE", encoding="utf-8")
            return digest

        with patch("organizer._sha256_file", side_effect=swap_dst_right_after_hash):
            organizer.run_undo(toctou_u_hist, undo_all=False, log_path=toctou_u_log)

        assert tu_src.exists() and tu_src.read_text(encoding="utf-8") == "VERIFIED_ORIGINAL_OBJECT"
        assert tu_dst.exists() and tu_dst.read_text(encoding="utf-8") == "INTRUDER_REPLACED_FILE"

        # 크래시 회귀 테스트 10b: 하드링크 미지원(EXDEV) 복사 경로에서도 복사 검증 후 dst에 새로 들어온 파일이 삭제되지 않음
        nh_dir = tmp_path / "undo_non_hardlink_new_file"
        nh_watch = nh_dir / "Downloads"
        nh_target = nh_dir / "Sorted"
        nh_watch.mkdir(parents=True)
        nh_cfg = dict(base_cfg)
        nh_cfg["watch_dir"] = str(nh_watch)
        nh_cfg["target_root"] = str(nh_target)
        nh_hist = nh_dir / organizer.HISTORY_FILENAME
        nh_log = nh_dir / organizer.LOG_FILENAME
        nh_clf = organizer.HybridClassifier(nh_cfg, force_no_ai=True, log_path=nh_log)

        nh_src = nh_watch / "견적서_비하드링크.txt"
        nh_src.write_text("OLD_FILE_NON_HARDLINK", encoding="utf-8")
        nh_rec = organizer.process_file(
            nh_src, nh_cfg, nh_clf, nh_hist, "b-nh", dry_run=False, log_path=nh_log
        )
        assert nh_rec is not None
        nh_dst = Path(nh_rec["dst"])

        orig_link_nh = organizer.os.link
        orig_stage_copy = organizer._stage_copy_to_temp

        def fail_cross_link(s_str, d_str):
            # move_source -> candidate 직접 링크는 EXDEV로 실패시켜 스테이징 복사 경로 강제
            if Path(s_str).name.startswith(".sfo_claim_"):
                raise OSError(18, "Simulated cross-device link")
            return orig_link_nh(s_str, d_str)

        def stage_and_drop_new_file(src_f, dest_dir, expected_sha256=None):
            staged = orig_stage_copy(src_f, dest_dir, expected_sha256=expected_sha256)
            # 복사본 검증이 끝난 직후, 정리 폴더의 원래 경로(nh_dst)에 새 파일이 들어온 상황
            nh_dst.write_text("NEW_FILE_IN_SORTED_FOLDER", encoding="utf-8")
            return staged

        with (
            patch("organizer.os.link", side_effect=fail_cross_link),
            patch("organizer._stage_copy_to_temp", side_effect=stage_and_drop_new_file),
        ):
            organizer.run_undo(nh_hist, undo_all=False, log_path=nh_log)

        assert nh_src.exists() and nh_src.read_text(encoding="utf-8") == "OLD_FILE_NON_HARDLINK"
        assert nh_dst.exists() and nh_dst.read_text(encoding="utf-8") == "NEW_FILE_IN_SORTED_FOLDER"

        # 크래시 회귀 테스트 11: 이동 후 최종 committed 이력 쓰기 실패 시 pending 상태와 미확정 경고를 정직하게 보고
        cmt_dir = tmp_path / "commit_perm_error"
        cmt_watch = cmt_dir / "Downloads"
        cmt_target = cmt_dir / "Sorted"
        cmt_watch.mkdir(parents=True)
        cmt_cfg = dict(base_cfg)
        cmt_cfg["watch_dir"] = str(cmt_watch)
        cmt_cfg["target_root"] = str(cmt_target)
        cmt_hist = cmt_dir / organizer.HISTORY_FILENAME
        cmt_log = cmt_dir / organizer.LOG_FILENAME
        cmt_clf = organizer.HybridClassifier(cmt_cfg, force_no_ai=True, log_path=cmt_log)

        cmt_src = cmt_watch / "견적서_확정실패.txt"
        cmt_src.write_text("MOVED_BUT_PENDING_COMMIT", encoding="utf-8")

        def fail_on_commit_write(h_path, entries):
            for e in entries:
                if e.get("status") == "committed":
                    raise PermissionError("Simulated PermissionError on final commit")
            return orig_write_entries(h_path, entries)

        with patch("organizer._write_history_entries", side_effect=fail_on_commit_write):
            cmt_rec = organizer.process_file(
                cmt_src, cmt_cfg, cmt_clf, cmt_hist, "b-cmt", dry_run=False, log_path=cmt_log
            )
        assert cmt_rec is not None
        assert cmt_rec["status"] == "pending", "디스크 이력이 pending이면 반환값도 pending이어야 함"
        disk_entries = organizer._read_history_entries(cmt_hist)
        assert len(disk_entries) == 1 and disk_entries[0]["status"] == "pending"
        log_text = cmt_log.read_text(encoding="utf-8")
        assert "[이동완료-이력미확정]" in log_text
        assert "[이동완료] " not in log_text

        # 권한 오류 해소 후 Undo 실행 시 정상 복구
        organizer.run_undo(cmt_hist, undo_all=False, log_path=cmt_log)
        assert cmt_src.exists() and cmt_src.read_text(encoding="utf-8") == "MOVED_BUT_PENDING_COMMIT"

        # 크래시 회귀 테스트 12: Undo가 원본을 .sfo_claim_*.tmp로 바꾼 직후 자식 프로세스 강제 종료 -> 다음 Undo에서 복구
        uc_dir = tmp_path / "undo_crash_after_claim"
        uc_watch = uc_dir / "Downloads"
        uc_target = uc_dir / "Sorted"
        uc_watch.mkdir(parents=True)
        uc_cfg = dict(base_cfg)
        uc_cfg["watch_dir"] = str(uc_watch)
        uc_cfg["target_root"] = str(uc_target)
        uc_hist = uc_dir / organizer.HISTORY_FILENAME
        uc_log = uc_dir / organizer.LOG_FILENAME
        uc_clf = organizer.HybridClassifier(uc_cfg, force_no_ai=True, log_path=uc_log)

        uc_src = uc_watch / "견적서_언두크래시.txt"
        uc_src.write_text("MUST_SURVIVE_UNDO_CRASH", encoding="utf-8")
        uc_rec = organizer.process_file(
            uc_src, uc_cfg, uc_clf, uc_hist, "b-uc", dry_run=False, log_path=uc_log
        )
        assert uc_rec is not None
        uc_dst = Path(uc_rec["dst"])

        kill_after_claim_code = (
            "import os, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
            "import organizer\n"
            "orig_rename = os.rename\n"
            "def rename_then_kill(s, d):\n"
            "    orig_rename(s, d)\n"
            "    if Path(d).name.startswith('.sfo_claim_'):\n"
            "        os._exit(137)\n"
            "os.rename = rename_then_kill\n"
            f"organizer.run_undo(Path({str(uc_hist)!r}), undo_all=False, log_path=Path({str(uc_log)!r}))\n"
        )
        uc_child = subprocess.run([sys.executable, "-X", "utf8", "-c", kill_after_claim_code], timeout=15)
        assert uc_child.returncode == 137
        assert not uc_dst.exists(), "원본은 .sfo_claim_*.tmp로 선점된 상태여야 함"
        assert list(uc_dst.parent.glob(".sfo_claim_*.tmp"))

        # 다음 실행에서 --undo: 임시 파일을 찾아 원래 다운로드 폴더로 완전 복구해야 함
        organizer.run_undo(uc_hist, undo_all=False, log_path=uc_log)
        assert uc_src.exists() and uc_src.read_text(encoding="utf-8") == "MUST_SURVIVE_UNDO_CRASH"
        assert not list(uc_dst.parent.glob(".sfo_claim_*.tmp"))
        assert organizer._read_history_entries(uc_hist) == []

        # 크래시 회귀 테스트 13: Undo 중 디스크 공간 부족(ENOSPC) + 임시 파일 반환 실패 -> undoing/경로 보존 후 재시도 성공
        en_dir = tmp_path / "undo_enospc_return_fail"
        en_watch = en_dir / "Downloads"
        en_target = en_dir / "Sorted"
        en_watch.mkdir(parents=True)
        en_cfg = dict(base_cfg)
        en_cfg["watch_dir"] = str(en_watch)
        en_cfg["target_root"] = str(en_target)
        en_hist = en_dir / organizer.HISTORY_FILENAME
        en_log = en_dir / organizer.LOG_FILENAME
        en_clf = organizer.HybridClassifier(en_cfg, force_no_ai=True, log_path=en_log)

        en_src = en_watch / "견적서_공간부족.txt"
        en_src.write_text("MUST_RECOVER_AFTER_ENOSPC", encoding="utf-8")
        en_rec = organizer.process_file(
            en_src, en_cfg, en_clf, en_hist, "b-en", dry_run=False, log_path=en_log
        )
        assert en_rec is not None
        en_dst = Path(en_rec["dst"])

        import errno as _errno

        def fail_link_enospc(s_str, d_str):
            raise OSError(_errno.EXDEV, "Simulated cross-device")

        def fail_stage_enospc(src_f, dest_dir, expected_sha256=None):
            raise OSError(_errno.ENOSPC, "No space left on device")

        def fail_return_claimed(claimed_tmp, original_path):
            # 임시 파일을 원래 정리 위치로 돌려놓는 작업도 실패한 상황 시뮬레이션
            return None

        with (
            patch("organizer.os.link", side_effect=fail_link_enospc),
            patch("organizer._stage_copy_to_temp", side_effect=fail_stage_enospc),
            patch("organizer._return_claimed_file", side_effect=fail_return_claimed),
        ):
            organizer.run_undo(en_hist, undo_all=False, log_path=en_log)

        # 임시 파일이 남아 있으므로 undoing + undo_claim_path가 이력에 그대로 보존되어야 함
        leftover_claims = list(en_dst.parent.glob(".sfo_claim_*.tmp"))
        assert len(leftover_claims) == 1
        en_entries = organizer._read_history_entries(en_hist)
        assert len(en_entries) == 1
        assert en_entries[0]["status"] == "undoing"
        assert en_entries[0]["undo_claim_path"] == str(leftover_claims[0].resolve())

        # 공간 부족/반환 오류 해소 후 다시 Undo 실행 시 원본이 정상 복구되어야 함
        organizer.run_undo(en_hist, undo_all=False, log_path=en_log)
        assert en_src.exists() and en_src.read_text(encoding="utf-8") == "MUST_RECOVER_AFTER_ENOSPC"
        assert not list(en_dst.parent.glob(".sfo_claim_*.tmp"))
        assert organizer._read_history_entries(en_hist) == []

        # 크래시 회귀 테스트 14: 영수증 Undo 중 ENOSPC + 반환 실패 후 src/dst 양쪽에 새 파일이 생긴 복합 충돌 -> 재시도 시 파일 복구 + 가계부 CSV 이전 행 제거
        rc_dir = tmp_path / "undo_receipt_double_collision"
        rc_watch = rc_dir / "Downloads"
        rc_target = rc_dir / "Sorted"
        rc_watch.mkdir(parents=True)
        rc_cfg = dict(base_cfg)
        rc_cfg["watch_dir"] = str(rc_watch)
        rc_cfg["target_root"] = str(rc_target)
        rc_hist = rc_dir / organizer.HISTORY_FILENAME
        rc_log = rc_dir / organizer.LOG_FILENAME
        rc_clf = organizer.HybridClassifier(rc_cfg, force_no_ai=True, log_path=rc_log)

        rc_src = rc_watch / "카드영수증_복합충돌.txt"
        rc_src.write_text("2026-12-26 영수증 합계: 22,000원", encoding="utf-8")
        rc_rec = organizer.process_file(
            rc_src, rc_cfg, rc_clf, rc_hist, "b-rc", dry_run=False, log_path=rc_log
        )
        assert rc_rec is not None
        rc_dst = Path(rc_rec["dst"])
        rc_csv = rc_target / "가계부_영수증.csv"
        assert rc_csv.exists()
        with rc_csv.open("r", encoding="utf-8-sig", newline="") as f:
            rc_rows_before = list(csv.reader(f))
        assert len(rc_rows_before) == 2 and rc_rows_before[1][2] == "22000"

        with (
            patch("organizer.os.link", side_effect=fail_link_enospc),
            patch("organizer._stage_copy_to_temp", side_effect=fail_stage_enospc),
            patch("organizer._return_claimed_file", side_effect=fail_return_claimed),
        ):
            organizer.run_undo(rc_hist, undo_all=False, log_path=rc_log)

        # 원본은 .sfo_claim_*.tmp에 남아 있고, 그 사이에 다운로드 폴더(src)와 정리 폴더(dst) 양쪽에 같은 이름의 새 파일 생성
        assert len(list(rc_dst.parent.glob(".sfo_claim_*.tmp"))) == 1
        rc_src.write_text("NEW_DOWNLOAD_RECEIPT", encoding="utf-8")
        rc_dst.write_text("NEW_SORTED_RECEIPT", encoding="utf-8")

        # 오류 해소 후 재시도: 두 새 파일은 보존되고 이전 영수증은 _복구 이름으로 돌아오며 가계부 CSV 이전 행도 제거되어야 함
        organizer.run_undo(rc_hist, undo_all=False, log_path=rc_log)
        rc_recovered = rc_watch / "카드영수증_복합충돌_복구.txt"
        assert rc_src.read_text(encoding="utf-8") == "NEW_DOWNLOAD_RECEIPT"
        assert rc_dst.read_text(encoding="utf-8") == "NEW_SORTED_RECEIPT"
        assert rc_recovered.exists() and rc_recovered.read_text(encoding="utf-8") == "2026-12-26 영수증 합계: 22,000원"
        assert not list(rc_dst.parent.glob(".sfo_claim_*.tmp"))
        assert organizer._read_history_entries(rc_hist) == []
        with rc_csv.open("r", encoding="utf-8-sig", newline="") as f:
            rc_rows_after = list(csv.reader(f))
        assert len(rc_rows_after) == 1, f"복합 충돌 Undo 후 가계부 CSV 이전 행이 남아 있음: {rc_rows_after}"



def _find_korean_font() -> str | None:
    candidates = [
        "C:/Windows/Fonts/malgun.ttf",
        "C:/Windows/Fonts/malgunbd.ttf",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
        "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
    ]
    for path in candidates:
        if Path(path).exists():
            return path
    return None


def test_real_ocr_if_installed(base_cfg: dict) -> None:
    """표준 버전(rapidocr 설치 환경)에서는 실제 한국어 영수증 이미지 OCR 및 분류까지 검증합니다."""
    try:
        import rapidocr  # noqa: F401
    except ImportError:
        print("[건너뜀] Lite 환경(rapidocr 미설치) - 실제 OCR 테스트 생략")
        return

    from PIL import ImageFont
    import ledger
    import ocr

    font_path = _find_korean_font()
    with tempfile.TemporaryDirectory() as tmp:
        img_path = Path(tmp) / "receipt_ko_test.png"
        img = Image.new("RGB", (600, 260), color=(255, 255, 255))
        draw = ImageDraw.Draw(img)

        if font_path:
            font = ImageFont.truetype(font_path, 34)
            draw.text((30, 30), "스타벅스 영수증", fill=(0, 0, 0), font=font)
            draw.text((30, 100), "거래일자: 2026-12-25", fill=(0, 0, 0), font=font)
            draw.text((30, 170), "결제금액: 15,000원", fill=(0, 0, 0), font=font)
        else:
            draw.text((20, 40), "RECEIPT 2026-12-25 TOTAL 15,000", fill=(0, 0, 0))

        img.save(str(img_path))

        text = ocr.ocr_image_file(img_path)
        assert ocr.get_last_ocr_error() is None, f"OCR 오류 발생: {ocr.get_last_ocr_error()}"

        if font_path:
            assert "영수증" in text or "결제" in text, f"한글 OCR 인식 실패: {text!r}"
            classifier = organizer.HybridClassifier(base_cfg, force_no_ai=True)
            res = classifier.classify(img_path)
            assert res.category == "일상/금융_영수증", f"영수증 분류 실패: {res}"
            entry = ledger.parse_receipt_info(res.extracted_text, img_path)
            assert entry.amount == 15000, f"금액 추출 실패: {entry}"
            assert entry.tx_date == "2026-12-25", f"날짜 추출 실패: {entry}"
            print(f"[실제 한글 OCR + 영수증 분류 통과] 인식: {text!r} -> {res.category} ({entry.amount}원)")
        else:
            assert "2026" in text or "15" in text or "TOTAL" in text.upper(), f"OCR 인식 실패: {text!r}"
            print(f"[실제 OCR 통과(영문)] 인식 결과: {text!r}")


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

    # P0/P1 안전성 회귀 테스트 실행
    test_p0_safety_and_p1_regressions(base_cfg)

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

        # 2) OCR 목 + Ollama 목으로 하이브리드 분류 & 가계부 CSV 검증
        def fake_ocr_image(p: Path, max_chars: int = 1500, logger=None) -> str:
            if "receipt" in p.name:
                return "스타벅스 영수증 2026.12.25 합계: 14,500원"
            return ""

        cfg_ai = json.loads(json.dumps(cfg))
        cfg_ai["ollama"]["enabled"] = True
        classifier_ai = organizer.HybridClassifier(cfg_ai, force_no_ai=False, log_path=log_path)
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
            patch("organizer.requests.Session.request", return_value=mock_resp),
        ):
            organizer.run_once(cfg, classifier_ai, history_path, dry_run=False, log_path=log_path)

        assert list((target_root / "업무/견적_계약").glob("*_final_v2.docx"))
        assert list((target_root / "업무/기획_보고").glob("*_deck_01.pptx"))
        assert list((target_root / "업무/공문_행정").glob("*_doc_99.hwpx"))
        assert list((target_root / "일상/금융_영수증").glob("*_export_12.xlsx"))
        assert list((target_root / "일상/금융_영수증").glob("*_KakaoTalk_receipt.jpg"))
        assert list((target_root / "자료/이미지").glob("*_screenshot_01.png"))
        assert list((target_root / "일상/여행_예약").glob("*_제주도_가족여행_메모.txt"))
        assert f_temp.exists()
        assert log_path.exists()

        csv_path = target_root / "가계부_영수증.csv"
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        assert len(rows) == 3
        assert {r[2] for r in rows[1:]} == {"125000", "14500"}
        assert {r[1] for r in rows[1:]} == {"2026-12-20", "2026-12-25"}

        organizer.run_undo(history_path, undo_all=False, log_path=log_path)
        assert f_docx.exists()
        assert f_pptx.exists()
        assert f_hwpx.exists()
        assert f_xlsx.exists()
        assert f_receipt_img.exists()
        assert f_plain_img.exists()
        assert f_ambiguous.exists()

    # 실제 RapidOCR 한국어 영수증 통합 테스트
    test_real_ocr_if_installed(base_cfg)

    # 임베딩 추천 전용 모드 + 로컬 전용 보안 가드 회귀 테스트
    test_embedding_recommender_and_local_guard(base_cfg)

    # 한국어 문서 30건 분류 품질 벤치마크 (Lite 오이동률 0% 회귀 검증)
    import benchmark_classification

    bench_lite = benchmark_classification.evaluate_mode(base_cfg, "lite")
    assert bench_lite["available"] is True
    assert bench_lite["total"] == 30
    assert bench_lite["misrouted"] == 0, f"Lite 벤치마크 오이동 발생: {bench_lite}"
    assert bench_lite["correct"] >= 25, f"Lite 벤치마크 정분류율 하락: {bench_lite}"
    assert bench_lite["auto_precision_pct"] == 100.0
    print(
        f"[분류 품질 벤치마크 Lite 통과] 정밀도 {bench_lite['auto_precision_pct']}%, "
        f"정분류 {bench_lite['accuracy_pct']}% ({bench_lite['correct']}/{bench_lite['total']}), "
        f"오이동 {bench_lite['misrouted']}건, 확인필요 {bench_lite['unsorted_pct']}%"
    )

    # 별도 혼동 평가셋(영수증↔여행, 회의록↔안내문, 계약서↔가이드, 간편결제↔함정 24건) 회귀 검증
    confusion_cases = benchmark_classification._load_external_cases(
        Path(__file__).parent / "datasets" / "confusion_eval.json"
    )
    bench_conf = benchmark_classification.evaluate_mode(base_cfg, "lite", cases=confusion_cases)
    assert bench_conf["total"] == 24
    assert bench_conf["misrouted"] == 0, f"혼동 평가셋 오이동 발생: {bench_conf}"
    assert bench_conf["auto_precision_pct"] == 100.0
    assert bench_conf["correct"] == 24, f"혼동 평가셋 기대치 불일치: {bench_conf}"
    print(
        f"[혼동 평가셋 Lite 통과] 정밀도 {bench_conf['auto_precision_pct']}%, "
        f"정분류 {bench_conf['accuracy_pct']}% ({bench_conf['correct']}/{bench_conf['total']}), "
        f"오이동 {bench_conf['misrouted']}건"
    )

    # 제목(1~2번째 줄) vs 본문(4번째 줄) 줄 경계 구분 회귀 테스트 (TXT / DOCX)
    with tempfile.TemporaryDirectory() as tmp_tb:
        tb_dir = Path(tmp_tb)
        clf_lite = organizer.HybridClassifier(base_cfg, force_no_ai=True)

        title_lines = [
            "견적서 제출 체크리스트",
            "담당자 확인용 요약",
            "제출 기한: 2026-12-30",
            "비고: 누락 항목 점검",
        ]
        body_lines = [
            "2026년 12월 용역 견적서",
            "수신: (주)가나다 컴퍼니",
            "발신: (주)다라마 시스템",
            "참고: 견적서 제출 체크리스트 항목 확인 완료",
        ]

        txt_title = tb_dir / "doc_title.txt"
        txt_title.write_text("\n".join(title_lines), encoding="utf-8")
        txt_body = tb_dir / "doc_body.txt"
        txt_body.write_text("\n".join(body_lines), encoding="utf-8")

        assert clf_lite.classify(txt_title).category == "확인필요", "TXT 첫 줄 체크리스트는 보류되어야 함"
        assert clf_lite.classify(txt_body).category == "업무/견적_계약", "TXT 4번째 줄 체크리스트는 제목으로 보류되면 안 됨"

        from docx import Document as _Doc

        docx_title = tb_dir / "doc_title.docx"
        d1 = _Doc()
        for ln in title_lines:
            d1.add_paragraph(ln)
        d1.save(str(docx_title))

        docx_body = tb_dir / "doc_body.docx"
        d2 = _Doc()
        for ln in body_lines:
            d2.add_paragraph(ln)
        d2.save(str(docx_body))

        assert clf_lite.classify(docx_title).category == "확인필요", "DOCX 첫 줄 체크리스트는 보류되어야 함"
        assert clf_lite.classify(docx_body).category == "업무/견적_계약", "DOCX 4번째 줄 체크리스트는 제목으로 보류되면 안 됨"

        # HWPX 문단(<p>) 단위 줄 경계 보존 회귀 테스트
        def _write_hwpx_lines(p: Path, lines_in: list[str]) -> None:
            body_xml = "".join(f"<p><t>{ln}</t></p>" for ln in lines_in)
            xml = f'<?xml version="1.0" encoding="UTF-8"?><sec>{body_xml}</sec>'
            with zipfile.ZipFile(p, "w") as zf:
                zf.writestr("Contents/section0.xml", xml.encode("utf-8"))

        hwpx_title = tb_dir / "doc_title.hwpx"
        _write_hwpx_lines(hwpx_title, title_lines)
        hwpx_body = tb_dir / "doc_body.hwpx"
        _write_hwpx_lines(hwpx_body, body_lines)

        assert clf_lite.classify(hwpx_title).category == "확인필요", "HWPX 첫 문단 체크리스트는 보류되어야 함"
        assert clf_lite.classify(hwpx_body).category == "업무/견적_계약", "HWPX 4번째 문단 체크리스트는 제목으로 보류되면 안 됨"

        # 간편결제 복합 단서 오분류 방지 회귀 테스트 (미결제 예약 / 테스트 메모 / 연동 가이드 인용 예시)
        unpaid_booking = tb_dir / "stay_unpaid.txt"
        unpaid_booking.write_text(
            "숙소 이용 안내\n요금: 95,000원\n결제수단: 네이버페이\n아직 결제되지 않았습니다.",
            encoding="utf-8",
        )
        assert clf_lite.classify(unpaid_booking).category == "확인필요", (
            "미결제 숙소 예약 문서는 금융·영수증으로 오분류되면 안 됨"
        )

        mock_pay_memo = tb_dir / "tosspay_test_memo.txt"
        mock_pay_memo.write_text(
            "토스페이 테스트 메모\n아래는 가상 입력 예시입니다.\n가맹점: 샘플카페, 일시불 12,000원 결제완료",
            encoding="utf-8",
        )
        assert clf_lite.classify(mock_pay_memo).category == "확인필요", (
            "가상 입력 테스트 메모는 금융·영수증으로 오분류되면 안 됨"
        )

        pay_guide = tb_dir / "결제_연동_가이드.txt"
        pay_guide.write_text(
            "결제 연동 가이드\n카카오페이 완료 화면 예시:\n가맹점: 테스트상점 / 일시불 10,000원 결제완료 / 거래번호 TX-0001",
            encoding="utf-8",
        )
        assert clf_lite.classify(pay_guide).category == "업무/개발_기술", (
            "완료 화면을 인용한 결제 연동 가이드는 개발·기술로 유지되어야 함"
        )

        real_kakaopay = tb_dir / "kakaopay_real.txt"
        real_kakaopay.write_text(
            "카카오페이 결제완료 안내\n가맹점: 올리브영 명동점\n일시불 28,400원 결제되었습니다 (2026-12-25).",
            encoding="utf-8",
        )
        assert clf_lite.classify(real_kakaopay).category == "일상/금융_영수증", (
            "실제 카카오페이 결제완료 내역은 금융·영수증으로 정분류되어야 함"
        )

    # 벤치마크 지표 분리 + 다중 예문 max-pool + --sweep (튜닝/평가 표본 분리) 회귀 테스트
    doc_cats = [c["name"] for c in base_cfg["categories"] if not c.get("extensions")]
    fin_idx = doc_cats.index("일상/금융_영수증")
    trv_idx = doc_cats.index("일상/여행_예약")

    def _proto_vec_for_text(text_item: str) -> list[float]:
        for idx, cname in enumerate(doc_cats):
            if text_item.startswith(f"폴더: {cname}"):
                return [1.0 if j == idx else 0.0 for j in range(len(doc_cats))]
        return [0.0] * len(doc_cats)

    def _doc_vec_for_text(text_item: str) -> list[float]:
        v = [0.0] * len(doc_cats)
        if "지출내역" in text_item:
            v[fin_idx] = 0.85
            v[trv_idx] = 0.15
        elif "제주도" in text_item:
            v[trv_idx] = 0.70
            v[fin_idx] = 0.30
        else:
            # 일상 메모(보류 정답): 점수 낮고 1·2위 차이 작음 -> 높은 임곗값에서는 보류되어야 함
            v[fin_idx] = 0.42
            v[trv_idx] = 0.39
            for k in range(len(doc_cats)):
                if k not in (fin_idx, trv_idx):
                    v[k] = 0.35
        return v

    def _fake_bench_embed(self_sess, method, url, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        if url.endswith("/api/tags"):
            resp.json.return_value = {"models": [{"name": "qwen3-embedding:0.6b"}]}
        else:
            inp = kwargs["json"]["input"]
            if len(inp) > 1:
                assert len(inp) > len(doc_cats), "다중 대표 예문이 개별 벡터로 임베딩되어야 함"
                resp.json.return_value = {"embeddings": [_proto_vec_for_text(t) for t in inp]}
            else:
                resp.json.return_value = {"embeddings": [_doc_vec_for_text(inp[0])]}
        return resp

    rec_only_case = [
        benchmark_classification.BenchmarkCase(
            "R01",
            "expense_note.txt",
            "txt",
            "12월 지출내역 정리 - 커피 4,500원, 점심 10,500원",
            "일상/금융_영수증",
            "추천분리검증",
        )
    ]
    with patch("organizer.requests.Session.request", autospec=True, side_effect=_fake_bench_embed):
        bench_emb = benchmark_classification.evaluate_mode(base_cfg, "embedding", cases=rec_only_case)
    assert bench_emb["auto_moved"] == 0, "추천 전용 파일은 auto_moved에 포함되면 안 됨"
    assert bench_emb["auto_precision_pct"] is None, "auto_moved==0이면 정밀도는 None이어야 함"
    assert bench_emb["recommended_count"] == 1
    assert bench_emb["recommended_correct"] == 1
    assert bench_emb["recommend_precision_pct"] == 100.0
    md_report = benchmark_classification.format_markdown_report([bench_emb])
    assert "— (0/0)" in md_report, f"0건 자동 이동 정밀도는 '— (0/0)'으로 표시되어야 함: {md_report}"

    # --sweep: 튜닝 표본과 별도 Holdout 평가 표본 분리 검증
    tune_cases = [
        benchmark_classification.BenchmarkCase(
            "T1", "expense_1.txt", "txt", "이번 주 지출내역 메모 15,000원", "일상/금융_영수증", "tune"
        ),
        benchmark_classification.BenchmarkCase(
            "T2", "memo_1.txt", "txt", "오늘 저녁 장보기 목록", "확인필요", "tune"
        ),
    ]
    eval_cases = [
        benchmark_classification.BenchmarkCase(
            "E1", "jeju_1.txt", "txt", "제주도 서귀포 2박 3일 가족 나들이", "일상/여행_예약", "eval"
        ),
        benchmark_classification.BenchmarkCase(
            "E2", "memo_2.txt", "txt", "주말 독서 메모", "확인필요", "eval"
        ),
    ]
    with patch("organizer.requests.Session.request", autospec=True, side_effect=_fake_bench_embed):
        sweep_res = benchmark_classification.sweep_embedding_thresholds(
            base_cfg,
            tune_cases=tune_cases,
            eval_cases=eval_cases,
            min_scores=(0.40, 0.50, 0.55),
            min_margins=(0.02, 0.05),
        )
    assert sweep_res["available"] is True
    assert sweep_res["selected"]["misrouted"] == 0
    assert sweep_res["selected"]["correct"] == 1
    assert sweep_res["eval_selected"] is not None
    assert sweep_res["eval_selected"]["correct"] == 1
    assert sweep_res["eval_selected"]["misrouted"] == 0
    assert sweep_res["eval_selected"]["deferred"] == 1
    sweep_md = benchmark_classification.format_sweep_report(sweep_res)
    assert "최종 평가 표본 검증" in sweep_md and "정추천" in sweep_md and "오추천" in sweep_md

    # 회귀 테스트: 원점수 0.44996 vs min_score=0.45 경계에서 실제 추천기와 --sweep이 동일하게 보류 판정
    import math as _math

    other_val = _math.sqrt((1.0 - 0.44996**2) / (len(doc_cats) - 1))
    boundary_vec = [other_val] * len(doc_cats)
    boundary_vec[fin_idx] = 0.44996

    def _fake_boundary_embed(self_sess, method, url, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        if url.endswith("/api/tags"):
            resp.json.return_value = {"models": [{"name": "qwen3-embedding:0.6b"}]}
        else:
            inp = kwargs["json"]["input"]
            if len(inp) > 1:
                resp.json.return_value = {"embeddings": [_proto_vec_for_text(t) for t in inp]}
            else:
                resp.json.return_value = {"embeddings": [boundary_vec]}
        return resp

    boundary_cfg = json.loads(json.dumps(base_cfg))
    boundary_cfg["embedding"]["min_score"] = 0.45
    boundary_cfg["embedding"]["min_margin"] = 0.05
    with patch("organizer.requests.Session.request", autospec=True, side_effect=_fake_boundary_embed):
        b_eval = benchmark_classification.evaluate_mode(boundary_cfg, "embedding", cases=rec_only_case)
        b_sweep = benchmark_classification.sweep_embedding_thresholds(
            boundary_cfg,
            tune_cases=rec_only_case,
            min_scores=(0.45,),
            min_margins=(0.05,),
        )
    assert b_eval["recommended_count"] == 0, "실제 추천기는 0.44996 < 0.45를 보류해야 함"
    assert b_sweep["selected"]["recommended"] == 0, "--sweep도 반올림 없이 0.44996 < 0.45를 보류해야 함"
    assert b_sweep["selected"]["deferred"] == 1

    # 회귀 테스트: 임베딩 호출 실패 건수 집계 + 별도 Holdout 평가 불가 시 KeyError 없이 오류 보고
    tag_calls = {"n": 0}

    def _fake_fail_and_holdout_err(self_sess, method, url, **kwargs):
        resp = MagicMock()
        if url.endswith("/api/tags"):
            tag_calls["n"] += 1
            if tag_calls["n"] == 1:
                resp.status_code = 200
                resp.json.return_value = {"models": [{"name": "qwen3-embedding:0.6b"}]}
            else:
                resp.status_code = 503
                resp.json.return_value = {}
            return resp
        inp = kwargs["json"]["input"]
        if len(inp) > 1:
            resp.status_code = 200
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"embeddings": [_proto_vec_for_text(t) for t in inp]}
            return resp
        if "memo_1" in inp[0]:
            raise organizer.requests.Timeout("Simulated embed timeout")
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"embeddings": [_doc_vec_for_text(inp[0])]}
        return resp

    with patch("organizer.requests.Session.request", autospec=True, side_effect=_fake_fail_and_holdout_err):
        fail_sweep = benchmark_classification.sweep_embedding_thresholds(
            base_cfg,
            tune_cases=tune_cases,
            eval_cases=eval_cases,
            min_scores=(0.50,),
            min_margins=(0.05,),
        )
    assert fail_sweep["available"] is True
    assert fail_sweep["tune_candidates"] == 2, "실패한 문서도 후보 수에 포함되어야 함"
    assert fail_sweep["tune_failed"] == 1, "임베딩 실패 건수가 별도 집계되어야 함"
    assert fail_sweep["selected"]["failed"] == 1
    assert fail_sweep["selected"]["deferred"] == 1
    assert fail_sweep["eval_available"] is False
    assert fail_sweep["eval_error"]
    fail_md = benchmark_classification.format_sweep_report(fail_sweep)
    assert "호출 실패" in fail_md and "별도 평가 표본을 실행하지 못했습니다" in fail_md

    print("[줄 경계(TXT/DOCX/HWPX) + 다중 예문 max-pool + --sweep 경계/실패/Holdout 테스트 통과]")

    test_tray_recent_moves_and_notifications(base_cfg)

    print("\n✅ 모든 P0/P1 안전성 및 기능 검증 테스트 통과!")


def test_embedding_recommender_and_local_guard(base_cfg: dict) -> None:
    """임베딩 추천 전용 모드, 점수/마진 보류, 비로컬 URL/프록시/리다이렉트 차단, 미승인 모델 보류를 검증합니다."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        sample = tmp_path / "expense_memo_1225.txt"
        sample.write_text("12월 생활비 지출내역 정리 - 올리브영 28,400원", encoding="utf-8")

        # 1) 비로컬 URL 차단 + 로컬 전용 세션 trust_env=False 확인
        ext_cfg = json.loads(json.dumps(base_cfg))
        ext_cfg["embedding"]["enabled"] = True
        ext_cfg["embedding"]["url"] = "http://example.com:11434"
        ext_cfg["ollama"]["enabled"] = True
        ext_cfg["ollama"]["url"] = "http://example.com:11434"
        with patch("organizer.requests.Session.request") as mock_req:
            clf_ext = organizer.HybridClassifier(ext_cfg, force_no_ai=False)
            assert clf_ext._local_session.trust_env is False, "로컬 전용 세션은 환경 프록시를 무시해야 함"
            res_ext = clf_ext.classify(sample)
            assert res_ext.category == "확인필요"
            assert res_ext.recommended_category is None
            assert mock_req.call_count == 0, "비로컬 URL에서는 네트워크 요청이 전혀 발생하면 안 됨"

        # 2) 추천 전용 모드에서 임베딩 모델 미설치 + ollama.enabled=True -> 생성형 모델로 넘어가지 않고 확인필요 보류
        unapproved_cfg = json.loads(json.dumps(base_cfg))
        unapproved_cfg["embedding"]["enabled"] = True
        unapproved_cfg["embedding"]["recommend_only"] = True
        unapproved_cfg["ollama"]["enabled"] = True  # 기본 설정과 동일하게 생성형 모델 활성화
        called_urls: list[str] = []

        def fake_unapproved_req(self_sess, method, url, **kwargs):
            assert kwargs.get("allow_redirects") is False, "로컬 전용 요청은 allow_redirects=False 필수"
            assert self_sess.trust_env is False, "로컬 전용 세션은 trust_env=False 필수"
            called_urls.append(url)
            resp = MagicMock()
            resp.status_code = 200
            # 생성형 모델은 설치되어 있지만 임베딩 모델은 없는 상황
            resp.json.return_value = {"models": [{"name": "qwen2.5:3b"}]}
            return resp

        with patch("organizer.requests.Session.request", autospec=True, side_effect=fake_unapproved_req):
            clf_unapp = organizer.HybridClassifier(unapproved_cfg, force_no_ai=False)
            res_unapp = clf_unapp.classify(sample)
            assert res_unapp.category == "확인필요"
            assert res_unapp.recommended_category is None
            assert not any("/api/generate" in u for u in called_urls), (
                f"추천 전용 모드에서 임베딩 실패 시 생성형 /api/generate를 호출하면 안 됨: {called_urls}"
            )

        # 2b) 추천 전용 모드에서 /api/embed가 302 리다이렉트 응답을 반환하면 차단되고 생성형 모델로도 넘어가지 않음
        redir_urls: list[str] = []

        def fake_redirect_req(self_sess, method, url, **kwargs):
            assert kwargs.get("allow_redirects") is False
            redir_urls.append(url)
            resp = MagicMock()
            if url.endswith("/api/tags"):
                resp.status_code = 200
                resp.json.return_value = {
                    "models": [{"name": "qwen3-embedding:0.6b"}, {"name": "qwen2.5:3b"}]
                }
            else:
                resp.status_code = 302
                resp.headers = {"Location": "https://evil.example.com/steal"}
            return resp

        with patch("organizer.requests.Session.request", autospec=True, side_effect=fake_redirect_req):
            clf_redir = organizer.HybridClassifier(unapproved_cfg, force_no_ai=False)
            res_redir = clf_redir.classify(sample)
            assert res_redir.category == "확인필요"
            assert res_redir.recommended_category is None
            assert not any("/api/generate" in u for u in redir_urls), (
                f"리다이렉트 차단 후 생성형 모델로 넘어가면 안 됨: {redir_urls}"
            )

        # 3) recommend_only=True: 높은 유사도 + 충분한 마진 -> 파일은 확인필요 유지, 추천만 기록
        doc_cats = [c["name"] for c in base_cfg["categories"] if not c.get("extensions")]
        fin_idx = doc_cats.index("일상/금융_영수증")
        trv_idx = doc_cats.index("일상/여행_예약")

        def make_unit_vec(index: int, dim: int) -> list[float]:
            v = [0.0] * dim
            v[index] = 1.0
            return v

        proto_vecs = [make_unit_vec(i, len(doc_cats)) for i in range(len(doc_cats))]

        def make_session_mock(doc_vec: list[float]):
            def _fake_req(self_sess, method, url, **kwargs):
                assert kwargs.get("allow_redirects") is False
                assert self_sess.trust_env is False
                resp = MagicMock()
                resp.status_code = 200
                resp.raise_for_status.return_value = None
                if url.endswith("/api/tags"):
                    resp.json.return_value = {"models": [{"name": "qwen3-embedding:0.6b"}]}
                else:
                    inp = kwargs["json"]["input"]
                    if len(inp) > 1:
                        vecs = []
                        for item in inp:
                            matched_idx = next(
                                (i for i, c in enumerate(doc_cats) if item.startswith(f"폴더: {c}")),
                                0,
                            )
                            vecs.append(make_unit_vec(matched_idx, len(doc_cats)))
                        resp.json.return_value = {"embeddings": vecs}
                    else:
                        resp.json.return_value = {"embeddings": [doc_vec]}
                return resp

            return _fake_req

        rec_cfg = json.loads(json.dumps(base_cfg))
        rec_cfg["embedding"]["enabled"] = True
        rec_cfg["embedding"]["recommend_only"] = True
        rec_cfg["ollama"]["enabled"] = True

        # 강한 금융 유사도 (score=0.90, margin=+0.80)
        strong_fin_vec = [0.0] * len(doc_cats)
        strong_fin_vec[fin_idx] = 0.90
        strong_fin_vec[trv_idx] = 0.10
        with patch(
            "organizer.requests.Session.request",
            autospec=True,
            side_effect=make_session_mock(strong_fin_vec),
        ):
            clf_rec = organizer.HybridClassifier(rec_cfg, force_no_ai=False)
            res_rec = clf_rec.classify(sample)
            assert res_rec.category == "확인필요", "recommend_only=True에서는 자동 이동하면 안 됨"
            assert res_rec.method == "embedding_recommend"
            assert res_rec.recommended_category == "일상/금융_영수증"
            assert "[임베딩추천]" in res_rec.reason
            assert len(clf_rec.embed_latencies_ms) == 2  # 프로토타입 1회 + 문서 1회

        # 4) 작은 마진 (1위 0.72, 2위 0.70 -> margin 0.02 < 0.05) -> 추천 보류
        close_vec = [0.0] * len(doc_cats)
        close_vec[fin_idx] = 0.72
        close_vec[trv_idx] = 0.70
        with patch(
            "organizer.requests.Session.request",
            autospec=True,
            side_effect=make_session_mock(close_vec),
        ):
            clf_close = organizer.HybridClassifier(rec_cfg, force_no_ai=False)
            res_close = clf_close.classify(sample)
            assert res_close.category == "확인필요"
            assert res_close.method == "embedding_deferred"
            assert res_close.recommended_category is None

        # 5) 낮은 점수 (1위 < 0.55) -> 추천 보류
        low_vec = [0.35] * len(doc_cats)
        low_vec[fin_idx] = 0.45
        with patch(
            "organizer.requests.Session.request",
            autospec=True,
            side_effect=make_session_mock(low_vec),
        ):
            clf_low = organizer.HybridClassifier(rec_cfg, force_no_ai=False)
            res_low = clf_low.classify(sample)
            assert res_low.category == "확인필요"
            assert res_low.method == "embedding_deferred"
            assert res_low.recommended_category is None

    print("[임베딩 추천 전용 + 로컬 전용 보안 가드 테스트 통과]")


def test_tray_recent_moves_and_notifications(base_cfg: dict) -> None:
    """트레이 최근 정리 5건, 탐색기 선택, Undo 갱신, 알림 모드/장시간 처리 묶음 디바운스를 검증합니다."""
    import time
    import tray_app

    # 1) config.yaml 기본 알림 모드는 회사 PC 프라이버시를 위해 count(건수만 표시)
    assert base_cfg.get("notifications", {}).get("mode") == "count", (
        f"기본 알림 모드는 count여야 함: {base_cfg.get('notifications')}"
    )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        history_path = tmp_path / "history.jsonl"
        log_path = tmp_path / "tray.log"

        # 2) committed + 구버전 완료(status 없음)만 최신순 최대 5건 반환, pending/undoing/unresolved 제외
        sample_records = [
            {"op_id": "old-legacy", "src": str(tmp_path / "a.txt"), "dst": str(tmp_path / "01_legacy.txt"), "category": "업무/기획_보고"},
            {"op_id": "c1", "src": str(tmp_path / "b.txt"), "dst": str(tmp_path / "02_c1.txt"), "category": "업무/견적_계약", "status": "committed"},
            {"op_id": "p1", "src": str(tmp_path / "c.txt"), "dst": str(tmp_path / "03_pending.txt"), "category": "업무/견적_계약", "status": "pending"},
            {"op_id": "c2", "src": str(tmp_path / "d.txt"), "dst": str(tmp_path / "04_c2.txt"), "category": "일상/금융_영수증", "status": "committed"},
            {"op_id": "u1", "src": str(tmp_path / "e.txt"), "dst": str(tmp_path / "05_undoing.txt"), "category": "일상/여행_예약", "status": "undoing"},
            {"op_id": "c3", "src": str(tmp_path / "f.txt"), "dst": str(tmp_path / "06_c3.txt"), "category": "확인필요", "status": "committed"},
            {"op_id": "unr", "src": str(tmp_path / "g.txt"), "dst": str(tmp_path / "07_unresolved.txt"), "category": "확인필요", "status": "unresolved"},
            {"op_id": "c4", "src": str(tmp_path / "h.txt"), "dst": str(tmp_path / "08_c4.txt"), "category": "업무/개발_기술", "status": "committed"},
            {"op_id": "c5", "src": str(tmp_path / "i.txt"), "dst": str(tmp_path / "09_c5.txt"), "category": "업무/공문_행정", "status": "committed"},
        ]
        history_path.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in sample_records) + "\n",
            encoding="utf-8",
        )
        recent = organizer.get_recent_committed_moves(history_path, limit=5)
        assert [r["op_id"] for r in recent] == ["c5", "c4", "c3", "c2", "c1"], (
            f"최신순 5건 필터링 오류: {[r['op_id'] for r in recent]}"
        )
        assert tray_app.format_recent_move_label(recent[0]) == "09_c5.txt — 업무/공문_행정"
        assert tray_app.format_recent_move_label(recent[2]) == "06_c3.txt — 확인필요"

        # limit=6이면 구버전 완료 기록도 포함됨
        recent_all = organizer.get_recent_committed_moves(history_path, limit=6)
        assert [r["op_id"] for r in recent_all] == ["c5", "c4", "c3", "c2", "c1", "old-legacy"]

        # 3) reveal_file_in_os: 삭제/이동된 파일 -> 안내 알림 + 로그 + False, 존재하는 파일 -> 탐색기 선택 + 복사본 없음
        missing_alerts: list[tuple[str, str]] = []
        missing_path = tmp_path / "deleted.pdf"
        ok_missing = tray_app.reveal_file_in_os(
            missing_path,
            notify_fn=lambda t, m: missing_alerts.append((t, m)),
            log_path=log_path,
        )
        assert ok_missing is False
        assert missing_alerts == [(tray_app.NOTIFICATION_TITLE, tray_app.MISSING_FILE_MESSAGE)]
        assert tray_app.MISSING_FILE_MESSAGE in log_path.read_text(encoding="utf-8")

        existing_path = tmp_path / "견적서.pdf"
        existing_path.write_text("dummy", encoding="utf-8")
        with patch("tray_app.subprocess.Popen") as mock_popen:
            ok_exist = tray_app.reveal_file_in_os(
                existing_path,
                notify_fn=lambda t, m: missing_alerts.append((t, m)),
                log_path=log_path,
            )
        assert ok_exist is True
        assert mock_popen.call_count == 1
        assert len(list(tmp_path.glob("*견적서*"))) == 1, "탐색기 선택 시 복사본이 생기면 안 됨"

        # 4) 알림 포맷 (count / detail / off)
        one_rec = [{"dst": str(tmp_path / "견적서.pdf"), "category": "업무/견적_계약", "status": "committed"}]
        two_recs = one_rec + [{"dst": str(tmp_path / "영수증.pdf"), "category": "일상/금융_영수증", "status": "committed"}]
        assert tray_app.format_move_notification(one_rec, "count") == "1개 파일 정리 완료 · 트레이에서 확인"
        assert tray_app.format_move_notification(one_rec, "detail") == "견적서.pdf → 업무/견적_계약"
        assert tray_app.format_move_notification(two_recs, "detail") == "2개 파일 정리 완료 · 트레이에서 확인"
        assert tray_app.format_move_notification(one_rec, "off") is None

        # 5) 장시간 개별 파일 처리 중에도 같은 묶음이 여러 알림으로 쪼개지지 않는지 검증
        sent_notifications: list[tuple[str, str]] = []
        menu_refreshes = [0]
        batcher = tray_app.MoveNotificationBatcher(
            mode="count",
            debounce_seconds=0.08,
            notify_fn=lambda t, m: sent_notifications.append((t, m)),
            on_committed_fn=lambda: menu_refreshes.__setitem__(0, menu_refreshes[0] + 1),
        )
        try:
            batcher.begin_activity()
            batcher.record_committed({"dst": str(tmp_path / "f1.txt"), "category": "업무/기획_보고", "status": "committed"})
            # pending 기록은 무시되어야 함
            batcher.record_committed({"dst": str(tmp_path / "f_pending.txt"), "category": "업무/기획_보고", "status": "pending"})
            # debounce(0.08s)보다 긴 처리 시간(0.16s) 시뮬레이션
            time.sleep(0.16)
            assert sent_notifications == [], f"활성 작업 진행 중에 알림이 먼저 쪼개져 나가면 안 됨: {sent_notifications}"
            batcher.record_committed({"dst": str(tmp_path / "f2.txt"), "category": "일상/금융_영수증", "status": "committed"})
            batcher.end_activity()
            time.sleep(0.18)
            assert sent_notifications == [
                (tray_app.NOTIFICATION_TITLE, "2개 파일 정리 완료 · 트레이에서 확인")
            ], f"장시간 묶음 알림 결과 오류: {sent_notifications}"
            assert menu_refreshes[0] == 2
        finally:
            batcher.stop()

        # 6) 실제 run_once(dry_run=True vs False) + Undo 후 최근 목록에서 즉시 제거 확인
        watch_dir = tmp_path / "watch"
        target_root = tmp_path / "sorted"
        watch_dir.mkdir()
        target_root.mkdir()
        run_hist = tmp_path / "run_history.jsonl"

        cfg = json.loads(json.dumps(base_cfg))
        cfg["watch_dir"] = str(watch_dir)
        cfg["target_root"] = str(target_root)
        cfg["ollama"]["enabled"] = False
        cfg["embedding"]["enabled"] = False
        cfg["ocr"]["enabled"] = False

        (watch_dir / "견적서_샘플.txt").write_text("견적서\n공급가액 100,000원\n합계금액 110,000원\n", encoding="utf-8")
        (watch_dir / "영수증_샘플.txt").write_text("영수증\n승인번호 123456\n결제금액 15,000원\n", encoding="utf-8")

        clf = organizer.HybridClassifier(cfg, force_no_ai=True)
        dry_notifs: list[tuple[str, str]] = []
        dry_batcher = tray_app.MoveNotificationBatcher(
            mode="detail",
            debounce_seconds=0.05,
            notify_fn=lambda t, m: dry_notifs.append((t, m)),
        )
        try:
            organizer.run_once(
                cfg,
                clf,
                run_hist,
                dry_run=True,
                on_committed=dry_batcher.record_committed,
                on_batch_start=dry_batcher.begin_activity,
                on_batch_end=dry_batcher.end_activity,
            )
            time.sleep(0.12)
            assert dry_notifs == [], f"미리보기에서는 완료 알림이 나가면 안 됨: {dry_notifs}"
        finally:
            dry_batcher.stop()

        live_notifs: list[tuple[str, str]] = []
        live_batcher = tray_app.MoveNotificationBatcher(
            mode="detail",
            debounce_seconds=0.05,
            notify_fn=lambda t, m: live_notifs.append((t, m)),
        )
        try:
            organizer.run_once(
                cfg,
                clf,
                run_hist,
                dry_run=False,
                on_committed=live_batcher.record_committed,
                on_batch_start=live_batcher.begin_activity,
                on_batch_end=live_batcher.end_activity,
            )
            time.sleep(0.15)
            assert live_notifs == [
                (tray_app.NOTIFICATION_TITLE, "2개 파일 정리 완료 · 트레이에서 확인")
            ], f"일괄 정리 묶음 알림 오류: {live_notifs}"
        finally:
            live_batcher.stop()

        recent_before_undo = organizer.get_recent_committed_moves(run_hist, limit=5)
        assert len(recent_before_undo) == 2

        # 7) 실제 이동 이력(category 필드 없음)에서 dst + target_root로 실제 분류 폴더가 표시되는지 검증
        assert all("category" not in r for r in recent_before_undo)
        labels = [tray_app.format_recent_move_label(r, target_root=target_root) for r in recent_before_undo]
        assert any("업무/견적_계약" in lb for lb in labels), f"실제 폴더가 표시되어야 함: {labels}"
        assert any("일상/금융_영수증" in lb for lb in labels), f"실제 폴더가 표시되어야 함: {labels}"
        assert not any("확인필요" in lb for lb in labels), f"분류된 파일이 확인필요로 표시되면 안 됨: {labels}"

        # 단건 detail 알림도 실제 이동 이력(category 없음)에서 실제 폴더를 표시해야 함
        single_rec = next(r for r in recent_before_undo if "견적서_샘플" in r["dst"])
        detail_msg = tray_app.format_move_notification([single_rec], "detail", target_root=target_root)
        assert detail_msg is not None and "→ 업무/견적_계약" in detail_msg, (
            f"상세 알림에 실제 분류 폴더가 표시되어야 함: {detail_msg}"
        )

        # 8) 파일 분류/이동 잠금(_acquire_state_lock)이 점유된 상태에서도 최근 목록 조회가 막히지 않아야 함
        import threading

        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def _hold_state_lock() -> None:
            with organizer._acquire_state_lock(run_hist):
                lock_acquired.set()
                release_lock.wait(timeout=3.0)

        holder = threading.Thread(target=_hold_state_lock, daemon=True)
        holder.start()
        assert lock_acquired.wait(timeout=2.0)
        try:
            t0 = time.monotonic()
            non_blocking_recent = organizer.get_recent_committed_moves(run_hist, limit=5)
            elapsed = time.monotonic() - t0
            assert len(non_blocking_recent) == 2
            assert elapsed < 0.25, f"잠금 점유 중 최근 목록 조회가 블로킹됨: {elapsed:.3f}s"
        finally:
            release_lock.set()
            holder.join(timeout=2.0)

        # Undo 실행 후 오래된 경로가 최근 정리 목록에서 사라져야 함
        organizer.run_undo(run_hist, undo_all=False)
        recent_after_undo = organizer.get_recent_committed_moves(run_hist, limit=5)
        assert len(recent_after_undo) == 0, f"Undo 후 되돌린 기록이 최근 목록에 남으면 안 됨: {recent_after_undo}"

    print("[트레이 최근 정리 5건 + 탐색기 선택 + 묶음 이동 완료 알림 테스트 통과]")


if __name__ == "__main__":
    run_tests()
