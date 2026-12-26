"""End-to-end writes and recovery on synthetic inputs through real Qt controls."""
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QFileDialog, QMessageBox, QPushButton

import config
from main import _register_pages
from tests.qt_confirmation import reviewed_title
from tests.test_round2_video import click, switch_tab, choose_row
from tests.test_round4_video import pick_files
from ui.main_window import MainWindow
from ui.services import TaskManager, busy
from utils.file_ops import OperationJournal, snapshot_sqlite
from utils.merge import probe_part
from utils.proc import creation_flags
from utils.tools import resolve_tool


@pytest.fixture
def host(qtbot, monkeypatch, tmp_path):
    import socket

    monkeypatch.setenv("JELLYFIN_TOOLKIT_OFFLINE", "1")
    monkeypatch.setenv("RELEASE_PROXY_PROBE", "0")
    def reject(*args, **kwargs):
        pytest.fail("Unexpected network connection")
    monkeypatch.setattr(socket.socket, "connect", reject)
    monkeypatch.setattr(socket.socket, "connect_ex", reject)
    assert config.DATA_DIR.resolve().is_relative_to(tmp_path.resolve())
    cfg = config.ToolkitConfig(library_source="api", jellyfin_server="", jellyfin_api_key="",
                               jellyfin_db_path="", censor_frame_samples=6, censor_candidates=3,
                               censor_detectors=["visual.mosaic_cv"], censor_visual_enabled=True,
                               censor_sample_width=320, censor_sample_height=180, censor_workers=1,
                               release_enabled=False, release_auto_lookup=False,
                               censor_sync_jellyfin=False, censor_sync_nfo=False,
                               sync_uncensored_tags=False, reduce_motion=True)
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    _register_pages(window, cfg)
    window.resize(1100, 720)
    window.show()
    window.activateWindow()
    yield window
    window.close()
    qtbot.waitUntil(lambda: not TaskManager.instance().running(), timeout=15000)


@pytest.fixture
def approve(qtbot):
    """Accept only a test's named modal and fail on any unexpected warning."""
    expected, seen, errors = [], [], []
    timer = QTimer()

    def respond():
        dialog = QApplication.activeModalWidget()
        if not dialog:
            return
        title = reviewed_title(dialog)
        if not expected or title != expected[0]:
            errors.append(title + " " + (dialog.text() if isinstance(dialog, QMessageBox) else ""))
            dialog.reject()
            return
        expected.pop(0)
        seen.append(title)
        box = dialog.findChild(QDialogButtonBox)
        button = box.button(QDialogButtonBox.Yes) or box.button(QDialogButtonBox.Ok)
        QTest.mouseClick(button, Qt.LeftButton)

    timer.timeout.connect(respond)
    timer.start(15)

    def confirm(button, title):
        count = len(seen)
        expected.append(title)
        click(button)
        qtbot.waitUntil(lambda: len(seen) > count or bool(errors), timeout=10000)
        assert not errors

    yield confirm
    timer.stop()
    assert not errors and not expected


def visit(host, idx):
    if idx < 17:
        host.navigation.ensureWidgetVisible(host._nav_buttons[idx])
    click(host._nav_buttons[idx])
    assert host.stack.currentIndex() == idx
    QTest.qWait(30)
    return host._pages[idx]


def clip(path, color, duration=4):
    ffmpeg = resolve_tool("ffmpeg")
    if not ffmpeg or not resolve_tool("ffprobe"):
        pytest.skip("Requires installed FFmpeg tools")
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=10:d={duration}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True, timeout=20,
                   capture_output=True, creationflags=creation_flags())
    return path.read_bytes()


def backups(host, qtbot):
    tasks = visit(host, 18)
    switch_tab(tasks.tabs, 1)
    qtbot.waitUntil(lambda: not tasks._backups_dirty and not busy(tasks), timeout=5000)
    return tasks


