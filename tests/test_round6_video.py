"""Local, deterministic pressure tests for review and release delivery."""
from threading import Event

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from censor import CensorOptions, CensorService, VideoVerdict
from censor.models import ProcessingStatus
from censor.releases.models import Availability, ReleaseReport
from config import ToolkitConfig
from ui.censor_scan import CensorScanWorker
from ui.pages.censor_replace import CensorReplacePage, NumberRow
from ui.pages.censorship import CensorshipPage
from ui.services import busy


@pytest.fixture
def review(qtbot):
    page = CensorshipPage(ToolkitConfig(
        library_source="api", release_enabled=False, censor_visual_enabled=False,
        censor_sync_nfo=False, censor_sync_jellyfin=False,
    ))
    qtbot.addWidget(page)
    page._cancel_startup()
    yield page
    page.shutdown()
    qtbot.waitUntil(lambda: not busy(page), timeout=5000)


def test_capture_only_obeys_memory_budget(tmp_path, monkeypatch):
    monkeypatch.setattr("ui.censor_scan.os.cpu_count", lambda: 32)
    service = CensorService(dict(censor_sample_width=3840, censor_sample_height=2160,
                                 censor_memory_mb=64), data_dir=tmp_path)
    worker = CensorScanWorker(service, [], CensorOptions(
        detect_visual=False, evidence_only=True, evidence_frames=24,
    ), workers=16)
    assert worker._workers == 1


def test_cancelled_analysis_is_resumable_not_completed(qapp, qtbot, tmp_path, monkeypatch):
    path = tmp_path / "movie.mp4"
    path.touch()
    service = CensorService(dict(censor_visual_enabled=False), data_dir=tmp_path / "state")
    entered, release = Event(), Event()

    def probe(path, options, **kwargs):
        entered.set()
        release.wait(5)
        return VideoVerdict(path=path, status=ProcessingStatus.CANCELLED)

    monkeypatch.setattr(service, "probe", probe)
    worker = CensorScanWorker(service, [str(path)], CensorOptions(force=True, detect_visual=False))
    frames = []
    worker.task_status.connect(frames.append)
    worker.start()
    try:
        qtbot.waitUntil(entered.is_set, timeout=5000)
        worker.stop()
    finally:
        release.set()
        assert worker.wait(5000)
    qapp.processEvents()
    assert worker.jobs.pending() == [str(path)]
    assert frames[-1]["completed"] == 0 and frames[-1]["total"] == 1
    assert frames[-1]["progress"] == 0 and frames[-1]["phase"] == "已停止"


def test_paused_gui_never_accumulates_unbounded_capture_signals(review, qtbot, tmp_path, monkeypatch):
    paths = [tmp_path / f"movie{i}.mp4" for i in range(32)]
    for path in paths:
        path.touch()
    requested = []

    def capture(path, **kwargs):
        requested.append(path)
        return VideoVerdict(path=path, detector_runs={"review.frames": {"status": "completed"}})

    monkeypatch.setattr(review._service, "refresh_evidence", capture)
    worker = CensorScanWorker(review._service, [str(p) for p in paths],
                              CensorOptions(detect_visual=False, evidence_only=True), workers=1)
    worker.limit_delivery(4)
    worker.delivery_context = review._scan_context()
    worker.media_epochs = {}
    worker.item_done.connect(review._queue_scan_item)
    # Holding the GUI consumer is intentional. A stop must also release a
    # producer blocked on its next send, even if rendering never resumes.
    monkeypatch.setattr(review._render_timer, "start", lambda: None)
    worker.start()
    try:
        qtbot.waitUntil(lambda: len(review._pending_results) == 4, timeout=4000)
        QTest.qWait(100)
        assert len(requested) <= 5 and worker.isRunning()
        review._media_changed([review._pending_results[0].path])
        qtbot.waitUntil(lambda: len(requested) == 6)
        assert len(review._pending_results) <= 4
    finally:
        worker.stop()
        assert worker.wait(3000)


def test_bulk_render_checks_context_per_batch_and_keeps_every_final_row(review, qtbot, monkeypatch):
    checks, projections = [], []
    current = review._scan_context()
    original = review._filter_projection

    def project():
        projections.append(len(review._results))
        return original()

    monkeypatch.setattr(review, "_scan_context", lambda: checks.append(1) or current)
    monkeypatch.setattr(review, "_filter_projection", project)
    count = 1200
    for i in range(count):
        result = VideoVerdict(path=f"synthetic-{i:04}.mp4", cache_hit=True)
        result._delivery_context = current
        review._queue_item(result)
    stale = VideoVerdict(path="stale.mp4")
    stale._delivery_context = "prior library"
    review._queue_item(stale)
    qtbot.waitUntil(lambda: not review._pending_results, timeout=12000)
    assert review.table.rowCount() == count and "stale.mp4" not in review._results
    assert 1 <= len(checks) < count // 2
    assert sum(projections) <= count * 2
    assert f"当前显示 {count}" in review._stats_label.text()


