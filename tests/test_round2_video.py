"""Exercise actual Qt buttons with synthetic files. No server or production path."""
from pathlib import Path
import sqlite3
from threading import Event

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QMessageBox, QPushButton

from config import ToolkitConfig
from ui.services import busy


@pytest.fixture
def show(qtbot, monkeypatch):
    pages = []
    monkeypatch.setenv("JELLYFIN_TOOLKIT_OFFLINE", "1")

    def open_page(cls):
        page = cls(ToolkitConfig(library_source="api", release_enabled=False, release_sources=[],
                                 censor_visual_enabled=False, censor_sync_nfo=False,
                                 censor_sync_jellyfin=False))
        qtbot.addWidget(page)
        pages.append(page)
        page.resize(960, 800)
        page.show()
        QTest.qWait(25)
        return page
    yield open_page
    for page in pages:
        page.shutdown()
        qtbot.waitUntil(lambda: not busy(page))


def click(button):
    assert button.isVisible() and button.isEnabled(), button.text()
    QTest.mouseClick(button, Qt.LeftButton)


def choose_action(menu, control):
    click(menu)
    popup = menu.menu()
    action = menu.action_for(control)
    assert popup.isVisible() and action.isEnabled()
    QTest.mouseClick(popup, Qt.LeftButton, Qt.NoModifier, popup.actionGeometry(action).center())
    assert not popup.isVisible()


def switch_tab(tabs, index):
    strip = tabs.tabBar()
    QTest.mouseClick(strip, Qt.LeftButton, Qt.NoModifier, strip.tabRect(index).center())
    assert tabs.currentIndex() == index


def choose_row(table, row, modifier=Qt.NoModifier):
    rect = table.visualItemRect(table.item(row, 0))
    QTest.mouseClick(table.viewport(), Qt.LeftButton, modifier, rect.center())


def test_pixel_review_filters_and_disabled_sync(show, qtbot, tmp_path):
    from censor.models import VideoVerdict
    from ui.pages.censorship import CensorshipPage
    from ui.services import TaskManager

    page = show(CensorshipPage)
    qtbot.waitUntil(lambda: page._history_worker is not None and not busy(page))
    history = next(row for row in reversed(TaskManager.instance().records)
                   if row["title"] == "加载全部像素化历史")
    assert history["status"] == "succeeded" and history["progress"] == 100
    for name in ("east", "west"):
        page._on_item(VideoVerdict(path=str(tmp_path / f"{name}.mp4")))
    QTest.keyClicks(page.search, "east")
    visible = [i for i in range(2) if not page.table.isRowHidden(i)]
    assert len(visible) == 1
    choose_row(page.table, visible[0])
    assert Path(page._current.path).name == "east.mp4"
    click(page.btn_clear_filters)
    assert not page.search.text() and all(not page.table.isRowHidden(i) for i in range(2))
    click(page.btn_next)
    assert Path(page._current.path).name == "west.mp4"
    assert "关闭" in page.sync_status.text()


def test_release_deselect_drops_action_context(show, qtbot, tmp_path, monkeypatch):
    from ui.pages.censor_replace import CensorReplacePage, NumberRow

    page = show(CensorReplacePage)
    qtbot.waitUntil(lambda: not busy(page._refresh_owner))
    click(page.btn_lookup_new)
    assert "没有可检索" in page.lbl_summary.text() and not busy(page)
    page._rows = {key: NumberRow(label, [str(tmp_path / f"{label}.mp4")])
                  for key, label in (("ABC123", "ABC-123"), ("DEF456", "DEF-456"))}
    page._fill_table()
    QTest.keyClicks(page.search, "ABC")
    visible = [i for i in range(2) if not page.table.isRowHidden(i)]
    assert len(visible) == 1
    choose_row(page.table, visible[0])
    assert page._current_key == "ABC123" and page.files.rowCount() == 1
    choose_row(page.table, visible[0], Qt.ControlModifier)
    assert not page._selected_rows()
    assert not page._current_key and page.files.rowCount() == 0
    calls = []
    monkeypatch.setattr(page, "_lookup", lambda **kw: calls.append(kw))
    click(page.panel.btn_lookup)
    assert not calls and "先选" in page.lbl_summary.text()
    click(page.btn_clear_filters)
    assert len(page._visible_rows()) == 2
    page._focus_numbers = {"ABC123"}
    choose_row(page.table, next(i for i in range(2) if page.table.item(i, 0).text() == "DEF-456"))
    click(page.panel.btn_lookup)
    assert not calls and "范围" in page.lbl_summary.text()


def test_preview_container_change_reaches_review_then_cancel(show, qtbot, tmp_path, monkeypatch):
    from ui.pages.replace import ReplacePage
    from ui.widgets import ScrollableListDialog

    page = show(ReplacePage)
    files = [tmp_path / "ABC-123.mkv", tmp_path / "ABC-123.mp4"]
    for role, path in zip(("restored", "library"), files):
        path.write_bytes(b"fixture")
        monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a: ([str(path)], ""))
        click(page.findChild(QPushButton, f"input-files-{role}"))
    QTest.keyClick(page.match_mode, Qt.Key_End)
    assert page.match_mode.currentData() == "release"
    click(page.btn_preview)
    qtbot.waitUntil(lambda: not busy(page))
    assert page.pairs.item(0, 3).text() == "要转封装"
    review = []
    monkeypatch.setattr(ScrollableListDialog, "ask", lambda *a, **kw: review.append(kw) or False)
    click(page.btn_start)
    assert review and "转封装" in review[0]["notes"]
    assert all(path.read_bytes() == b"fixture" for path in files)
    page.list_library.setCurrentRow(0)
    QTest.keyClick(page.list_library, Qt.Key_Delete)
    assert not page.btn_start.isEnabled() and not page.pairs.rowCount()
    assert "原文件" in page.stats.text()