def restore(tasks, qtbot, approve, ids):
    rows = [i for i in range(tasks.backups.rowCount())
            if tasks.backups.item(i, 0).data(Qt.UserRole)[1] in ids]
    assert len(rows) == len(ids)
    for index, row in enumerate(rows):
        choose_row(tasks.backups, row, Qt.ControlModifier if index else Qt.NoModifier)
    approve(tasks.btn_restore, "审核恢复计划")
    qtbot.waitUntil(lambda: not busy(tasks), timeout=10000)


def test_nfo_real_rename_rewrite_and_restore(host, qtbot, tmp_path, monkeypatch, approve):
    before = backups(host, qtbot)
    assert not before.backups.rowCount()
    folder = tmp_path / "nfo"
    folder.mkdir()
    old, new = folder / "demo.ts.nfo", folder / "demo.mp4.nfo"
    original = b"<movie><path>demo.ts</path></movie>"
    old.write_bytes(original)
    page = visit(host, 13)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a: str(folder))
    click(page.findChild(QPushButton, "input-folders-main"))
    qtbot.waitUntil(lambda: page.btn_start.isEnabled() and not busy(page))
    approve(page.btn_start, "确认 NFO 修复计划")
    qtbot.waitUntil(lambda: not busy(page))
    assert new.read_bytes() == original.replace(b".ts", b".mp4") and not old.exists()
    assert not page.btn_start.isEnabled()
    entries = OperationJournal().all()
    assert len(entries) == 2 and all(r["state"] == "succeeded" for r in entries)
    assert before._backups_dirty
    tasks = backups(host, qtbot)
    restore(tasks, qtbot, approve, {r["id"] for r in entries})
    assert old.read_bytes() == original and not new.exists()


def test_merge_real_archive_and_session_restore(host, qtbot, tmp_path, monkeypatch, approve):
    paths = [tmp_path / f"ABC-123-CD{i}.mp4" for i in (1, 2)]
    originals = [clip(p, c) for p, c in zip(paths, ("green", "yellow"))]
    page = visit(host, 15)
    pick_files(page, monkeypatch, *paths)
    qtbot.waitUntil(lambda: page._plan is not None and not busy(page), timeout=10000)
    approve(page.btn_merge_checked, "确认合并")
    qtbot.waitUntil(lambda: not busy(page), timeout=20000)
    assert page._merged, page.log_panel.toPlainText()
    info = next(iter(page._merged.values()))
    output = Path(info["output"])
    merged = output.read_bytes()
    probe = probe_part(resolve_tool("ffprobe"), str(output))
    assert probe.ok and abs(probe.duration - 8) < .25 and probe.video_codec == "h264"
    assert [p.read_bytes() for p in paths] == originals
    approve(page.btn_replace, "确认替换原文件")
    qtbot.waitUntil(lambda: not busy(page), timeout=15000)
    assert info.get("archived"), page.log_panel.toPlainText()
    final = Path(info["output"])
    assert final.read_bytes() == merged and not any(p.exists() for p in paths)
    assert not page.btn_replace.isEnabled()
    tasks = backups(host, qtbot)
    session = next(r["session_id"] for r in OperationJournal().all() if r.get("session_id"))
    restore(tasks, qtbot, approve, {session})
    assert [p.read_bytes() for p in paths] == originals
    assert output.read_bytes() == merged and not final.exists()
    page = visit(host, 15)
    switch_tab(page.tabs, 2)
    assert page.rollback_list.count() == 0 and not page.btn_rollback.isEnabled()


