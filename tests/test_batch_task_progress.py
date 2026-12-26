"""Offline Qt regressions with synthetic queues and no external programs."""

from functools import partial
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QPushButton, QWidget

from config import ToolkitConfig
from ui.pages.tasks import TaskCenterPage
from ui.services import TaskManager
from utils.task_progress import BatchProgress
from workers import whisper_gen
from workers.whisper_gen import WhisperGenWorker


@pytest.fixture
def manager(qapp, monkeypatch):
    manager = TaskManager()
    monkeypatch.setattr(TaskManager, "_instance", manager)
    yield manager
    manager._timer.stop()
    manager.deleteLater()


def test_whisper_live_counts_and_log_freeze_across_bursts(manager, qtbot, monkeypatch):
    from ui.pages.subtitle_gen import SubtitleGenPage

    gates = [Event(), Event()]
    now = [monotonic()]
    monkeypatch.setattr(whisper_gen, "BatchProgress", partial(BatchProgress, clock=lambda: now[0]))
    monkeypatch.setattr(SubtitleGenPage, "_refresh_tool_status", lambda self: None)

    def process(self, path):
        if path == "first.mp4":
            now[0] += 60
            return True, "fixture success"
        if path == "second.mp4":
            for i in range(1200):
                self._on_tool_line(f"synthetic log {i}")
            self._flush_tool_lines()
            gates[0].wait(10)
            return True, "fixture success"
        gates[1].wait(10)
        return False, "fixture cancellation"

    monkeypatch.setattr(WhisperGenWorker, "_one", process)
    cfg = ToolkitConfig()
    owner = SubtitleGenPage(cfg)
    generated = []
    monkeypatch.setattr(owner, "_on_generated", generated.append)
    monkeypatch.setattr(owner._tool, "current", lambda: "synthetic.exe")
    center = TaskCenterPage(cfg)
    for widget in (owner, center):
        qtbot.addWidget(widget)
    for name in ("first.mp4", "second.mp4", "third.mp4"):
        owner.list_files.add_item(name, name)
    try:
        owner._start()
        qtbot.waitUntil(lambda: "synthetic log 1199" in center.details.toPlainText(), timeout=5000)
        assert "第 2 项" in owner.lbl_status.text()
        assert "已完成 1/3" in owner.lbl_status.text()
        assert "预计剩余 约" in center.summary.text()
        row = center.tasks.currentRow()
        record = next(entry["record"] for entry in manager._active.values()
                      if entry["worker"] is owner.worker)
        assert center.tasks.item(row, 5).text() == "second.mp4"
        assert center.tasks.item(row, 6).text() == "第 2 项"
        assert center.tasks.item(row, 7).text() == "1/3"
        assert len(record["logs"]) == 200
        original_item = center.tasks.item(row, 0)
        center.follow.setChecked(False)
        frozen = center.details.toPlainText()
        owner._toggle_pause()
        qtbot.waitUntil(lambda: "本项后暂停" in center.summary.text())
        gates[0].set()
        qtbot.waitUntil(lambda: "已暂停" in center.summary.text())
        assert "预计剩余 未知" in center.summary.text()
        assert "已完成 2/3" in center.summary.text()
        assert center.details.toPlainText() == frozen
        owner._toggle_pause()
        qtbot.waitUntil(lambda: "第 3 项" in center.summary.text())
        assert center.tasks.item(center.tasks.currentRow(), 0) is original_item
        center.follow.setChecked(True)
        assert "third.mp4" in center.details.toPlainText()
        center._stop_selected()
        assert "正在停止" in center.summary.text()
        gates[1].set()
        qtbot.waitUntil(lambda: not manager.running())
        assert "已取消" in center.summary.text()
        assert "已完成 2/3" in center.summary.text()
        assert "已完成 2/3" in owner.lbl_status.text()
        assert record["progress"] == 66
        assert generated == ["first.mp4", "second.mp4"]
        assert owner.worker.stats["fail"] == 0
        assert not center.btn_stop.isEnabled()
        assert owner.btn_start.isEnabled()
        import config
        saved = (config.DATA_DIR / "task_history.json").read_text(encoding="utf-8")
        assert "third.mp4" not in saved and "synthetic log" not in saved
        reloaded = TaskManager()
        summary = next(row for row in reloaded.records if row["id"] == record["id"])
        assert summary["scan"]["completed"] == 2
        reloaded._timer.stop()
        reloaded.deleteLater()
    finally:
        manager.stop_all()
        for gate in gates:
            gate.set()
        if owner.worker is not None:
            owner.worker.wait(3000)
            qtbot.waitUntil(lambda: not manager.running())


