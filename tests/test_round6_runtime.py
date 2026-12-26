"""Throughput, bounded history and isolation checks. No external services."""
import json
import sys
from threading import Event, get_ident

import pytest
from PySide6.QtWidgets import QWidget

from config import ToolkitConfig
from ui.pages.tasks import TaskCenterPage
from ui.services import CallWorker, TaskManager, start_task
from ui.widgets import LogPanel
from utils.library import Item
from utils.media_filter import LibraryItems
from utils.proc import run_streaming
from utils.scoring import Scored
from workers.library_snapshot import copy_catalog


@pytest.fixture
def manager(qapp, qtbot, monkeypatch):
    m = TaskManager()
    monkeypatch.setattr(TaskManager, "_instance", m)
    yield m
    m.stop_all()
    qtbot.waitUntil(lambda: not m.running(), timeout=8000)
    m._timer.stop()
    m.deleteLater()


def test_chatty_child_keeps_diagnostics_bounded_and_streams_every_line():
    observed = []
    def take(line):
        observed.append(len(line))

    result = run_streaming([sys.executable, "-c",
        "print('x'*400000);[print(n) for n in range(12000)]"],
        on_line=take, timeout=15)
    assert result["code"] == 0 and not result["error"]
    assert result["lines"] == list(map(str, range(12000 - 256, 12000)))
    assert max(observed) <= 65536
    assert sum(observed[:-12000]) == 400000


def test_log_coalesces_bursts_without_leaking_old_job(qtbot):
    panel = LogPanel()
    qtbot.addWidget(panel)
    panel.show()
    notifications = []
    panel.textChanged.connect(lambda: notifications.append(True))
    for i in range(7000):
        panel.log(f"<line {i}>")
    panel.log_warning("warning")
    assert len(notifications) < 20
    assert panel.document().blockCount() <= 5000
    assert panel.toPlainText().endswith("<line 6999>\nwarning")
    for _ in range(100):
        panel.log("old")
    panel.clear()
    panel.log("new")
    qtbot.wait(90)
    assert panel.toPlainText() == "new"


def test_active_job_survives_history_rotation_and_conflicting_write(manager, qtbot, monkeypatch):
    import config

    monkeypatch.setattr(manager, "HISTORY_LIMIT", 8)
    center = TaskCenterPage(ToolkitConfig())
    first, second = QWidget(), QWidget()
    for widget in (first, second, center):
        qtbot.addWidget(widget)
    center.show()
    release = Event()
    assert manager.submit(CallWorker(lambda stop: release.wait(10)), first, "long", mutating=True)
    original = manager.records[-1]
    try:
        assert not manager.submit(CallWorker(lambda stop: True), second, "conflict", mutating=True)
        for i in range(27):
            assert manager.submit(CallWorker(lambda stop: True), second, str(i))
            qtbot.waitUntil(lambda: not manager.running(second))
            assert original in manager.records
            assert original["id"] in center._rows
            assert len(manager.records) == center.tasks.rowCount() == min(i + 1, 8) + 1
        rows = json.loads((config.DATA_DIR / "task_history.json").read_text(encoding="utf8"))
        assert len(rows) == 8
        assert any(row["id"] == original["id"] and row["status"] == "running" for row in rows)
    finally:
        release.set()
        qtbot.waitUntil(lambda: not manager.running())
    assert center.tasks.rowCount() == len(manager.records) == 8
    assert original["status"] == "succeeded" and original["id"] in center._rows
    assert center.tasks.item(0, 0).text() == "26"


@pytest.mark.parametrize("cancel", [True, False])
def test_dependent_write_is_not_lost_or_started_after_cancellation(manager, qtbot, cancel):
    first, second = QWidget(), QWidget()
    qtbot.addWidget(first)
    qtbot.addWidget(second)
    hold, signal = Event(), Event()
    executed = []
    assert manager.submit(CallWorker(lambda stop: hold.wait(6)), first, "writer", mutating=True)
    assert manager.submit(CallWorker(lambda stop: signal.wait(6)), second, "read")
    task = CallWorker(lambda stop: executed.append(1))
    try:
        assert start_task(second, task, "confirmed write", mutating=True)
        signal.set()
        qtbot.waitUntil(lambda: not manager.running(second))
        qtbot.wait(120)
        assert second._task_dispatch.pending and not executed
        if cancel:
            manager.stop_all()
    finally:
        hold.set()
        signal.set()
    qtbot.waitUntil(lambda: not second._task_dispatch.pending and not manager.running())
    assert executed == ([] if cancel else [1])


def test_snapshot_preserves_shared_rows_and_detaches_nested_mutations():
    it = Item("one", "name", "", "Movie", 2025, tags=["tag"])
    it.extra_type = {"nested": [["x"]]}
    result = Scored(it)
    rows = LibraryItems([it], {"count": 1})
    copied = copy_catalog({"results": [result], "items": rows, "profile": {"item": it}})
    new = copied["items"][0]
    assert new is copied["results"][0].item is copied["profile"]["item"]
    assert new is not it and copied["results"][0] is not result
    new.tags.append("change")
    new.extra_type["nested"][0][0] = "changed"
    copied["items"].collection_stats["count"] = 2
    assert it.tags == ["tag"] and it.extra_type == {"nested": [["x"]]}
    assert rows.collection_stats == {"count": 1}


def test_catalog_clone_prepared_off_gui_thread(manager, qtbot, monkeypatch):
    from ui.services import accept_snapshot, current_collection, invalidate_snapshots
    from workers.ingest import IngestWorker
    from workers import library_snapshot

    cfg = ToolkitConfig(library_source="api")
    page = QWidget()
    qtbot.addWidget(page)
    page.cfg = cfg
    source = [Item(str(i), "movie", "", "Movie", 2025) for i in range(300)]
    monkeypatch.setattr("utils.library_source.collect", lambda *a, **k: source)
    real = library_snapshot.copy_catalog
    seen, result = [], []

    def observe(data):
        seen.append(get_ident())
        return real(data)
    monkeypatch.setattr(library_snapshot, "copy_catalog", observe)
    job = IngestWorker(cfg)
    job.finished.connect(result.append)
    try:
        assert manager.submit(job, page, "catalog")
        qtbot.waitUntil(lambda: not manager.running())
        assert accept_snapshot(page, result[0]), result[0].get("error")
        assert len(seen) == 1 and seen[0] != get_ident()
        result[0]["items"][0].tags.append("local")
        assert current_collection(page)["items"][0].tags == []
    finally:
        invalidate_snapshots()


def test_new_subtitle_refreshes_only_sidecar_consumers(qtbot, manager, tmp_path):
    from main import _register_pages
    from ui.main_window import MainWindow

    cfg = ToolkitConfig(library_source="api", release_enabled=False, ai_enabled=False,
                        censor_sync_nfo=False, censor_sync_jellyfin=False)
    w = MainWindow(cfg)
    qtbot.addWidget(w)
    _register_pages(w, cfg)
    scan, generate, audit, center = (w.ensure_page(i) for i in (8, 9, 16, 18))
    lookup = w.ensure_page(7)
    visual = w.ensure_page(6)
    video = str(tmp_path / "example.mp4")
    before = lookup._refresh_version
    center._backups_dirty = False
    audit._preview_plan = {"id": "plan", "actions": []}
    generate._on_generated(video)
    assert lookup._refresh_version == before
    assert video not in visual._media_epochs
    assert scan._refresh_pending and center._backups_dirty
    assert audit._preview_plan is None
    w.close()