def test_release_report_burst_preserves_sorted_identity_selection_and_filter(qtbot, monkeypatch):
    page = CensorReplacePage(ToolkitConfig(library_source="api", release_enabled=False, release_sources=[]))
    qtbot.addWidget(page)
    page.show()
    qtbot.waitUntil(lambda: not busy(page._refresh_owner))
    page._rows = {f"A{i:05}": NumberRow(f"A{i:05}", [f"fixture-{i}.mp4"]) for i in range(500)}
    page._fill_table()
    page.table.sortItems(2, Qt.DescendingOrder)
    page.table.selectRow(0)
    selected = page._current_key
    original = page._filter
    calls = []
    monkeypatch.setattr(page, "_filter", lambda: calls.append(1) or original())
    requested = []

    def cached_report(number, **kwargs):
        requested.append(number)
        return ReleaseReport(number=number, availability=Availability.CONFIRMED, cache_hit=True)

    monkeypatch.setattr(page._release, "lookup", cached_report)
    expected = set(page._rows)
    try:
        # Offscreen menus have no guaranteed screen position or mouse grab.
        # Start through the real menu and prove the command reached the worker
        # before checking for idle (also true before any work has started).
        QTest.mouseClick(page.more, Qt.LeftButton)
        popup = page.more.menu()
        action = page.more.action_for(page.btn_lookup_all)
        qtbot.waitUntil(popup.isVisible)
        assert action.isEnabled()
        popup.setActiveAction(action)
        with qtbot.waitSignal(page.btn_lookup_all.clicked, timeout=2500):
            QTest.keyClick(popup, Qt.Key_Return)
        qtbot.waitUntil(lambda: bool(requested))
        qtbot.waitUntil(lambda: not busy(page) and page._worker is None, timeout=10000)
        assert len(requested) == len(expected) == 500 and set(requested) == expected, (
            len(requested), sorted(expected - set(requested))[:5], page.lbl_summary.text()
        )
        assert not page._pending_reports and len(calls) < 100
        assert page._current_key == selected
        received = {key for key, row in page._rows.items() if row.report and row.report.number == key}
        assert received == expected and page.table.rowCount() == 500, (
            len(received), sorted(expected - received)[:5], page.lbl_summary.text()
        )
        for i in range(page.table.rowCount()):
            item = page.table.item(i, 0)
            assert page._row_items[item.data(Qt.UserRole)] is item
        page.apply_theme()
        assert len(calls) < 100
        page.state_filter.setCurrentIndex(page.state_filter.findData("todo"))
        assert all(page.table.isRowHidden(i) for i in range(page.table.rowCount()))
    finally:
        page.shutdown()
        qtbot.waitUntil(lambda: not busy(page))


def test_filter_change_during_cache_check_never_launches_old_releases(qtbot, monkeypatch):
    page = CensorReplacePage(ToolkitConfig(library_source="api", release_enabled=False, release_sources=[]))
    qtbot.addWidget(page)
    page.show()
    qtbot.waitUntil(lambda: not busy(page._refresh_owner))
    page._rows = {"ABC123": NumberRow("ABC-123", ["fixture.mp4"])}
    page._fill_table()
    entered, gate = Event(), Event()
    sent = []

    def delayed(*args):
        entered.set()
        gate.wait(3)
        return {}

    monkeypatch.setattr(page._release, "fresh_many", delayed)
    monkeypatch.setattr(page._release, "lookup", lambda number, **kwargs: sent.append(number))
    try:
        QTest.mouseClick(page.btn_lookup_new, Qt.LeftButton)
        qtbot.waitUntil(entered.is_set)
        page._set_column_values("state", {"none"})
    finally:
        gate.set()
    qtbot.waitUntil(lambda: not busy(page))
    assert not sent and "未启动旧范围" in page.lbl_summary.text()
    assert not page.btn_stop.isEnabled()
    page.shutdown()


def test_missing_file_is_reported_in_total_and_retry_queue(qapp, tmp_path):
    service = CensorService(dict(censor_visual_enabled=False), data_dir=tmp_path)
    worker = CensorScanWorker(service, [str(tmp_path / "missing.mp4")], CensorOptions(detect_visual=False))
    rows, snapshots = [], []
    worker.task_status.connect(snapshots.append)
    worker.item_done.connect(rows.append)
    worker.run()
    assert len(rows) == 1 and rows[0].status == ProcessingStatus.FAILED
    assert snapshots[-1]["failed"] == snapshots[-1]["completed"] == snapshots[-1]["total"] == 1
    assert worker.jobs.retry_failed() == 1