def test_skips_and_preparation_errors_preserve_counts(manager, qtbot, monkeypatch):
    owner = QWidget()
    qtbot.addWidget(owner)
    worker = WhisperGenWorker(ToolkitConfig(), ["old.mp4", "bad.mp4", "ok.mp4"], "synthetic.exe")

    def process(path):
        if path == "bad.mp4":
            raise PermissionError("fixture output blocked")
        worker._last_skipped = path == "old.mp4"
        return True, "fixture"

    monkeypatch.setattr(worker, "_one", process)
    assert manager.submit(worker, owner, "synthetic generation")
    qtbot.waitUntil(lambda: not manager.running())
    assert manager.records[-1]["status"] == "failed"
    assert "fixture output blocked" in manager.records[-1]["error"]
    scan = manager.records[-1]["scan"]
    assert scan["completed"] == 3
    assert scan["success"] == scan["skipped"] == scan["failed"] == 1


def test_start_error_unblocks_owner_and_write_slot(manager, qtbot):
    class Broken(QThread):
        def start(self):
            raise RuntimeError("fixture start failed")

    owner = QWidget()
    qtbot.addWidget(owner)
    action = QPushButton("开始", owner)
    assert not manager.submit(Broken(owner), owner, "synthetic", mutating=True)
    assert action.isEnabled()
    assert not manager.running()
    assert manager.records[-1]["status"] == "failed"
    assert "fixture start failed" in manager.records[-1]["error"]


def test_deferred_start_skips_deleted_worker(manager, qtbot):
    from shiboken6 import delete
    from ui.services import CallWorker, _OwnedTaskStarts

    owner = QWidget()
    qtbot.addWidget(owner)
    worker = CallWorker(lambda cancel: 1)
    queue = _OwnedTaskStarts(owner)
    queue.enqueue(worker, "pending", True)
    delete(worker)
    queue.flush()
    assert not queue.pending and not manager.running()
    assert not manager.submit(worker, owner, "already deleted")
    assert not manager.records


def test_invalid_history_stays_untouched_and_warning_is_visible(qapp, qtbot, monkeypatch):
    import config

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    history = config.DATA_DIR / "task_history.json"
    history.write_bytes(b"[truncated")
    manager = TaskManager()
    monkeypatch.setattr(TaskManager, "_instance", manager)
    center = TaskCenterPage(ToolkitConfig())
    qtbot.addWidget(center)
    manager._save_history()
    assert "已保留原文件" in center.history_notice.text()
    assert history.read_bytes() == b"[truncated"
    manager._timer.stop()
    manager.deleteLater()


def test_auto_focus_favors_batch_until_the_user_reads_history(manager, qtbot):
    from utils.task_progress import preferred_active

    def record(title, status="running", **kwargs):
        return dict(id=title, title=title, started="now", status=status, progress=0, **kwargs)

    history = record("之前的任务", "succeeded")
    generation = record("批量生成字幕", scan=dict(completed=2, total=9, current=3), detail="a.mp4")
    lookup = record("加载全部像素化历史")
    manager.records.extend([history, generation, lookup])
    center = TaskCenterPage(ToolkitConfig())
    qtbot.addWidget(center)
    assert preferred_active(manager.records) is generation
    assert center.tasks.currentRow() == 1 and "第 3 项" in center.summary.text()
    lookup["status"] = "cancelled"
    manager.changed.emit()
    assert center.tasks.currentRow() == 1
    next_task = record("后台读取")
    manager.records.append(next_task)
    manager.changed.emit()
    assert center.tasks.currentRow() == 2
    generation["status"] = "succeeded"
    manager.changed.emit()
    assert center.tasks.currentRow() == 0
    center.tasks.selectRow(3)
    manager.records.append(record("后续任务"))
    manager.changed.emit()
    assert center.focus_title.accessibleName() == history["title"]
    center.tasks.selectRow(1)
    assert center.focus_title.accessibleName() == next_task["title"]
    center.follow.setChecked(False)
    next_task["status"] = "cancelled"
    manager.changed.emit()
    assert center.focus_title.accessibleName() == next_task["title"]
    center.follow.setChecked(True)
    assert center.focus_title.accessibleName() == "后续任务"
    manager.records[-1]["status"] = "failed"
    manager.changed.emit()
    assert preferred_active(manager.records) is None


def test_first_snapshot_can_promote_an_existing_task(manager, qtbot):
    for name in ("字幕", "加载历史"):
        manager.records.append(dict(id=name, title=name, status="running", progress=0, started="now"))
    center = TaskCenterPage(ToolkitConfig())
    qtbot.addWidget(center)
    assert center.tasks.currentRow() == 0
    manager.records[0].update(scan=dict(completed=0, total=4, current=1), detail="fixture.mp4")
    manager.changed.emit()
    assert center.tasks.currentRow() == 1
    assert "已完成 0/4" in center.summary.text()
    center.tasks.selectRow(0)
    manager.changed.emit()
    assert center.tasks.currentRow() == 0
    manager.records[1]["status"] = "cancelled"
    manager.changed.emit()
    assert center.tasks.currentRow() == 1


