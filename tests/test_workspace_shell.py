"""Offline interaction tests for the shared shell, logs, and destructive action guards."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QAbstractAnimation, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QMessageBox, QWidget

from config import ToolkitConfig
from ui import theme
from ui.main_window import MainWindow
from ui.routes import GROUPS, NAV_ITEMS, PINNED, matches
from ui.pages.settings import SettingsPage
from ui.widgets import LogPanel, MultiPickDialog, ScrollableListDialog


@pytest.fixture
def shell(qtbot, monkeypatch):
    from utils import library_source

    monkeypatch.setattr(library_source, "describe", lambda _: "模拟连接")
    cfg = ToolkitConfig(library_source="api")
    previous = theme.get_theme_name()
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    for _ in NAV_ITEMS:
        window.register_factory(QWidget)
    window.resize(900, 600)
    window.show()
    yield window
    window.close()
    theme.set_current(previous)


def test_navigation_routes_are_unique_and_reachable(shell, qtbot):
    indices = [i for _, group in GROUPS for i in group] + list(PINNED)
    assert sorted(indices) == list(range(len(NAV_ITEMS)))
    assert matches("WHISPER 字幕") == [9]
    assert matches("恢复") == [18]
    shell.nav_search.setText("no possible match")
    assert shell._no_matches.isVisible()
    assert all(shell._nav_buttons[i].isVisible() for i in PINNED)
    shell.nav_search.setText("whisper")
    QTest.keyClick(shell.nav_search, Qt.Key_Return)
    assert shell.stack.currentIndex() == 9
    assert not shell.nav_search.text()
    assert shell._nav_buttons[9].isChecked()
    shell._navigate(5)
    shell._navigate(13)
    shell._navigate(13)
    assert [i for i, b in enumerate(shell._nav_buttons) if b.isChecked()] == [13]
    assert shell.stack.currentWidget().geometry() == shell.stack.contentsRect()
    QTest.qWait(34)
    assert shell.stack.currentWidget().pos() == shell.stack.contentsRect().topLeft()


def test_media_settings_route_and_reduced_motion_keep_drafts(shell):
    shell._page_factories[17] = lambda: SettingsPage(shell.cfg)
    shell.open_media_settings()
    page = shell._pages[17]
    assert page.input_whisper_tool.isVisible()
    page.input_whisper_tool.setText("unsaved-tool")
    page.open_section("外观")
    assert not page.input_whisper_tool.isVisible()
    assert page.btn_save.isVisible()
    page.reduce_motion.setChecked(True)
    assert not shell.cfg.reduce_motion
    shell._navigate(2)
    assert shell.stack.currentWidget().geometry() == shell.stack.contentsRect()
    assert shell._nav_buttons[2]._animation.state() == QAbstractAnimation.Stopped
    shell.open_media_settings()
    assert page.input_whisper_tool.text() == "unsaved-tool"
    assert shell.cfg.whisper_tool_path != "unsaved-tool"


def test_log_stays_readable_and_literal(qtbot):
    panel = LogPanel()
    qtbot.addWidget(panel)
    panel.resize(350, 100)
    panel.show()
    panel.log("\n".join(f"row {i}" for i in range(200)))
    bar = panel.verticalScrollBar()
    assert bar.value() == bar.maximum() > 0
    bar.setValue(8)
    panel.log_error("<b>name</b> & details\nsecond line")
    assert bar.value() == 8
    assert panel.toPlainText().endswith("<b>name</b> & details\nsecond line")
    bar.setValue(bar.maximum())
    panel.log("next")
    assert bar.value() == bar.maximum()
    panel.log("line\n" * 5100)
    assert panel.document().blockCount() <= 5000


def test_repeated_filtering_never_multiplies_callbacks(qtbot):
    calls = []

    class Picker(MultiPickDialog):
        def _remember(self, item):
            calls.append(item.text())
            super()._remember(item)

    dialog = Picker(values=["one", "two"])
    qtbot.addWidget(dialog)
    for text in ("o", "on", "", "tw", ""):
        dialog.search.setText(text)
    dialog.list.item(0).setCheckState(Qt.Checked)
    assert calls == ["one"]
    assert dialog.selected_values() == ["one"]


def test_default_is_light_but_existing_dark_profile_is_preserved():
    assert ToolkitConfig.load().theme == "light"
    ToolkitConfig(theme="dark", reduce_motion=True).save()
    cfg = ToolkitConfig.load()
    assert cfg.theme == "dark" and cfg.reduce_motion


def test_glass_controls_allow_retargeting_and_native_events(shell, qtbot):
    shell._page_factories[17] = lambda: SettingsPage(shell.cfg)
    shell.open_media_settings()
    page = shell._pages[17]
    bar = page.sections
    page.open_section("外观")
    QTest.qWait(38)
    previous = bar._spring.x
    page.open_section("版本检索")
    assert bar._spring.x == pytest.approx(previous, abs=.01)
    qtbot.waitUntil(lambda: bar._spring.state() == QAbstractAnimation.Stopped)
    assert bar._spring.x == bar._spring.target
    shell.open_guide_target("设置")
    assert bar.tabText(bar.currentIndex()) == "连接"
    button = page.btn_save
    calls = []
    button.clicked.disconnect()
    button.clicked.connect(lambda: calls.append(1))
    QTest.mouseMove(button, button.rect().center())
    QTest.mousePress(button, Qt.LeftButton)
    assert button._glass_light.testAttribute(Qt.WA_TransparentForMouseEvents)
    assert button._glass_light._pressure > 0
    qtbot.waitUntil(lambda: button._glass_light._pressure >= .8)
    QTest.mouseRelease(button, Qt.LeftButton)
    assert calls == [1]


def test_busy_transfer_and_declined_queue_leave_source_visible(shell, monkeypatch):
    from main import _connect_transfer
    from PySide6.QtCore import QObject, Signal
    from ui.pages.replace import ReplacePage
    from ui import services

    class Sender(QObject):
        request = Signal(list)

    sender = Sender()
    shell._navigate(0)
    page = ReplacePage(shell.cfg, shell)
    page.list_library.add_item("kept", "existing.mp4")
    _connect_transfer(shell, sender.request, "视频版本管理", "receive_originals", page)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.No)
    with monkeypatch.context() as patched:
        patched.setattr(services.TaskManager.instance(), "running", lambda owner=None: True)
        sender.request.emit(["new.mp4"])
        assert "任务" in shell.statusBar().currentMessage()
    sender.request.emit(["new.mp4"])
    assert shell.stack.currentIndex() == 0
    assert page.list_library.get_all_paths() == ["existing.mp4"]


def test_empty_audit_can_be_reviewed_but_never_executed(shell):
    from ui.pages.automation import AutomationPage

    page = AutomationPage(shell.cfg, shell)
    page._on_report({"status": "planned", "plan": {"id": "empty", "actions": []},
                     "stages": {"subtitles": {"missing": 14}}})
    page._on_finished()
    assert page._preview_plan["id"] == "empty"
    assert "缺失 14" in page.report_box.toPlainText()
    assert not page.btn_run.isEnabled()


def test_lada_handoff_uses_installed_paths_and_only_successes(shell, tmp_path, monkeypatch):
    from pathlib import Path
    from ui.pages.lada import LadaPage
    from utils.file_ops import mapped_output_directory
    from workers import lada_restore

    cfg = shell.cfg
    cfg.lada_output_dir = str(tmp_path / "out")
    cfg.lada_output_pattern = "{orig_file_name}.custom.mp4"
    cfg.lada_validate_output = False
    cfg.lada_vram_gate = False
    cfg.lada_parallel_workers = 1
    cfg.lada_cpu_affinity = "off"
    video = tmp_path / "input.mp4"
    video.write_bytes(b"test")
    sources = [str(video), str(tmp_path / "missing.mp4")]
    monkeypatch.setattr(lada_restore.cpu_affinity, "detect_affinity", lambda *args: {})
    monkeypatch.setattr(lada_restore.cpu_affinity, "describe_affinity", lambda _: "")

    def fake_tool(cli, path, dest, **kwargs):
        if path != str(video):
            return {"code": 1, "error": "synthetic failure"}
        (Path(dest) / "input.custom.mp4").write_bytes(b"test output")
        return {"code": 0}

    monkeypatch.setattr(lada_restore.lada_tool, "run_one", fake_tool)
    worker = lada_restore.LadaRestoreWorker(cfg, sources, "dummy")
    worker.run()
    expected = mapped_output_directory(str(video), cfg.lada_output_dir) / "input.custom.mp4"
    assert expected.read_bytes() == b"test output"
    page = LadaPage(cfg, shell)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
    page._on_finished(worker.stats)
    assert page._outputs == [str(expected)]
    assert page._originals == [str(video)]
    assert "失败 1" in page.lbl_status.text()


def test_review_dialog_defaults_to_cancel(qtbot):
    dialog = ScrollableListDialog(title="review", headline="synthetic", lines=["item"] * 500)
    qtbot.addWidget(dialog)
    dialog.show()
    box = dialog.findChild(QDialogButtonBox)
    assert box.button(QDialogButtonBox.Cancel).isDefault()
    QTest.keyClick(dialog, Qt.Key_Return)
    assert not dialog.isVisible()
    assert dialog.result() == QDialog.DialogCode.Rejected


def test_settings_discard_stale_plan_and_never_announce_failed_start(shell, monkeypatch):
    from ui.pages import settings

    page = SettingsPage(shell.cfg, shell)
    calls = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: calls.append(args[1]))
    monkeypatch.setattr(settings, "start_task", lambda *a, **k: False)
    monkeypatch.setattr(ScrollableListDialog, "ask", lambda *a, **k: True)
    page.input_jf_server.setText("https://fixture.invalid")
    page.input_jf_key.setText("synthetic")
    page._scan_jellyfin()
    assert "未启动" in page.jf_plan_box.toPlainText()
    page.input_jf_server.setText("https://different.invalid")
    data = {"plan": [{"name": "test", "removed": ["example"]}]}
    page._jf_scan.finished.emit(data)
    assert not page._jf_plan
    assert not page.btn_jf_clean.isEnabled()
    page._show_jf_plan(data)
    page._clean_jellyfin()
    assert page.btn_jf_clean.isEnabled()
    assert not calls


def test_automation_failed_rescan_revokes_stale_plan(shell, monkeypatch):
    from ui.pages import automation

    page = automation.AutomationPage(shell.cfg, shell)
    page._on_report({"status": "planned", "plan": {"id": "old", "actions": [{"path": "fake"}]}})
    monkeypatch.setattr(automation, "start_task", lambda *a, **k: False)
    page._start(False)
    assert not page._preview_plan
    assert not page.btn_run.isEnabled()
    assert page.btn_audit.isEnabled()
    assert page.progress.value() == 0


def _luminance(hex_color):
    values = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    rgb = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in values]
    return sum(a * b for a, b in zip(rgb, (.2126, .7152, .0722)))


@pytest.mark.parametrize("name", ["dark", "light"])
def test_body_actions_and_progress_remain_legible(name):
    colors = theme.theme(name)
    for text, surface in (
        ("text_primary", "bg_dark"), ("text_secondary", "bg_card"), ("text_muted", "bg_card"),
        ("text_primary", "progress"), ("text_secondary", "glass_top"),
        ("selection_text", "danger"), ("selection_text", "accent"), ("selection_text", "success"),
        ("warning", "bg_card"), ("danger", "bg_card"),
    ):
        a, b = sorted((_luminance(colors[text]), _luminance(colors[surface])))
        assert (b + .05) / (a + .05) >= 4.5, (name, text, surface)
