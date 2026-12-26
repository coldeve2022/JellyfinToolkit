"""Page lifecycle checks with local fixtures and controlled workers only."""

import json
import hashlib
from pathlib import Path
import sqlite3
import threading

import pytest

from config import ToolkitConfig


@pytest.mark.parametrize("old_theme", ["dark", "light"])
def test_upgrade_snapshot_key_survives_appearance_changes_only(old_theme):
    from ui.pages.replace import _configuration_key, _matches_configuration_key

    cfg = ToolkitConfig(theme=old_theme)
    old_values = vars(cfg).copy()
    old_values.pop("reduce_motion")
    legacy = hashlib.sha256(
        json.dumps(old_values, sort_keys=True, default=str).encode()
    ).hexdigest()
    current = _configuration_key(cfg)
    assert _matches_configuration_key(cfg, legacy)
    cfg.reduce_motion = True
    cfg.theme = "dark" if old_theme == "light" else "light"
    assert _configuration_key(cfg) == current
    assert _matches_configuration_key(cfg, legacy)
    cfg.jellyfin_user_id = "other-viewer"
    assert not _matches_configuration_key(cfg, legacy)
    assert not _matches_configuration_key(cfg, current)


def test_failed_nfo_preview_does_not_leave_an_actionable_plan(qtbot, tmp_path):
    from ui.pages.nfo_fix import NFOPage
    from ui.services import busy

    page = NFOPage(ToolkitConfig())
    qtbot.addWidget(page)
    directory = tmp_path / "moved"
    directory.mkdir()
    (directory / "movie.ts.nfo").write_text("movie.ts")
    page._set_dir(str(directory))
    page._preview()
    qtbot.waitUntil(lambda: not busy(page))
    assert page._plan and page.btn_start.isEnabled()
    directory.rename(tmp_path / "away")
    page._preview()
    qtbot.waitUntil(lambda: not busy(page))
    assert page._plan is None and not page.btn_start.isEnabled()
    assert page.log_panel.toPlainText()


def test_legacy_replace_honors_disabled_metadata_sync(qapp, tmp_path, monkeypatch):
    from ui.pages.replace import ReplaceWorker

    operation = {"ok": True, "target": str(tmp_path / "movie.mp4")}
    monkeypatch.setattr(
        "utils.replacement.execute_replacements",
        lambda *a, **kw: {"ok": 1, "fail": 0, "operations": [operation]},
    )
    worker = ReplaceWorker([], [], cfg=ToolkitConfig(sync_uncensored_tags=False))
    worker.plan = []
    called = []
    monkeypatch.setattr(worker, "_sync_censor_metadata", called.append)
    worker.run()
    assert not called and worker.stats["ok"] == 1
    assert worker.stats["metadata"] == []


def test_legacy_replace_cannot_reuse_a_failed_backup(qapp, tmp_path, monkeypatch):
    from ui.pages.replace import ReplaceWorker

    db = tmp_path / "jellyfin.db"
    db.touch()
    worker = ReplaceWorker([], [], cfg=ToolkitConfig(jellyfin_db_path=str(db)))
    backups = []

    def update(_db, _path, *, backup, log):
        backups.append(backup)
        return len(backups) > 1, "simulated result"

    monkeypatch.setattr("ui.pages.replace.update_jellyfin_db_tags", update)
    for i in range(3):
        worker._sync_censor_metadata(str(tmp_path / f"{i}.mp4"))
    assert backups == [True, True, False]