@pytest.mark.parametrize("kind", ["merge", "repair", "missing"])
def test_video_errors_never_become_success(manager, qtbot, monkeypatch, kind, tmp_path):
    from workers import ffmpeg, merge
    owner = QWidget()
    qtbot.addWidget(owner)
    if kind == "merge":
        worker = merge.MergeWorker([SimpleNamespace(number="fixture")], "fake")
        monkeypatch.setattr(worker, "_merge_group", lambda _: (False, "no output"))
    else:
        worker = ffmpeg.FFmpegRepairWorker([str(tmp_path / "missing.mp4")], min_size_bytes=1)
        monkeypatch.setattr(ffmpeg, "_ffmpeg_path", lambda: "" if kind == "missing" else "fake")
        monkeypatch.setattr(worker, "_resolve_codec", lambda: None)
    assert manager.submit(worker, owner, "synthetic video")
    qtbot.waitUntil(lambda: not manager.running())
    assert manager.records[-1]["status"] == "failed"
    if kind != "missing":
        scan = manager.records[-1]["scan"]
        assert scan["failed"] == scan["completed"] == 1
        assert scan["skipped"] == 0


def test_parallel_items_keep_indices_and_exit_after_last_slot(manager, qtbot, monkeypatch):
    from workers import lada_restore
    from utils.task_progress import task_counts, task_eta

    cfg = ToolkitConfig(lada_parallel_workers=2, lada_vram_gate=True, lada_device="cuda")
    worker = lada_restore.LadaRestoreWorker(cfg, ["a.mp4", "b.mp4"], "synthetic")
    monkeypatch.setattr(lada_restore.cpu_affinity, "detect_affinity", lambda *a: {"mode": "off"})
    monkeypatch.setattr(lada_restore.cpu_affinity, "describe_affinity", lambda _: "fixture")
    checks = []

    def used(*args):
        checks.append(True)
        return 0

    monkeypatch.setattr(lada_restore.gpu, "vram_used_gb", used)
    gate = Event()

    def process(path, wid):
        gate.wait(5)
        if path == "b.mp4":
            raise OSError("synthetic failure")
        return True, "synthetic success"

    monkeypatch.setattr(worker, "_one", process)
    owner = QWidget()
    qtbot.addWidget(owner)
    try:
        assert manager.submit(worker, owner, "parallel")
        record = manager.records[-1]
        qtbot.waitUntil(lambda: record.get("scan", {}).get("indices") == [1, 2])
        assert task_counts(record) == ("第 1、2 项", "0/2")
        assert task_eta(record) == "未知"
    finally:
        gate.set()
        worker.wait(3000)
        qtbot.waitUntil(lambda: not manager.running())
    assert len(checks) == 2
    assert record["status"] == "failed"
    assert task_counts(record) == ("—", "2/2")
    assert "synthetic failure" in record["error"]


def test_quarantine_history_failure_stops_batch_without_repeating_item(manager, qtbot, monkeypatch):
    from workers import trash
    owner = QWidget()
    qtbot.addWidget(owner)
    seen = []

    def isolate(path, **kwargs):
        seen.append(path)
        return True, "fixture"

    def reject(*args):
        raise OSError("synthetic history unavailable")

    monkeypatch.setattr(trash, "trash_file", isolate)
    worker = trash.TrashWorker([("a", 1), ("b", 1)], journal=SimpleNamespace(record=reject))
    assert manager.submit(worker, owner, "synthetic quarantine")
    qtbot.waitUntil(lambda: not manager.running())
    record = manager.records[-1]
    assert record["status"] == "failed" and seen == ["a"]
    assert record["scan"]["completed"] == 1
    assert "synthetic history unavailable" in record["error"]


def test_narrow_window_keeps_task_stats_and_log_visible(qapp, qtbot, manager, monkeypatch):
    from ui.main_window import MainWindow
    from utils import tools

    monkeypatch.setattr(tools, "resolve_tool", lambda *a, **kw: None)
    manager.records.append(dict(
        id="synthetic", title="批量生成字幕", status="running", progress=35,
        started="2026-01-01T00:00:00", detail="very-long-name" * 30 + ".mp4",
        logs=[str(i) for i in range(200)],
        scan=dict(current=8, completed=7, total=20, success=6, skipped=1, failed=0,
                  samples=6, eta_deadline=monotonic()+3600),
    ))
    cfg = ToolkitConfig()
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    center = TaskCenterPage(cfg)
    window.register_page(center)
    window.resize(900, 600)
    window.show()
    qapp.processEvents()
    assert center.summary.isVisibleTo(window)
    for widget in (center.tasks, center.details):
        assert widget.height() >= 50
        assert widget.mapTo(window, widget.rect().bottomRight()).y() < window.height()
    bar = center.details.verticalScrollBar()
    assert bar.value() == bar.maximum()
    assert center.tasks.item(0, 7).text() == "7/20"
    assert "第 8 项" in center.summary.text()
