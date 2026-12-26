"""End-to-end Qt handoffs. The only library and media here are synthetic fixtures."""

from copy import deepcopy
from importlib import import_module

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox, QWidget, QPushButton

from config import ToolkitConfig
from tests.test_round2_library import click, select_tab
from ui.main_window import MainWindow
from ui.routes import PAGE_SPECS
from ui.services import busy, events, invalidate_snapshots, library_payload
from utils.library import Item
from utils.scoring import Scored


@pytest.fixture
def library(qtbot, tmp_path, monkeypatch):
    invalidate_snapshots()
    cfg = ToolkitConfig(
        library_source="api",
        library_scope_confirmed=True,
        ai_enabled=False,
        release_enabled=False,
        reduce_motion=True,
        jellyfin_user_id="synthetic",
    )
    metrics = dict(scans=0, scores=0)
    entries = []
    for i, title in enumerate(("First", "Next", "Judge", "Alpha", "Beta", "Other")):
        path = tmp_path / f"{title}.mp4"
        path.write_bytes(b"synthetic")
        entries.append(
            Item(
                str(i),
                title,
                str(path),
                "Movie",
                2024,
                num="DUO-123" if i in (3, 4) else f"DEMO-0{i + 1}",
                bucket="jav",
                actors=["Actor"],
                tags=["Travel"],
                genres=["Film"],
                size=(i + 1) * 100_000_000,
                is_favorite=i == 0,
            )
        )

    def collect(*args, **kwargs):
        metrics["scans"] += 1
        return deepcopy(entries)

    def rank(items, labels, **kwargs):
        metrics["scores"] += 1
        decisions = ("keep", "like", "review", "delete", "delete", "delete")
        return [
            Scored(
                it,
                s_content=0.5,
                decision="delete" if labels.get(it.id) == "DELETE" else decisions[int(it.id)],
            )
            for it in items
        ]

    monkeypatch.setattr("utils.library_source.collect", collect)
    monkeypatch.setattr("utils.library_source.describe", lambda *_: "本地测试库")
    monkeypatch.setattr("utils.scoring_v2.rank_items", rank)
    monkeypatch.setattr("utils.tools.resolve_tool", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: pytest.fail(str(a[1:])))
    monkeypatch.setattr("workers.trash.trash_file", lambda *a, **k: pytest.fail("unexpected write"))
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    for index, (module, name) in enumerate(PAGE_SPECS):
        factory = getattr(import_module(module), name) if index in range(1, 6) else None
        window.register_factory((lambda cls=factory: cls(cfg)) if factory else QWidget)
    window.resize(1000, 700)
    window.show()
    window.goto_label("库概览")
    scan = window._pages[1]
    click(scan.btn_scan)
    qtbot.waitUntil(lambda: hasattr(scan, "_capability_worker") and not busy(scan), timeout=10000)

    def go(button, index):
        click(button)
        assert window.stack.currentIndex() == index
        page = window._pages[index]
        qtbot.waitUntil(lambda: not busy(page) and page.progress.value() == 100, timeout=10000)
        QTest.qWait(25)
        return page

    yield window, scan, metrics, go
    invalidate_snapshots()


def test_scan_once_score_once_preserve_filtered_archive_and_refresh(library, qtbot, monkeypatch):
    window, scan, metrics, go = library
    profile = go(scan.btn_profile, 2)
    assert profile.profile["n_pos"] == 1
    review = go(profile.review_button, 3)
    assert review.tab_del.rowCount() == 3
    assert profile.items[0] is not review.items[0]
    review.items[0].name = "page-local edit"
    assert profile.items[0].name == "First"
    select_tab(review.main_tabs, 2)
    QTest.keyClicks(review.filter_text, "Beta")
    archive = go(review.btn_archive_review, 4)
    assert [r["name"] for r in archive._delete_rows] == ["Beta"]
    assert len(archive.table.selectionModel().selectedRows()) == 1
    plans = []
    monkeypatch.setattr(
        "ui.pages.delete.ScrollableListDialog.ask",
        lambda *a, **k: plans.append(k["lines"]) or False,
    )
    click(archive.btn_del_sel)
    assert plans == [[review.items[4].path]] and archive.trash_worker is None
    assert window.goto_label("库概览")
    duplicates = go(scan.btn_duplicates, 5)
    assert len(duplicates.groups) == 1
    assert metrics == dict(scans=1, scores=1)
    click(duplicates.btn_load)
    qtbot.waitUntil(lambda: not busy(duplicates))
    assert metrics == dict(scans=1, scores=2)
    window.goto_label("库概览")
    click(scan.btn_scan)
    qtbot.waitUntil(lambda: metrics["scans"] == 2 and not busy(scan))


