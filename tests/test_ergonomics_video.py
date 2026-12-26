"""Operate video workflows in the real shell with isolated data and Qt events."""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QScrollArea

from config import ToolkitConfig
from main import _register_pages
from ui.main_window import MainWindow
from ui.services import busy
from ui.workflow import PageHeader
from tests.test_round2_video import click, choose_action, switch_tab


@pytest.fixture
def app_window(qapp, qtbot, monkeypatch):
    monkeypatch.setenv("JELLYFIN_TOOLKIT_OFFLINE", "1")
    cfg = ToolkitConfig(
        library_source="api", release_enabled=False, censor_sync_nfo=False,
        censor_sync_jellyfin=False, censor_visual_enabled=False, reduce_motion=True,
    )
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    _register_pages(window, cfg)
    window.resize(900, 600)
    window.show()
    window.activateWindow()
    yield window
    window.close()


def open_page(window, index):
    control = window._nav_buttons[index]
    window.navigation.ensureWidgetVisible(control)
    click(control)
    QTest.qWait(25)
    assert window.stack.currentIndex() == index
    page = window._pages[index]
    assert page.findChild(PageHeader).isVisible()
    return page


def test_merge_selection_follows_current_tab_and_recovery_is_lazy(app_window, monkeypatch):
    reads = []
    monkeypatch.setattr("ui.pages.merge.load_journal", lambda: reads.append("read") or [])
    page = open_page(app_window, 15)
    assert not reads
    assert page._action_footer.isVisible()
    assert page.btn_scan.isVisible() and page.btn_merge_checked.isVisible()
    assert not page.btn_repair_scan.isVisible() and not page.btn_rollback.isVisible()
    assert not page.btn_stop.isVisible()
    assert not page._action_footer.more.action_for(page.btn_delete_checked).isEnabled()
    assert not page.tabs.widget(0).verticalScrollBar().maximum()
    page._set_stop_enabled(True)
    assert page.btn_stop.isVisible()
    switch_tab(page.tabs, 1)
    assert page.maintenance_stop.isVisible()
    click(page.maintenance_stop)
    assert not page.maintenance.isVisible()
    assert not page._action_footer.isVisible()
    click(page.btn_repair_scan)
    assert reads == ["read"] and not page.btn_repair_start.isEnabled()
    switch_tab(page.tabs, 2)
    assert page.btn_rollback.isVisible() and not page.btn_rollback.isEnabled()
    assert "暂无" in page.rollback_hint.text() and len(reads) == 2
    switch_tab(page.tabs, 0)
    assert page._action_footer.isVisible() and not page.maintenance.isVisible()
    click(page.logs.toggle)
    assert page.log_panel.isVisible()


def test_pairing_and_recovery_actions_are_scoped(app_window, tmp_path):
    page = open_page(app_window, 10)
    assert not page.btn_verify.isVisible()
    choose_action(page._action_footer.more, page.btn_reload)
    assert "暂无" in page.stats.text()
    page._add_to_library([str(tmp_path / "test.mp4")])
    click(page.btn_preview)
    assert "本地新版本" in page.stats.text()
    switch_tab(page.results, 1)
    assert page.log_panel.isVisible() and page.log_panel.toPlainText()
    QTest.keyClick(page.match_mode, Qt.Key_End)
    assert not page._action_footer.more.action_for(page.btn_reload).isEnabled()
    choose_action(page._action_footer.more, page.btn_clear)
    assert not page.list_library.count()


def test_filters_and_review_menus_are_reachable_at_minimum_size(app_window, qtbot):
    page = open_page(app_window, 6)
    qtbot.waitUntil(lambda: page._history_worker is not None and not busy(page))
    assert not page.combo_favorite.isVisible()
    click(page.advanced.toggle)
    assert page.combo_favorite.isVisible() and page.btn_extra.isVisible()
    click(page.advanced.toggle)
    click(page.sync_details.toggle)
    assert page.data_status.isVisible() and "关闭" in page.sync_status.text()
    click(page.sync_details.toggle)
    choose_action(page.evidence_menu, page.btn_refresh_evidence)
    assert not busy(page)
    release = open_page(app_window, 7)
    qtbot.waitUntil(lambda: not busy(release._refresh_owner))
    assert not release.filter_bar.isVisible()
    click(release.advanced.toggle)
    assert release.filter_bar.isVisible()
    QTest.keyClicks(release.filter_bar.value, "ABC")
    click(release.filter_bar.add)
    assert len(release._rules) == 1
    click(release.advanced.toggle)
    assert release.lbl_active_filters.isVisible()
    click(release.btn_clear_filters)
    assert not release._rules and not release.lbl_active_filters.isVisible()
    choose_action(release.more, release.btn_export)
    assert "空" in release.lbl_summary.text()


@pytest.mark.parametrize("width,height", [(900, 600), (1280, 800)])
def test_file_and_database_pages_expose_next_step_without_scrolling(app_window, width, height):
    app_window.resize(width, height)
    page = open_page(app_window, 13)
    assert page.btn_preview.isVisible() and not page.btn_start.isEnabled()
    assert not page.btn_stop.isVisible() and not page.btn_ai.isVisible()
    choose_action(page._action_footer.more, page.btn_ai)
    assert "文件夹" in page.log_panel.toPlainText()
    db = open_page(app_window, 14)
    assert db.inspect_output.isVisible() and not db.btn_transfer.isVisible()
    switch_tab(db.tabs, 1)
    assert db.btn_transfer.isVisible() and not db.inspect_output.isVisible()
    click(db.btn_transfer)
    assert "目标数据库" in db.trans_log.toPlainText()
    for area in app_window.stack.currentWidget().findChildren(QScrollArea):
        if area.isVisible():
            assert not area.horizontalScrollBar().maximum()