def test_merge_stop_after_one_real_move_rolls_back_and_keeps_retry(host, qtbot, tmp_path, monkeypatch, approve):
    from threading import Event
    from utils import file_ops

    paths = [tmp_path / f"DEF-345-CD{i}.mp4" for i in (1, 2)]
    originals = [clip(p, c) for p, c in zip(paths, ("red", "blue"))]
    page = visit(host, 15)
    pick_files(page, monkeypatch, *paths)
    qtbot.waitUntil(lambda: page._plan is not None and not busy(page), timeout=10000)
    approve(page.btn_merge_checked, "确认合并")
    qtbot.waitUntil(lambda: not busy(page), timeout=20000)
    info = next(iter(page._merged.values()))
    output = Path(info["output"])
    merged = output.read_bytes()
    moved, release = Event(), Event()
    actual = file_ops.safe_replace

    def pause_after_commit(*args, **kwargs):
        result = actual(*args, **kwargs)
        if kwargs.get("kind") == "merge_archive" and result["ok"] and not moved.is_set():
            moved.set()
            release.wait(10)
        return result

    monkeypatch.setattr(file_ops, "safe_replace", pause_after_commit)
    try:
        approve(page.btn_replace, "确认替换原文件")
        qtbot.waitUntil(moved.is_set, timeout=5000)
        assert sum(p.exists() for p in paths) == 1
        click(page.btn_stop)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not busy(page), timeout=10000)
    assert [p.read_bytes() for p in paths] == originals
    assert output.read_bytes() == merged and page.btn_replace.isEnabled()
    assert "停止" in page.status_label.text()
    assert page.progress.value() < 100


def test_nfo_late_content_change_never_overwrites_edit(host, qtbot, tmp_path, monkeypatch, approve):
    folder = tmp_path / "change"
    folder.mkdir()
    source = folder / "film.ts.nfo"
    source.write_bytes(b"<movie>film.ts</movie>")
    page = visit(host, 13)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a: str(folder))
    click(page.findChild(QPushButton, "input-folders-main"))
    qtbot.waitUntil(lambda: page.btn_start.isEnabled() and not busy(page))
    source.write_bytes(b"edited during review")
    approve(page.btn_start, "确认 NFO 修复计划")
    qtbot.waitUntil(lambda: not busy(page))
    assert source.read_bytes() == b"edited during review" and not (folder / "film.mp4.nfo").exists()
    assert "失败" in page.status.text() and page.progress.value() == 0
    assert not page.btn_start.isEnabled()
    assert TaskManager.instance().records[-1]["status"] == "failed"


def test_real_scan_mark_cached_lookup_version_upgrade_and_recovery(host, qtbot, tmp_path, monkeypatch, approve):
    from censor import CensorState
    from censor.releases.models import Availability, ReleaseReport, ReleaseCandidate

    old, new = tmp_path / "ABC-123.mp4", tmp_path / "ABC-123-better.mp4"
    original = clip(old, "red")
    replacement = clip(new, "blue")
    nfo = old.with_suffix(".nfo")
    nfo.write_bytes(b"<movie><title>fixture</title></movie>")
    check = visit(host, 6)
    qtbot.waitUntil(lambda: check._history_worker is not None and not busy(check))
    pick_files(check, monkeypatch, old)
    qtbot.waitUntil(lambda: check.table.rowCount() == 1 and not busy(check), timeout=30000)
    verdict = check._results[str(old)]
    assert verdict.sampled_frames > 0 and verdict.analyzed_frames > 0
    lookup = host._pages[7]
    candidate = ReleaseCandidate("fixture", number="ABC-123", uncensored=True, uncensored_confidence=1.)
    lookup._release.store.put(ReleaseReport(number="ABC-123", availability=Availability.CONFIRMED,
                                            candidates=(candidate,), sources={"fixture": "found"}))
    choose_row(check.table, 0)
    click(check.btn_censored)
    assert check._results[str(old)].state == CensorState.CENSORED
    lookup = visit(host, 7)
    qtbot.waitUntil(lambda: lookup.table.rowCount() == 1 and not busy(lookup._refresh_owner), timeout=10000)
    choose_row(lookup.table, 0)
    assert lookup.panel.table.rowCount() == 1, (lookup.lbl_detail.text(), list(lookup._rows))
    click(lookup.btn_send_replace)
    assert host.stack.currentIndex() == 10
    pairs = host._pages[10]
    pick_files(pairs, monkeypatch, new, side="restored")
    qtbot.waitUntil(lambda: pairs.btn_start.isEnabled() and not busy(pairs))
    approve(pairs.btn_start, "确认本地版本替换")
    qtbot.waitUntil(lambda: pairs._executed and not busy(pairs), timeout=15000)
    assert old.read_bytes() == replacement and not new.exists(), pairs.log_panel.toPlainText()
    assert nfo.read_bytes() == b"<movie><title>fixture</title></movie>"
    click(pairs.btn_verify)
    qtbot.waitUntil(lambda: not busy(pairs))
    assert "本地" in pairs.stats.text() and "服务器" in pairs.stats.text()
    tasks = backups(host, qtbot)
    entry = next(r for r in OperationJournal().all() if r["kind"] == "restored_replace")
    restore(tasks, qtbot, approve, {entry["id"]})
    assert old.read_bytes() == original and new.read_bytes() == replacement
    pairs = visit(host, 10)
    click(pairs.btn_verify)
    qtbot.waitUntil(lambda: not busy(pairs))
    assert "本地文件核对通过 0/1" in pairs.stats.text()
    assert TaskManager.instance().records[-1]["status"] == "failed"


