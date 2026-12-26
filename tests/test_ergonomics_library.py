"""Small-window page workflows. Go through real menu popups and Qt events."""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox, QPushButton

from tests import test_round2_library as library
from tests.test_round2_library import choose, click, select_tab
from ui.services import busy
from ui.workflow import ActionBar, PageHeader

open_page = library.open_page


def load_page(open_page, qtbot, module, cls):
    page = open_page(module, cls)
    page.window().resize(900, 600)
    assert page.findChild(PageHeader)
    if module == "review":
        click(page.btn_analyze)
    else:
        footer = page._action_footer
        assert isinstance(footer, ActionBar)
        click(footer.primary)
    qtbot.waitUntil(lambda: page.progress.value() == 100 and not busy(page), timeout=10000)
    if module == "insight":
        qtbot.waitUntil(lambda: hasattr(page, "_capability_worker") and not busy(page))
    QTest.qWait(45)
    return page


def reachable(button):
    assert button.isEnabled() and button.isVisible()
    assert button.visibleRegion().contains(button.rect().center()), button.text()


def test_overview_drills_down_without_losing_filter(open_page, qtbot):
    page = load_page(open_page, qtbot, "insight", "InsightPage")
    assert not page.btn_stop.isVisible()
    select_tab(page.tabs, 1)
    QTest.keyClicks(page.table_search.input, "1987")
    assert "显示 1 /" in page.table_search.count.text()
    select_tab(page.tabs, 2)
    assert page.db_label.isVisible() and page.log.isVisible()
    select_tab(page.tabs, 1)
    assert page.table_search.input.text() == "1987"
    assert "显示 1 /" in page.table_search.count.text()


def test_profile_chart_and_ai_menu_use_original_commands(open_page, qtbot, monkeypatch):
    page = load_page(open_page, qtbot, "profile", "ProfilePage")
    QTest.keyClick(page.chart_choice, Qt.Key_Down)
    assert page.actor_card.isVisible() and not page.tag_card.isVisible()
    QTest.keyClick(page.chart_choice, Qt.Key_Down)
    assert not page.actor_card.isVisible() and page.tag_card.isVisible()
    notices = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a: notices.append(a[1]))
    choose(page._action_footer.more, page.btn_ai)
    assert notices == ["未启用 AI"] and page._ai_worker is None
    reachable(page.btn_export)


def test_review_actions_stay_in_reach_and_restore_skipped_by_menu(open_page, qtbot):
    page = load_page(open_page, qtbot, "review", "ReviewPage")
    decisions = page.decisions.findChildren(QPushButton)
    assert len(decisions) == 4
    for button in decisions:
        reachable(button)
    click(next(b for b in decisions if b.text().startswith("跳过")))
    assert not page.decisions.isVisible() and "2" in page._skipped
    choose(page.tools_button, page._restore_skipped_btn)
    assert page.deck_ids == ["2"] and not page.btn_undo.isEnabled()
    assert page.decisions.isVisible()
    previous = page._order_mode
    choose(page.tools_button, page._order_btn)
    assert page._order_mode != previous
    choose(page.tools_button, page.btn_log)
    assert page.log_dialog.isVisible()
    page.log_dialog.close()


def test_delete_selection_is_explicit_and_not_reused_after_filter(open_page, qtbot):
    page = load_page(open_page, qtbot, "delete", "DeletePage")
    assert not page.btn_del_sel.isEnabled()
    choose(page.selection_menu, page.btn_sel_all)
    assert "2 项" in page.selected_count.text()
    reachable(page.btn_del_sel)
    QTest.keyClicks(page.table_search.input, "Gamma")
    assert "1 项" in page.selected_count.text()
    choose(page.selection_menu, page.btn_sel_clear)
    assert not page.btn_del_sel.isEnabled()
    select_tab(page.tabs, 2)
    assert not page.selection_bar.isVisible() and not page._action_footer.isVisible()


def test_manual_list_keeps_working_without_library_scope(open_page, qtbot, tmp_path):
    page = open_page("delete", "DeletePage")
    page.cfg.library_scope_confirmed = False
    page.window()._update_scope_pages()
    assert not page.btn_load.isEnabled()
    select_tab(page.tabs, 1)
    page.manual_list.files_dropped.emit([str(tmp_path / "Gamma.mp4")])
    choose(page.selection_menu, page.btn_sel_all)
    reachable(page.btn_del_sel)
    assert page._planned_targets(True) == [(str(tmp_path / "Gamma.mp4"), None)]


def test_dedup_feedback_precedes_confirmation(open_page, qtbot):
    page = load_page(open_page, qtbot, "dedup", "DedupPage")
    assert "已勾选 1 项" in page.selection_note.text()
    assert not page._action_footer.more.action_for(page.adopt_ai).isEnabled()
    page.tree.setCurrentItem(page.tree.topLevelItem(0))
    QTest.keyClick(page.tree, Qt.Key_Space)
    qtbot.waitUntil(lambda: not page.btn_all.isEnabled())
    assert "请取消勾选" in page.selection_note.text()
    choose(page._action_footer.more, page.btn_reset)
    reachable(page.btn_all)
    assert len(page._planned_targets()) == 1


def test_closing_review_cannot_leave_log_or_popup_visible(open_page, qtbot):
    page = open_page("review", "ReviewPage")
    choose(page.tools_button, page.btn_log)
    assert page.log_dialog.isVisible()
    click(page.tools_button)
    assert page.tools_button.menu().isVisible()
    page.window().close()
    qtbot.waitUntil(
        lambda: not page.tools_button.menu().isVisible() and not page.log_dialog.isVisible(),
        timeout=1000,
    )
