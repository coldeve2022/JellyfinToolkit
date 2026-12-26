"""Processing controls in the actual shell, including menus and dependent settings."""

from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QScrollArea

from config import ToolkitConfig
from ui.main_window import MainWindow
from ui.pages import subtitle, subtitle_gen, repair, lada, tasks
from ui.services import busy
from ui.workflow import ActionBar, PageHeader
from utils import tools


@pytest.fixture
def opened(qapp, qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "resolve_tool", lambda *a, **kw: None)
    exe = tmp_path / "synthetic.exe"
    exe.touch()
    cfg = ToolkitConfig(reduce_motion=True, whisper_tool_path=str(exe),
                        whisper_overwrite=True, lada_cli_path=str(exe))

    def open_in_window(page_class):
        window = MainWindow(cfg)
        qtbot.addWidget(window)
        page = page_class(cfg)
        window.register_page(page)
        window.resize(900, 600)
        window.show()
        qapp.processEvents()
        return page

    return open_in_window


def click(control):
    assert control.isVisible() and control.isEnabled()
    QTest.mouseClick(control, Qt.LeftButton)
    QTest.qWait(15)


@pytest.mark.parametrize("page_class", [
    subtitle.SubtitlePage, subtitle_gen.SubtitleGenPage, lada.LadaPage, repair.RepairPage,
])
def test_one_explicit_footer_and_no_idle_stop(opened, page_class):
    page = opened(page_class)
    footer = page._action_footer
    assert page.findChild(PageHeader)
    assert page.window().findChildren(ActionBar) == [footer]
    assert footer.primary is page.btn_start
    assert not page.btn_stop.isVisible()
    assert footer.isVisible() and not footer.progress.isVisible()
    scroll = page.parentWidget().parentWidget()
    assert isinstance(scroll, QScrollArea)
    assert scroll.horizontalScrollBar().maximum() == 0
    assert not scroll.isAncestorOf(footer)
    assert not page.isAncestorOf(footer)


def test_whisper_protection_and_parameter_dependencies(opened, qtbot, monkeypatch, tmp_path):
    page = opened(subtitle_gen.SubtitleGenPage)
    video = tmp_path / "fixture.mp4"
    video.write_bytes(b"synthetic video")
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *args: ([str(video)], ""))
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(tmp_path))
    click(page.file_actions.files_button)
    click(page.btn_output)
    assert page.input_out.text() == str(tmp_path)
    page.input_out.clear()
    assert page.chk_only_missing.isChecked() and not page.chk_overwrite.isVisible()
    click(page.chk_only_missing)
    assert page.chk_overwrite.isVisible() and page.chk_overwrite.isChecked()
    click(page.chk_only_missing)
    click(page.parameters.toggle)
    assert page.spin_batch.isVisible()
    QTest.keyClick(page.combo_device, Qt.Key_Down)
    assert page.combo_device.currentData() == "cpu"
    assert not page.chk_batch.isEnabled() and not page.spin_batch.isVisible()
    QTest.keyClick(page.combo_device, Qt.Key_Home)
    assert page.chk_batch.isEnabled() and page.spin_batch.isVisible()
    click(page.chk_batch)
    assert not page.spin_batch.isVisible()
    click(page.parameters.toggle)
    assert not page.combo_device.isVisible()
    caption = video.with_suffix(".srt")
    caption.write_text("added by another editor")
    calls = []
    monkeypatch.setattr(subtitle_gen.whisper_tool, "run_one", lambda *a, **kw: calls.append(kw))
    click(page.btn_start)
    qtbot.waitUntil(lambda: not busy(page))
    assert not calls and "跳过 1" in page.lbl_status.text()
    assert not page.worker.cfg.whisper_overwrite and page.cfg.whisper_overwrite
    assert caption.read_text() == "added by another editor"


def test_lada_resource_controls_follow_hardware_and_keep_drafts(opened):
    page = opened(lada.LadaPage)
    assert not page.parameters.body.isVisible()
    click(page.parameters.toggle)
    assert page.chk_gate.isEnabled()
    if not page.chk_gate.isChecked():
        QTest.keyClick(page.chk_gate, Qt.Key_Space)
    assert page.gate_fields.isVisible()
    page.spin_high.setValue(7.5)
    QTest.keyClick(page.combo_device, Qt.Key_Home)
    assert not page.gate_fields.isVisible() and not page.chk_gate.isEnabled()
    QTest.keyClick(page.combo_device, Qt.Key_End)
    assert page.gate_fields.isVisible() and page.spin_high.value() == 7.5
    QTest.keyClick(page.combo_affinity, Qt.Key_End)
    assert page.input_affinity.isVisible()
    page.input_affinity.setText("0-3")
    QTest.keyClick(page.combo_affinity, Qt.Key_Home)
    assert not page.input_affinity.isVisible()
    QTest.keyClick(page.combo_affinity, Qt.Key_End)
    assert page.input_affinity.text() == "0-3"


def test_backup_and_feedback_actions_require_selection(opened):
    page = opened(tasks.TaskCenterPage)
    assert not page.btn_restore.isEnabled()
    page._render_backups([("operation", {"id": "fake", "source": "test"})])
    page.backups.selectRow(0)
    assert page.btn_restore.isEnabled()
    page.backups.clearSelection()
    assert not page.btn_restore.isEnabled()
    assert not page.btn_adopt_legacy.isEnabled()


def test_lada_scan_checks_the_visible_destination_before_enqueueing(qtbot, monkeypatch, tmp_path):
    from utils import library_source
    from utils.file_ops import mapped_output_directory

    cfg = ToolkitConfig(lada_output_pattern="{orig_file_name}.custom.mp4")
    page = lada.LadaPage(cfg)
    qtbot.addWidget(page)
    page.show()
    video = tmp_path / "film.mp4"
    video.write_bytes(b"synthetic")
    output_dir = tmp_path / "draft"
    page.input_out.setText(str(output_dir))
    target = mapped_output_directory(str(video), str(output_dir)) / "film.custom.mp4"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing output")
    monkeypatch.setattr(library_source, "collect", lambda *a, **kw: [SimpleNamespace(path=str(video))])
    click(page.btn_scan)
    qtbot.waitUntil(lambda: not busy(page) and "没有待修复" in page.lbl_status.text())
    assert not page.list_files.count() and not cfg.lada_output_dir
    assert target.read_bytes() == b"existing output"
    page.input_out.clear()
    click(page.btn_scan)
    qtbot.waitUntil(lambda: not busy(page) and page.list_files.count() == 1)
    assert page.list_files.get_all_paths() == [str(video)]