def test_database_snapshot_error_emits_failure_and_reenables_controls(qtbot, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from ui.pages.db_tools import DBToolsPage
    from ui.services import busy, TaskManager

    db = tmp_path / "jellyfin.db"
    db.touch()
    (tmp_path / "jellyfin.db.backup_1").touch()

    def broken(*args):
        raise sqlite3.DatabaseError("snapshot failed")

    monkeypatch.setattr("utils.file_ops.snapshot_sqlite", broken)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    page = DBToolsPage(ToolkitConfig(jellyfin_db_path=str(db)))
    qtbot.addWidget(page)
    page._start_transfer()
    qtbot.waitUntil(lambda: not busy(page))
    assert "snapshot failed" in page.trans_log.toPlainText()
    assert page.trans_progress.value() == 0 and page.btn_transfer.isEnabled()
    assert not page.btn_trans_stop.isEnabled()
    assert TaskManager.instance().records[-1]["status"] == "failed"
    page._on_transfer_done({"cancelled": True})
    assert page.trans_progress.value() == 0


def test_inspect_handles_quoted_table_names_and_missing_input(qtbot, tmp_path):
    from ui.pages.db_tools import DBToolsPage
    from ui.services import busy, TaskManager

    db = tmp_path / "fixture.db"
    conn = sqlite3.connect(db)
    conn.execute('CREATE TABLE "odd]""name" (id INTEGER)')
    conn.close()
    page = DBToolsPage(ToolkitConfig(jellyfin_db_path=str(db)))
    qtbot.addWidget(page)
    page._inspect_db()
    qtbot.waitUntil(lambda: not busy(page))
    assert 'odd]"name: 0' in page.inspect_output.toPlainText()
    page.db_path_input.setText(str(tmp_path / "missing.db"))
    assert not page.inspect_output.toPlainText()
    page._inspect_db()
    qtbot.waitUntil(lambda: not busy(page))
    assert TaskManager.instance().records[-1]["status"] == "failed"
    assert "不存在" in page.inspect_output.toPlainText()


def test_hidden_subtitle_page_defers_and_consolidates_refresh(qtbot, tmp_path, monkeypatch):
    from ui.pages.subtitle import SubtitlePage
    from ui.services import busy

    page = SubtitlePage(ToolkitConfig())
    qtbot.addWidget(page)
    video = tmp_path / "film.mp4"
    video.touch()
    page._on_dirs_dropped([str(tmp_path)])
    page._on_missing_batch([str(video)])
    checks = []
    monkeypatch.setattr(
        "utils.subtitle_clean.find_subtitles",
        lambda *a, **kw: checks.append(threading.get_ident()) or ["sub"],
    )
    for _ in range(20):
        page._queue_refresh([str(video)])
    assert not checks
    page.show()
    qtbot.waitUntil(lambda: not busy(page) and page.result_list.count() == 0)
    assert len(checks) == 1 and checks[0] != threading.get_ident()
    page._clear_all()
    state = json.loads(Path(page._state_file()).read_text(encoding="utf8"))
    assert not state["directories"] and not state["missing"]


def test_subtitle_server_read_error_is_not_empty_success(qtbot, tmp_path):
    from ui.pages.subtitle import SubtitlePage
    from ui.services import busy, TaskManager

    page = SubtitlePage(ToolkitConfig())
    qtbot.addWidget(page)
    page.dir_list.add_item("gone", str(tmp_path / "gone"))
    page._start_scan()
    qtbot.waitUntil(lambda: not busy(page))
    assert "失败" in page.status_label.text() and page.progress.value() == 0
    assert TaskManager.instance().records[-1]["status"] == "failed"


def test_stopping_one_health_task_stops_the_whole_scan(qtbot, tmp_path, monkeypatch):
    from ui.pages.repair import RepairPage
    from ui.services import busy, TaskManager

    page = RepairPage(ToolkitConfig())
    qtbot.addWidget(page)
    paths = [tmp_path / f"synthetic{i}.mp4" for i in range(3)]
    for path in paths:
        path.touch()
    page._on_files_dropped(list(map(str, paths)))
    calls = []
    release = threading.Event()

    def probe(path):
        calls.append(path)
        release.wait(3)
        return {"is_corrupted": False, "is_compatible": True}

    monkeypatch.setattr("workers.ffmpeg.analyze_video", probe)
    manager = TaskManager.instance()
    page._scan_files()
    try:
        qtbot.waitUntil(lambda: bool(calls))
        manager.stop(manager.records[-1]["id"])
    finally:
        release.set()
    qtbot.waitUntil(lambda: not busy(page))
    assert len(calls) == 1 and not page._scanning
    assert page.btn_scan.isEnabled() and not page.btn_stop.isEnabled()
    assert manager.records[-1]["status"] == "cancelled"
    assert "取消" in page.summary_label.text()


def test_probe_failures_are_not_automatic_repair_candidates(qtbot, tmp_path, monkeypatch):
    from ui.pages.repair import RepairPage
    from ui.services import busy, TaskManager
    from workers.ffmpeg import FFmpegRepairWorker

    page = RepairPage(ToolkitConfig())
    qtbot.addWidget(page)
    video = tmp_path / "synthetic.mp4"
    video.touch()
    page._on_files_dropped([str(video)])
    monkeypatch.setattr(
        "workers.ffmpeg.analyze_video",
        lambda path: {"probe_failed": True, "is_corrupted": True, "error": "missing probe"},
    )
    page._scan_files()
    qtbot.waitUntil(lambda: not busy(page))
    assert TaskManager.instance().records[-1]["status"] == "failed"
    assert "无法检测" in page.summary_label.text()
    assert page._select_repair_queue("repair") == []
    worker = FFmpegRepairWorker([str(video)], "auto")
    monkeypatch.setattr(worker, "_do_repair", lambda *a: pytest.fail("unexpected repair"))
    stats = {"failed": 0}
    worker._auto_process(video, stats)
    assert stats["failed"] == 1


def test_dedup_rechecks_remaining_copy_after_review(qtbot, tmp_path, monkeypatch):
    from ui.pages.dedup import DedupPage
    from utils.library import Item

    page = DedupPage(ToolkitConfig())
    qtbot.addWidget(page)
    keep, loser = tmp_path / "keep.mp4", tmp_path / "loser.mp4"
    for path in (keep, loser):
        path.touch()
    page.groups = [
        {
            "num": "A-123",
            "all_cd": False,
            "losers": {"loser"},
            "items": [Item(p.stem, p.name, str(p), "Movie", 2020, size=10) for p in (keep, loser)],
        }
    ]
    page._render_tree()
    assert page._planned_targets() == [(str(loser), 10)]

    def moved_while_reviewing(*args, **kwargs):
        keep.rename(tmp_path / "moved.mp4")
        return True

    monkeypatch.setattr("ui.pages.dedup.ScrollableListDialog.ask", moved_while_reviewing)
    monkeypatch.setattr("ui.pages.dedup.start_task", lambda *a: pytest.fail("unexpected write"))
    page._trash_checked()
    assert page._planned_targets() == []
    assert page.trash_worker is None and loser.is_file()
    page._on_done({"ok": 0, "fail": 0, "cancelled": True})
    assert page.progress.value() == 0 and page.analyzer is None


def test_delete_clear_selection_applies_to_active_tab(qtbot, tmp_path):
    from ui.pages.delete import DeletePage

    page = DeletePage(ToolkitConfig())
    qtbot.addWidget(page)
    path = tmp_path / "fixture.mp4"
    path.touch()
    page._add_paths([str(path)])
    page._select_all()
    assert page._planned_targets(True) == [(str(path), None)]
    page.btn_sel_clear.click()
    assert page._planned_targets(True) == []
    assert page._planned_targets(False) == [(str(path), None)]


def test_lost_or_alias_retained_version_blocks_quarantine(qapp, tmp_path, monkeypatch):
    from workers.trash import TrashWorker

    item = str(tmp_path / "only.mp4")
    Path(item).touch()
    monkeypatch.setattr("workers.trash.trash_file", lambda *a, **kw: pytest.fail("unsafe write"))
    worker = TrashWorker(
        [(item, 1)], retained_versions={item: (item, str(tmp_path / "missing.mp4"))}
    )
    results = []
    worker.finished.connect(results.append)
    worker.run()
    assert results[0]["fail"] == 1 and results[0]["ok"] == 0
    assert Path(item).exists()


def test_subtitle_scan_distinguishes_enumeration_and_progress(qapp, tmp_path):
    from workers.scanner import FileScannerWorker

    for index in range(12):
        (tmp_path / f"fixture-{index}.mp4").touch()
    worker = FileScannerWorker([str(tmp_path)], {".mp4"}, subtitle_formats=["srt"])
    status = []
    worker.task_status.connect(status.append)
    worker.run()
    assert status[0]["total"] is None and status[0]["progress"] is None
    assert any(row.get("current") == 1 and row["total"] == 12 for row in status)
    assert status[-1]["completed"] == 12 and status[-1]["progress"] == 100


@pytest.mark.parametrize(
    "module,name,callback",
    [
        ("insight", "InsightPage", "_on_done"),
        ("profile", "ProfilePage", "_on_done"),
        ("review", "ReviewPage", "_on_analyzed"),
        ("delete", "DeletePage", "_on_loaded"),
        ("dedup", "DedupPage", "_on_loaded"),
    ],
)
def test_cancelled_analysis_does_not_publish_partial_rows_or_popup(
    qtbot, monkeypatch, module, name, callback
):
    from importlib import import_module
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr("utils.library_source.describe", lambda *_: "fixture")
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: pytest.fail("unexpected popup"))
    page = getattr(import_module(f"ui.pages.{module}"), name)(ToolkitConfig())
    qtbot.addWidget(page)
    getattr(page, callback)({"cancelled": True, "error": "cancelled", "results": [], "items": []})
    assert page.progress.value() == 0
    assert "取消" in page.log.toPlainText()


def test_old_capability_check_cannot_update_a_new_scope(qtbot, monkeypatch, tmp_path):
    from ui.pages.insight import InsightPage
    from ui.services import busy
    from utils.library import Item, summarize

    entered, release = threading.Event(), threading.Event()

    def delayed(cfg, items, *, should_stop):
        entered.set()
        release.wait(3)
        return dict(items=1, local_items=1, remote_items=0)

    monkeypatch.setattr("utils.library_source.describe", lambda *_: "fixture")
    monkeypatch.setattr("utils.library_source.capabilities", delayed)
    page = InsightPage(ToolkitConfig())
    qtbot.addWidget(page)
    items = [Item("1", "test", str(tmp_path / "item.mp4"), "Movie", 2026)]
    try:
        page._on_done({"summary": summarize(items), "items": items})
        qtbot.waitUntil(entered.is_set)
        assert page.btn_stop.isEnabled()
        page.cfg.library_scope_paths = ["/different"]
        page.db_label.setText("new scope")
    finally:
        release.set()
    qtbot.waitUntil(lambda: not busy(page))
    assert page.db_label.text() == "new scope" and not page.btn_stop.isEnabled()
