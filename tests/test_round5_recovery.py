"""Recovery claims must be backed by bytes on disk, even after a restart."""

from pathlib import Path
import sys

import pytest
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QMessageBox, QWidget

from tests.test_round2_shell import click
from ui.services import TaskManager, CallWorker, busy
from utils.file_ops import OperationJournal, safe_replace, safe_write_text


def test_output_named_target_cannot_overwrite_its_own_backup(tmp_path):
    original, alternate = tmp_path / "output.mp4", tmp_path / "alternate.mp4"
    original.write_bytes(b"old")
    alternate.write_bytes(b"new")
    result = safe_replace(alternate, original, move_source=True)
    assert result["ok"] and not alternate.exists()
    journal = OperationJournal()
    restored = journal.restore(result["operation_id"])
    assert Path(result["backup_path"]).read_bytes() == b"old"
    assert restored["ok"] and original.read_bytes() == b"old"
    assert alternate.read_bytes() == b"new"
    assert Path(journal.get(result["operation_id"])["recovered_output"]).read_bytes() == b"new"


def test_missing_moved_source_does_not_report_rollback(tmp_path):
    source, dest = tmp_path / "film.ts.nfo", tmp_path / "film.nfo"
    source.write_text("original")
    result = safe_replace(source, dest, move_source=True)
    assert result["ok"]
    dest.unlink()
    journal = OperationJournal()
    assert not journal.restore(result["operation_id"])["ok"]
    assert journal.get(result["operation_id"])["state"] != "rolled_back"
    dest.write_text("original")
    assert journal.restore(result["operation_id"])["ok"] and source.read_text() == "original"


def test_corrupt_old_target_backup_does_not_partially_duplicate_source(tmp_path):
    source, dest = tmp_path / "new.mp4", tmp_path / "current.mp4"
    source.write_bytes(b"new")
    dest.write_bytes(b"old")
    result = safe_replace(source, dest, move_source=True)
    assert result["ok"]
    Path(result["backup_path"]).write_bytes(b"bad backup")
    assert not OperationJournal().restore(result["operation_id"])["ok"]
    assert not source.exists() and dest.read_bytes() == b"new"


def test_center_undo_chain_reopens_in_reverse_order(qtbot, monkeypatch, tmp_path):
    from config import ToolkitConfig
    from ui.pages.tasks import TaskCenterPage

    previous, current = tmp_path / "film.ts.nfo", tmp_path / "film.nfo"
    previous.write_bytes(b"film.ts")
    assert safe_replace(previous, current, move_source=True, kind="nfo_rename")["ok"]
    assert safe_write_text(current, "film.mp4")["ok"]
    manager = TaskManager.instance()
    page = TaskCenterPage(ToolkitConfig())
    qtbot.addWidget(page)
    page.resize(980, 680)
    page.show()
    page.tabs.setCurrentIndex(1)
    qtbot.waitUntil(lambda: page.backups.rowCount() == 2 and not busy(page))
    page.backups.selectAll()
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    click(page.btn_restore)
    qtbot.waitUntil(lambda: not busy(page))
    assert previous.read_bytes() == b"film.ts" and not current.exists()
    assert all(row["state"] == "rolled_back" for row in OperationJournal().all())
    assert not page.btn_restore.isEnabled()
    assert "2" in page.backup_details.toPlainText() and "已恢复" in page.backup_details.toPlainText()
    assert manager.records[-1]["status"] == "succeeded"
    click(page.btn_refresh)
    qtbot.waitUntil(lambda: not busy(page))
    assert not page.backups.rowCount()


@pytest.mark.parametrize("result", [
    {"status": "failed", "message": "not installed"},
    [{"ok": False, "error": ""}],
    {"status": "partial"},
])
def test_structured_negative_outcome_cannot_show_success(result, qtbot):
    owner = QWidget()
    qtbot.addWidget(owner)
    manager = TaskManager.instance()
    assert manager.submit(CallWorker(lambda cancel: result), owner, "fixture")
    qtbot.waitUntil(lambda: not manager.running(owner))
    record = manager.records[-1]
    assert record["status"] == "failed" and record["error"]
    assert record["progress"] != 100