def test_database_actual_migration_and_snapshot_readback(host, qtbot, tmp_path, approve):
    from tests.test_database import _make_db, _read_userdata
    current = tmp_path / "jellyfin.db"
    old = tmp_path / "jellyfin.db.backup_20261226"
    _make_db(old, ["/fixture/film.ts"], userdata={
        "/fixture/film.ts": [("viewer", None, 1, 1, "2026-01-01", 0, 7, 1234000, 1, 4., 1, None)]})
    _make_db(current, [], mp4_paths=["/fixture/film.mp4"])
    old_bytes = old.read_bytes()
    db = visit(host, 14)
    db.db_path_input.setText(str(current))
    switch_tab(db.tabs, 1)
    approve(db.btn_transfer, "确认数据库迁移目标")
    qtbot.waitUntil(lambda: not busy(db), timeout=10000)
    assert db._transfer_worker.stats["transferred"] == 1, db.trans_log.toPlainText()
    assert _read_userdata(current)[0][7:9] == (7, 1234000)
    assert old.read_bytes() == old_bytes and db.trans_progress.value() == 100
    backup, = tmp_path.glob("jellyfin.db.cross_backup_*")
    restored = tmp_path / "restored.db"
    snapshot_sqlite(backup, restored)
    with closing(sqlite3.connect(restored)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM UserData").fetchone()[0] == 0


def test_damaged_backup_is_never_restored_over_missing_episode(tmp_path):
    from utils.file_ops import file_hash
    from utils.merge_archive import restore_entry

    original = tmp_path / "original.mp4"
    backup = tmp_path / "backup.mp4"
    backup.write_bytes(b"expected")
    entry = dict(original_path=str(original), backup_path=str(backup), expected_hash=file_hash(backup))
    backup.write_bytes(b"changed")
    assert not restore_entry(entry)[0]
    assert not original.exists() and backup.read_bytes() == b"changed"


def test_database_missing_user_id_is_not_assigned_to_an_unknown_account(host, qtbot, tmp_path, approve):
    from tests.test_database import _make_db, _read_userdata
    current = tmp_path / "jellyfin.db"
    old = tmp_path / "jellyfin.db.backup_20261226"
    _make_db(old, ["/fixture/film.ts"], userdata={
        "/fixture/film.ts": [(None, None, 1, 1, "2026-01-01", 0, 7, 1234000, 1, 4., 1, None)]})
    _make_db(current, [], mp4_paths=["/fixture/film.mp4"])
    db = visit(host, 14)
    db.db_path_input.setText(str(current))
    switch_tab(db.tabs, 1)
    approve(db.btn_transfer, "确认数据库迁移目标")
    qtbot.waitUntil(lambda: not busy(db), timeout=10000)
    assert not _read_userdata(current)
    assert "缺少用户" in db.trans_log.toPlainText()
