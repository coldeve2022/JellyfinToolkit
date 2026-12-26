"""Operate the remaining workflows through a registered main window, using isolated data."""

import json
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QMessageBox, QPushButton, QDialogButtonBox

import config
from main import _register_pages
from ui.main_window import MainWindow
from ui.services import TaskManager, busy


def click(control):
    assert control.isVisible() and control.isEnabled(), control.objectName()
    QTest.mouseClick(control, Qt.LeftButton)


def nav(window, index):
    button = window._nav_buttons[index]
    if index < 17:
        window.navigation.ensureWidgetVisible(button, 0, 8)
    click(button)
    assert window.stack.currentIndex() == index
    return window._pages[index]


@pytest.fixture
def window(qtbot, monkeypatch):
    monkeypatch.setenv("JELLYFIN_TOOLKIT_OFFLINE", "1")
    from utils import library_source
    monkeypatch.setattr(library_source, "discover_scopes",
                        lambda *a, **k: [{"id": "demo", "name": "Demo", "paths": ["/demo"]}])
    cfg = config.ToolkitConfig(library_source="api", censor_sync_jellyfin=False, censor_sync_nfo=False,
                               release_enabled=False, reduce_motion=True)
    host = MainWindow(cfg)
    qtbot.addWidget(host)
    _register_pages(host, cfg)
    host.resize(900, 600)
    host.show()
    host.activateWindow()
    qtbot.waitUntil(lambda: not TaskManager.instance().running())
    yield host
    host.close()


def test_guide_and_collapsing_navigation(window, qtbot):
    guide = nav(window, 0)
    click(guide.btn_next)
    assert guide.stack.currentIndex() == 1
    click(guide.btn_prev)
    click(guide._dots[4])
    assert "归档" in guide._steps[guide._idx]["title"]
    click(guide._dots[0])
    click(next(b for b in guide.findChildren(QPushButton) if b.text() == "生成字幕"))
    assert window.stack.currentIndex() == 9
    window.setProperty("reduceMotion", False)
    click(window.rail_toggle)
    QTest.qWait(45)
    click(window.rail_toggle)
    qtbot.waitUntil(lambda: window.sidebar.width() == 218)
    window.setProperty("reduceMotion", True)
    click(window.rail_toggle)
    assert window.sidebar.width() == 68
    nav(window, 14)
    QTest.keyClick(window, Qt.Key_K, Qt.ControlModifier)
    qtbot.waitUntil(lambda: window.nav_search.isVisible())
    QTest.keyClicks(window.nav_search, "whisper")
    QTest.keyClick(window.nav_search, Qt.Key_Return)
    assert window.stack.currentIndex() == 9
    assert window.sidebar.width() == 218
    guide = nav(window, 0)
    click(next(b for b in guide.findChildren(QPushButton) if b.text() == "连接媒体库"))
    assert window.stack.currentIndex() == 17
    assert window._pages[17].sections.currentIndex() == 0


def test_settings_cancel_and_failed_probe_never_persist_a_phantom_mapping(window, monkeypatch, qtbot):
    from utils import jellyfin_api
    monkeypatch.setattr(jellyfin_api, "ping", lambda *a: (False, "fixture only"))
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a: "")
    page = nav(window, 17)
    click(page.btn_jf_test)
    assert "API Key" in page.notice.text()
    QTest.keyClicks(page.input_jf_key, "test-only")
    click(page.btn_jf_test)
    qtbot.waitUntil(lambda: not busy(page))
    assert "连接失败" in page.notice.text()
    assert TaskManager.instance().records[-1]["status"] == "failed"
    click(page.mapping_section.toggle)
    click(next(b for b in page.findChildren(QPushButton) if b.text() == "选择本机目录…"))
    assert not page.mapping_table.rowCount()
    click(page.mapping_section.toggle)
    bar = page.sections
    QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(1).center())
    assert page.reduce_motion.isVisible()
    QTest.keyClick(page.reduce_motion, Qt.Key_Space)
    QTest.keyClick(page.combo_theme, Qt.Key_Down)
    assert page.combo_theme.currentData() == "dark"
    click(page.btn_save)
    assert "已保存" in page.notice.text()
    assert config.ToolkitConfig.load().theme == "dark"
    assert not config.ToolkitConfig.load().reduce_motion
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.No)
    click(page.btn_reset)
    assert page.input_jf_key.text() == "test-only"
    from ui.release_settings import edit_release_settings
    edit_release_settings(page.cfg, page)
    assert page.sections.tabText(page.sections.currentIndex()) == "版本检索"
    click(page.release_settings.limits.toggle)
    qtbot.waitUntil(lambda: page.release_settings.limits.body.height() > 40)


def test_scope_is_inline_and_automation_roundtrips_without_writing_media(window, monkeypatch, qtbot, tmp_path):
    from automation import orchestrator
    monkeypatch.setattr(orchestrator, "collect_snapshot", lambda *a, **k: {
        "items": [], "paths": [], "summary": {},
    })
    output = tmp_path / "audit.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(output), ""))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(output), ""))
    page = nav(window, 16)
    bar = window.scope_bar
    assert not page.btn_audit.isEnabled()
    click(bar.choose_button)
    qtbot.waitUntil(lambda: bar.library_list.count() == 1 and not busy(bar))
    assert bar._dialog.window() is window
    click(bar.save_button)
    assert "范围未保存" in bar.catalog_status.text()
    bar.library_list.setCurrentRow(0)
    QTest.keyClick(bar.library_list, Qt.Key_Space)
    click(bar.save_button)
    assert window.cfg.library_scope_ids == ["demo"]
    assert bar._dialog is None and page.btn_audit.isEnabled()
    click(bar.choose_button)
    qtbot.waitUntil(lambda: not busy(bar))
    click(bar._dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Cancel))
    assert bar._dialog is None
    QTest.keyClick(page.cb_check_old, Qt.Key_Space)
    click(page.templates)
    menu = page.templates.menu()
    assert menu.isVisible()
    QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(
        page.templates.action_for(page.btn_save_template)).center())
    assert json.loads(Path(output).read_text(encoding="utf8"))["steps"]["check_old"]
    QTest.keyClick(page.cb_check_old, Qt.Key_Space)
    click(page.templates)
    QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(
        page.templates.action_for(page.btn_load_template)).center())
    assert page.cb_check_old.isChecked()
    QTest.keyClick(page.cb_check_old, Qt.Key_Space)
    click(page.btn_audit)
    qtbot.waitUntil(lambda: not busy(page), timeout=10000)
    assert "审计完成" in page.report_box.toPlainText()
    assert page.output_tabs.currentWidget() is page.report_box
    assert not page.btn_run.isEnabled()
    QTest.keyClick(page.cb_dedup, Qt.Key_Space)
    assert not page._preview_plan
    assert "失效" in page.report_box.toPlainText()