def test_worker_that_exits_without_result_cannot_report_success(qtbot):
    class Silent(QThread):
        finished = Signal(dict)

        def run(self):
            pass

    owner = QWidget()
    qtbot.addWidget(owner)
    manager = TaskManager.instance()
    assert manager.submit(Silent(), owner, "no result", mutating=True)
    qtbot.waitUntil(lambda: not manager.running(owner))
    assert manager.records[-1]["status"] == "interrupted"
    assert manager.records[-1]["error"]
    assert manager.submit(CallWorker(lambda stop: {"ok": True}), owner, "next", mutating=True)
    qtbot.waitUntil(lambda: not manager.running(owner))
    assert manager.records[-1]["status"] == "succeeded"


def test_stopping_restore_keeps_committed_row_and_records_unfinished_write(qtbot, tmp_path, monkeypatch):
    from threading import Event
    import json
    from config import DATA_DIR, ToolkitConfig
    from ui.pages.tasks import TaskCenterPage
    from utils.task_progress import read_task_history

    older, newer = tmp_path / "one.nfo", tmp_path / "two.nfo"
    for path in (older, newer):
        path.write_bytes(b"before")
        assert safe_write_text(path, "after")["ok"]
    ready, resume = Event(), Event()
    real = OperationJournal.restore

    def restore(self, key, should_stop=None):
        if self.get(key)["target"] == str(older):
            ready.set()
            resume.wait(5)
        return real(self, key, should_stop)

    monkeypatch.setattr(OperationJournal, "restore", restore)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    page = TaskCenterPage(ToolkitConfig())
    qtbot.addWidget(page)
    page.show()
    page.tabs.setCurrentIndex(1)
    qtbot.waitUntil(lambda: page.backups.rowCount() == 2 and not busy(page))
    page.backups.selectAll()
    click(page.btn_restore)
    try:
        qtbot.waitUntil(ready.is_set)
        snapshot = json.loads((DATA_DIR / "task_history.json").read_text(encoding="utf8"))
        assert read_task_history(snapshot)[-1]["status"] == "interrupted"
        record = page.manager.records[-1]
        page.manager.stop(record["id"])
    finally:
        resume.set()
    qtbot.waitUntil(lambda: not busy(page))
    assert record["status"] == "cancelled" and record["scan"]["completed"] == 1
    assert record["scan"]["total"] == 2 and record["scan"]["success"] == 1
    assert page.backups.rowCount() == 1 and "已停止" in page.backup_details.toPlainText()
    assert older.read_bytes() == b"after" and newer.read_bytes() == b"before"


def test_temporary_history_lock_retries_latest_result_without_new_job(qtbot, monkeypatch):
    import json
    import config
    from utils.task_progress import task_summary

    actual = Path.replace
    blocked = []
    history = config.DATA_DIR / "task_history.json"

    def replace(temp, target):
        if target == history and len(blocked) < 2:
            blocked.append(target)
            raise PermissionError("history open by another reader")
        return actual(temp, target)

    monkeypatch.setattr(Path, "replace", replace)
    manager = TaskManager()
    owner = QWidget()
    qtbot.addWidget(owner)
    try:
        result = {"items": ["first", "second"], "summary": {"total": 2}}
        assert manager.submit(CallWorker(lambda stop: result), owner, "scan")
        qtbot.waitUntil(lambda: not manager.running())
        qtbot.waitUntil(history.is_file, timeout=2500)
        data = json.loads(history.read_text(encoding="utf-8"))
        assert len(blocked) == 2 and not manager.history_warning
        assert data[-1]["status"] == "succeeded" and "已完成 2/2" in task_summary(data[-1])
        assert not list(config.DATA_DIR.glob("*.tmp"))
        assert "已完成 未知" not in task_summary({"status": "succeeded", "progress": 100})
    finally:
        manager._timer.stop()
        manager.deleteLater()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics")
def test_real_concurrent_windows_history_reader(qtbot):
    import config
    import json

    manager = TaskManager()
    history = config.DATA_DIR / "task_history.json"
    owner = QWidget()
    qtbot.addWidget(owner)
    try:
        manager._save_history()
        with history.open("rb") as reader:
            assert manager.submit(CallWorker(lambda cancel: {"ok": True}), owner, "concurrent read")
            qtbot.waitUntil(lambda: not manager.running())
            assert reader.read() == b"[]" and manager.history_warning
        qtbot.waitUntil(lambda: not manager.history_warning, timeout=3000)
        assert json.loads(history.read_text(encoding="utf8"))[0]["status"] == "succeeded"
    finally:
        manager._timer.stop()
        manager.deleteLater()