def test_selected_rows_do_not_expand_to_all_visible_items(library):
    _, scan, metrics, go = library
    review = go(go(scan.btn_profile, 2).review_button, 3)
    select_tab(review.main_tabs, 2)
    review.tab_del.selectRow(1)
    expected = review.tab_del.item(1, 1).text()
    archive = go(review.btn_archive_review, 4)
    assert [row["name"] for row in archive._delete_rows] == [expected]
    assert metrics == dict(scans=1, scores=1)


def test_manual_deletion_feedback_reuses_rerank_no_write(library, qtbot):
    _, scan, metrics, go = library
    review = go(go(scan.btn_profile, 2).review_button, 3)
    click(next(b for b in review.decisions.findChildren(QPushButton) if "删除" in b.text()))
    qtbot.waitUntil(lambda: not busy(review) and review.tab_done.rowCount() == 1)
    select_tab(review.main_tabs, 3)
    archive = go(review.btn_archive_review, 4)
    assert [r["item_id"] for r in archive._delete_rows] == ["2"]
    assert archive.trash_worker is None and metrics == dict(scans=1, scores=2)


@pytest.mark.parametrize("change", ["user", "scope", "feedback", "media", "engine"])
def test_old_handoff_is_rejected_without_extra_work(library, change):
    window, scan, metrics, go = library
    profile = go(scan.btn_profile, 2)
    payload = library_payload(profile)
    if change == "user":
        window.cfg.jellyfin_user_id = "different"
    elif change == "scope":
        window.cfg.library_scope_paths = ["/other"]
    elif change == "feedback":
        events.labels_changed.emit()
    elif change == "engine":
        window.cfg.score_th_delete += 1
    else:
        events.media_changed.emit([])
    assert not window.continue_library("快速打标", payload)
    assert window.stack.currentIndex() == 2
    assert metrics == dict(scans=1, scores=1)


def test_manual_load_each_page_still_forces_fresh_scoring(library):
    """Reference path: use the original sidebar and each page's own primary command."""
    window, _, metrics, go = library
    for label, index in (("喜好画像", 2), ("快速打标", 3), ("删除暂存", 4), ("重复处理", 5)):
        assert window.goto_label(label)
        target = window._pages[index]
        go(target.btn_analyze if index in (2, 3) else target.btn_load, index)
    assert metrics == dict(scans=1, scores=4)


def test_invalidated_archive_does_not_prompt_or_write(library, monkeypatch):
    _, scan, metrics, go = library
    review = go(go(scan.btn_profile, 2).review_button, 3)
    select_tab(review.main_tabs, 2)
    archive = go(review.btn_archive_review, 4)
    events.media_changed.emit([])
    monkeypatch.setattr(
        "ui.pages.delete.ScrollableListDialog.ask",
        lambda *a, **k: pytest.fail("stale confirmation"),
    )
    click(archive.btn_del_sel)
    assert archive.trash_worker is None and "已更新" in archive.summary.text()
    assert not archive._planned_targets(True)


def test_stale_selection_cannot_overwrite_existing_review(library):
    window, scan, _, go = library
    profile = go(scan.btn_profile, 2)
    review = go(profile.review_button, 3)
    select_tab(review.main_tabs, 2)
    archive = go(review.btn_archive_review, 4)
    previous = archive._delete_rows
    assert window.goto_label("快速打标")
    payload = library_payload(review, item_ids=["unknown"])
    assert not window.continue_library("删除暂存", payload)
    assert archive._delete_rows is previous and archive.trash_worker is None


def test_cancelling_requested_handoff_does_not_change_previous_list(library, monkeypatch, qtbot):
    from ui.services import SnapshotAnalyzeWorker

    window, scan, _, go = library
    review = go(go(scan.btn_profile, 2).review_button, 3)
    select_tab(review.main_tabs, 2)
    archive = go(review.btn_archive_review, 4)
    previous = archive._delete_rows
    assert window.goto_label("快速打标")
    original = SnapshotAnalyzeWorker.run

    def cancelled(worker):
        worker.stop()
        original(worker)

    monkeypatch.setattr(SnapshotAnalyzeWorker, "run", cancelled)
    click(review.btn_archive_review)
    qtbot.waitUntil(lambda: not busy(archive))
    assert archive._delete_rows is previous and archive.trash_worker is None
    assert archive.progress.value() == 0