def test_merge_queue_changes_revoke_old_actions(show, tmp_path, qtbot, monkeypatch):
    from ui.pages.merge import MergePage
    from utils.merge import EpisodeGroup, MergePlan, PartFile, PartProbe

    page = show(MergePage)
    click(page.btn_scan)
    assert "添加" in page.status_label.text()
    page._on_files_dropped([str(tmp_path)])
    group = EpisodeGroup(number="ABC123", status="ready", parts=[
        PartFile(path=str(tmp_path / f"clip{n}.mp4"), name=f"clip{n}.mp4", stem=f"clip{n}",
                 number="ABC123", part_index=n, part_kind="cd", probe=PartProbe(ok=True))
        for n in (1, 2)])
    page._plan = MergePlan(groups=[group], unrecognized=[], stats={})
    page._group_map = {group.number: group}
    page._populate_tree()
    choose_action(page.selection_menu, page.btn_select_none)
    assert not page.btn_merge_checked.isEnabled()
    choose_action(page.selection_menu, page.btn_select_all)
    assert page.btn_merge_checked.isEnabled()
    gate = Event()
    page._merged[group.number] = {"use_tree_selection": True, "output": "previous.mp4"}
    monkeypatch.setattr("ui.pages.merge.discover_pending_merged_outputs", lambda groups: gate.wait(3) and {})
    try:
        choose_action(page._action_footer.more, page.btn_rediscover)
        assert "正在检测" in page.status_label.text()
    finally:
        gate.set()
    qtbot.waitUntil(lambda: not busy(page))
    assert "检测到 0" in page.status_label.text()
    assert not page.btn_replace.isEnabled() and not page._merged
    page.file_list.setCurrentRow(0)
    QTest.keyClick(page.file_list, Qt.Key_Delete)
    assert page._plan is None and page.tree.topLevelItemCount() == 0
    assert not page.btn_merge_checked.isEnabled() and not page.btn_delete_checked.isEnabled()


def test_nfo_preview_is_read_only_and_can_stop(show, qtbot, tmp_path, monkeypatch):
    from ui.pages.nfo_fix import NFOPage
    from utils import nfo

    page = show(NFOPage)
    choose_action(page._action_footer.more, page.btn_ai)
    assert "添加文件夹" in page.log_panel.toPlainText()
    original = tmp_path / "film.ts.nfo"
    original.write_text("film.ts", encoding="utf8")
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a: str(tmp_path))
    click(page.findChild(QPushButton, "input-folders-main"))
    click(page.btn_preview)
    qtbot.waitUntil(lambda: not busy(page))
    assert page.btn_start.isEnabled() and page._plan
    assert original.read_text(encoding="utf8") == "film.ts"
    gate = Event()
    monkeypatch.setattr(nfo, "preview_nfo_fixes", lambda *a, **kw: gate.wait(3) and [])
    try:
        click(page.btn_preview)
        click(page.btn_stop)
    finally:
        gate.set()
    qtbot.waitUntil(lambda: not busy(page))
    assert not page.btn_start.isEnabled() and not page.btn_stop.isEnabled()
    assert page._plan is None and "取消" in page.log_panel.toPlainText()


def test_database_inspection_and_path_change_reset(show, qtbot, tmp_path, monkeypatch):
    from ui.pages.db_tools import DBToolsPage

    page = show(DBToolsPage)
    db = tmp_path / "fixture.db"
    conn = sqlite3.connect(db)
    conn.executescript("CREATE TABLE demo(id INTEGER); INSERT INTO demo VALUES(1);")
    conn.close()
    before = db.read_bytes()
    page.db_path_input.setText(str(db))
    inspect = next(b for b in page.findChildren(QPushButton) if "检查数据库结构" in b.text())
    click(inspect)
    qtbot.waitUntil(lambda: not busy(page))
    assert "demo: 1 行" in page.inspect_output.toPlainText()
    assert db.read_bytes() == before
    switch_tab(page.tabs, 1)
    click(page.btn_transfer)
    assert "迁移目标" in page.trans_log.toPlainText() and db.read_bytes() == before
    page.trans_log.log("previous database")
    page.trans_progress.setValue(100)
    page.db_path_input.clear()
    assert not page.inspect_output.toPlainText()
    assert not page.trans_log.toPlainText() and page.trans_progress.value() == 0
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    switch_tab(page.tabs, 0)
    click(inspect)
    assert not warnings and "选择" in page.inspect_output.toPlainText()


def test_stop_read_only_database_inspection(show, qtbot, tmp_path, monkeypatch):
    from ui.pages.db_tools import DBInspectWorker, DBToolsPage

    page = show(DBToolsPage)
    page.db_path_input.setText(str(tmp_path / "sample.db"))
    gate = Event()
    monkeypatch.setattr(DBInspectWorker, "run", lambda self: gate.wait(3))
    try:
        click(next(b for b in page.findChildren(QPushButton) if "检查数据库结构" in b.text()))
        click(page.btn_inspect_stop)
    finally:
        gate.set()
    qtbot.waitUntil(lambda: not busy(page))
    assert "已取消" in page.inspect_output.toPlainText()
    assert not page.btn_inspect_stop.isEnabled()
