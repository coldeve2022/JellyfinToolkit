"""Cross-page interaction contracts. Run with real Qt controls, no user profile."""
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox, QWidget, QPushButton, QHBoxLayout, QVBoxLayout

from ui.disclosure import Disclosure
from ui.workflow import ActionBar, ActionMenu, PageHeader
from tests import test_round2_shell as scenarios
from tests.test_round2_shell import click, nav

workspace = scenarios.window


def test_group_memory_and_keyboard_search(workspace):
    host = workspace
    heading, indexes = next((h, ids) for h, ids in host._headings if 9 in ids)
    host.navigation.ensureWidgetVisible(heading)
    click(heading)
    assert all(host._nav_buttons[i].isHidden() for i in indexes)
    host.nav_search.setFocus()
    host.nav_search.setText("字幕")
    assert not host._nav_buttons[9].isHidden()
    QTest.keyClick(host.nav_search, Qt.Key_Down)
    assert host._nav_buttons[9].property("suggested")
    QTest.keyClick(host.nav_search, Qt.Key_Return)
    assert host.stack.currentIndex() == 9
    assert heading.isChecked() and not host._nav_buttons[9].isHidden()
    assert not host._nav_buttons[9].property("suggested")
    assert host._pages[9].findChild(PageHeader)


def test_search_by_field_and_revert_changes_across_sections(workspace, qtbot):
    page = nav(workspace, 17)
    old = page.spin_merge_max_parts.value()
    page.search.setText("最大分集数")
    assert page.sections.isHidden()
    assert not page.input_jf_server.isVisible()
    group = next(g for g in page._sections["分集合并"] if isinstance(g, Disclosure) and g.isVisible())
    click(group.toggle)
    assert page.spin_merge_max_parts.isVisible()
    page.spin_merge_max_parts.setValue(42 if old != 42 else 34)
    page.search.setText("nonexistent-preference")
    assert page.no_results.isVisible()
    page.open_section("外观")
    assert not page.search.text()
    QTest.keyClick(page.combo_theme, Qt.Key_Down)
    qtbot.waitUntil(lambda: page.btn_revert.isEnabled())
    click(page.btn_revert)
    assert page.combo_theme.currentData() == page.cfg.theme == "light"
    assert page.spin_merge_max_parts.value() == old
    assert page.btn_save.text() == "保存设置"
    assert not page.btn_revert.isEnabled()


def test_conditional_fields_preserve_drafts_and_restore_error_context(workspace, monkeypatch):
    page = nav(workspace, 17)
    page.combo_source.setCurrentIndex(page.combo_source.findData("db"))
    assert page.input_db.isVisible()
    page.input_db.setText("fixture-only.db")
    page.combo_source.setCurrentIndex(page.combo_source.findData("api"))
    assert page.input_db.isHidden() or not page.input_db.isVisible()
    assert page.input_db.text() == "fixture-only.db"
    page.open_section("分析与 AI")
    page.ai_enabled.setChecked(True)
    page.input_ai_model.setText("draft-model")
    page.ai_enabled.setChecked(False)
    assert not page.input_ai_model.isVisible()
    page.ai_enabled.setChecked(True)
    assert page.input_ai_model.isVisible() and page.input_ai_model.text() == "draft-model"
    page.spin_th_keep.setValue(40)
    page.spin_th_delete.setValue(50)
    page.open_section("外观")
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[2]))
    click(page.btn_save)
    assert errors and page.spin_th_delete.isVisible()
    assert page.cfg.score_th_keep != 40


def test_release_settings_show_only_relevant_options(workspace):
    page = nav(workspace, 17)
    page.open_section("版本检索")
    settings = page.release_settings
    settings.sources["supjav"].setChecked(True)
    settings.supjav_mode.setCurrentIndex(settings.supjav_mode.findData("direct"))
    assert not settings.engines["bing"].isVisible()
    assert settings.browser_button.isVisible()
    settings.supjav_mode.setCurrentIndex(settings.supjav_mode.findData("index"))
    assert settings.engines["bing"].isVisible()
    assert not settings.browser_button.isVisible()
    settings.sources["supjav"].setChecked(False)
    assert not settings.supjav_mode.isVisible()
    settings.sources["supjav"].setChecked(True)
    assert settings.supjav_mode.currentData() == "index"


def test_window_docks_declared_controls_and_menu_only(workspace):
    page = QWidget()
    root = QVBoxLayout(page)
    near_object = QHBoxLayout()
    local_button = QPushButton("选择文件")
    near_object.addWidget(local_button)
    root.addLayout(near_object)
    extra = QPushButton("导出记录")
    stop = QPushButton("停止")
    stop.setEnabled(False)
    bar = page._action_footer = ActionBar(QPushButton("处理"), running=(stop,), more=(extra,))
    root.addWidget(bar)
    workspace.register_page(page)
    workspace.stack.setCurrentIndex(workspace.stack.count() - 1)
    assert local_button.parent() is page
    assert bar.parentWidget() is workspace.stack.currentWidget()
    assert stop.isHidden()
    stop.setEnabled(True)
    assert stop.isVisible()
    assert isinstance(bar.more, ActionMenu)
    extra.setEnabled(False)
    assert not bar.more.action_for(extra).isEnabled()
    click(bar.more)
    assert bar.more.menu().isVisible()
    workspace._navigate(0)
    assert not bar.more.menu().isVisible()
