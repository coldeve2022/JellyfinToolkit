"""Exercise processing pages through their real Qt controls with isolated local fixtures."""
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QMessageBox, QPushButton, QTabWidget, QWidget,
)

from config import ToolkitConfig
from ui.pages import lada, repair, subtitle, subtitle_gen, tasks
from ui.services import CallWorker, Events, TaskManager, busy


@pytest.fixture
def session(qapp, qtbot, monkeypatch, tmp_path):
    manager = TaskManager()
    monkeypatch.setattr(TaskManager, "_instance", manager)
    events = Events()
    for page in (subtitle, subtitle_gen, lada, tasks):
        monkeypatch.setattr(page, "events", events)
    for name in ("warning", "information"):
        monkeypatch.setattr(QMessageBox, name, lambda *a, **k: pytest.fail("unexpected popup"))
    video = tmp_path / "test-film.mp4"
    video.write_bytes(b"synthetic media")
    exe = tmp_path / "test-tool.exe"
    exe.touch()
    cfg = ToolkitConfig(min_video_size_mb=0, whisper_tool_path=str(exe), lada_cli_path=str(exe),
                        lada_cpu_affinity="off", lada_vram_gate=False, lada_parallel_workers=1)
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a, **k: ([str(video)], ""))

    def open_page(cls):
        page = cls(cfg)
        qtbot.addWidget(page)
        page.resize(900, 900)
        page.show()
        qapp.processEvents()
        return page

    yield open_page, video, manager, events
    manager.stop_all()
    qtbot.waitUntil(lambda: not manager.running(), timeout=5000)
    manager._timer.stop()
    manager.deleteLater()


def click(widget):
    assert widget.isVisible() and widget.isEnabled(), widget
    QTest.mouseClick(widget, Qt.LeftButton)
    QApplication.processEvents()


def add_file(page):
    click(page.findChild(QPushButton, "input-files-main"))


def menu_click(menu, button):
    click(menu)
    popup = menu.menu()
    action = menu.action_for(button)
    assert action.isEnabled() and popup.isVisible()
    QTest.mouseClick(popup, Qt.LeftButton, pos=popup.actionGeometry(action).center())
    QApplication.processEvents()


def test_scan_rechecks_before_handoff(session, qtbot):
    show, video, _, events = session
    page = show(subtitle.SubtitlePage)
    sent = []
    events.subtitle_ready.connect(sent.append)
    click(page.btn_start)
    assert "请先" in page.status_label.text()
    add_file(page)
    click(page.btn_start)
    qtbot.waitUntil(lambda: not busy(page))
    assert page.result_list.get_all_paths() == [str(video)]
    click(page.btn_generate)
    qtbot.waitUntil(lambda: not busy(page))
    assert sent == [[str(video)]]
    video.with_suffix(".zh.srt").write_text("synthetic")
    click(page.btn_generate)
    qtbot.waitUntil(lambda: not busy(page))
    assert page.result_list.count() == 0 and len(sent) == 1
    click(page.btn_clear)
    assert not page.dir_list.count()


def test_generation_rejects_incomplete_then_installs_valid_output(session, qtbot, monkeypatch):
    show, video, manager, _ = session
    page = show(subtitle_gen.SubtitleGenPage)
    click(page.btn_start)
    assert "请先" in page.lbl_status.text()
    click(page.btn_tool)
    assert page.input_tool.isVisible()
    monkeypatch.setattr(subtitle_gen.whisper_tool, "probe",
                        lambda path, **kwargs: {"ok": True, "options": {"--output_dir", "--sub_formats"}})
    click(page.btn_probe)
    qtbot.waitUntil(lambda: not busy(page))
    assert "--output_dir" in page.tool_options
    click(page.btn_tool)
    add_file(page)
    assert not page.queue_menu.action_for(page.btn_remove).isEnabled()
    QTest.mouseClick(page.list_files.viewport(), Qt.LeftButton,
                     pos=page.list_files.visualItemRect(page.list_files.item(0)).center())
    menu_click(page.queue_menu, page.btn_remove)
    assert not page.list_files.count()
    add_file(page)
    complete = False

    def generate(exe, path, **opts):
        if complete:
            (Path(opts["output_dir"]) / "test-film.srt").write_text(
                "1\n00:00:01,000 --> 00:00:02,000\nhello\n"
            )
        return {"code": 0}

    monkeypatch.setattr(subtitle_gen.whisper_tool, "run_one", generate)
    click(page.btn_start)
    qtbot.waitUntil(lambda: not busy(page))
    assert manager.records[-1]["status"] == "failed" and "失败 1" in page.lbl_status.text()
    complete = True
    click(page.btn_start)
    qtbot.waitUntil(lambda: not busy(page))
    assert video.with_suffix(".srt").is_file() and "成功 1" in page.lbl_status.text()
    menu_click(page.queue_menu, page.btn_clear)
    assert not page.list_files.count()


def test_lada_preserves_device_and_hands_off_only_valid_outputs(session, qtbot, monkeypatch):
    from workers import lada_restore

    show, video, _, events = session
    page = show(lada.LadaPage)
    assert not page.btn_replace.isEnabled()
    click(page.btn_start)
    assert "请先" in page.lbl_status.text()
    click(page.btn_tool)
    monkeypatch.setattr(lada.lada_tool, "probe", lambda path, **kwargs: {
        "ok": True, "options": {"--output", "--input", "--device"}, "presets": [],
        "detection_models": [], "restoration_models": [], "devices": [{"name": "fixture"}],
    })
    click(page.btn_probe)
    qtbot.waitUntil(lambda: not busy(page))
    click(page.parameters.toggle)
    qtbot.waitUntil(lambda: page.combo_device.isVisible())
    QTest.keyClick(page.combo_device, Qt.Key_Home)
    assert page.combo_device.currentData() == ""
    click(page.btn_probe)
    qtbot.waitUntil(lambda: not busy(page))
    assert page.combo_device.currentData() == ""
    add_file(page)
    monkeypatch.setattr(lada_restore.cpu_affinity, "detect_affinity", lambda *args: {})
    monkeypatch.setattr(lada_restore.cpu_affinity, "describe_affinity", lambda _: "")
    monkeypatch.setattr(lada.lada_tool, "validate_output_timing", lambda *a, **kw: (True, "synthetic"))

    def run(cli, path, destination, **kwargs):
        assert kwargs["device"] == ""
        (Path(destination) / "test-film.restored.mp4").write_bytes(b"restored")
        return {"code": 0}

    monkeypatch.setattr(lada.lada_tool, "run_one", run)
    sent = []
    events.restored_ready.connect(lambda new, old: sent.append((new, old)))
    click(page.btn_start)
    qtbot.waitUntil(lambda: not busy(page))
    click(page.btn_replace)
    assert sent == [([str(video.with_suffix(".restored.mp4"))], [str(video)])]
    assert video.read_bytes() == b"synthetic media"


def test_repair_excludes_probe_failures_and_delete_clears_results(session, qtbot, monkeypatch):
    show, video, _, _ = session
    page = show(repair.RepairPage)
    click(page.btn_scan)
    assert "请先" in page.status_label.text()
    add_file(page)
    monkeypatch.setattr("workers.ffmpeg.analyze_video", lambda p: {"probe_failed": True})
    click(page.btn_scan)
    qtbot.waitUntil(lambda: not busy(page))
    assert "无法检测" in page.summary_label.text()
    click(page.btn_start)
    assert "没有匹配" in page.status_label.text()
    monkeypatch.setattr("workers.ffmpeg.analyze_video",
                        lambda p: {"is_corrupted": False, "is_compatible": True})
    click(page.btn_scan)
    qtbot.waitUntil(lambda: not busy(page))
    assert "正常 1" in page.summary_label.text()
    monkeypatch.setattr("workers.ffmpeg.analyze_video",
                        lambda p: {"is_corrupted": True, "is_compatible": False})
    click(page.btn_scan)
    qtbot.waitUntil(lambda: not busy(page))
    assert "损坏 1" in page.summary_label.text()
    repaired = []

    def repair_fixture(self, path, stats):
        repaired.append(path)
        stats["repaired"] += 1

    monkeypatch.setattr("workers.ffmpeg._ffmpeg_path", lambda: "synthetic")
    monkeypatch.setattr(repair.FFmpegRepairWorker, "_resolve_codec", lambda self: None)
    monkeypatch.setattr(repair.FFmpegRepairWorker, "_do_repair", repair_fixture)
    if page.cb_skip_small.isChecked():
        QTest.keyClick(page.cb_skip_small, Qt.Key_Space)
    click(page.btn_start)
    qtbot.waitUntil(lambda: not busy(page))
    assert repaired == [video] and "完成" in page.status_label.text()
    QTest.mouseClick(page.file_list.viewport(), Qt.LeftButton,
                     pos=page.file_list.visualItemRect(page.file_list.item(0)).center())
    QTest.keyClick(page.file_list, Qt.Key_Delete)
    assert not page.result_table.rowCount() and not page.btn_start.isEnabled()


def test_tasks_stop_and_confirm_synthetic_recovery(session, qtbot):
    from utils.trash import trash_file
    show, video, manager, _ = session
    page = show(tasks.TaskCenterPage)
    gate = Event()
    owner = QWidget()
    qtbot.addWidget(owner)
    worker = CallWorker(lambda cancel: gate.wait(3))
    assert manager.submit(worker, owner, "测试任务")
    try:
        click(page.btn_stop)
    finally:
        gate.set()
    qtbot.waitUntil(lambda: not manager.running())
    assert "已取消" in page.summary.text()
    tabs = page.findChild(QTabWidget)
    bar = tabs.tabBar()
    QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(1).center())
    assert tabs.currentIndex() == 1
    buttons = {b.text(): b for b in page.findChildren(QPushButton)}
    restore = buttons["恢复选中备份…"]
    assert not restore.isEnabled()
    assert trash_file(str(video))[0]
    click(buttons["刷新备份记录"])
    qtbot.waitUntil(lambda: not busy(page))
    row = next(i for i in range(page.backups.rowCount())
               if page.backups.item(i, 2).text() == str(video))
    QTest.mouseClick(page.backups.viewport(), Qt.LeftButton,
                     pos=page.backups.visualItemRect(page.backups.item(row, 0)).center())

    def accept():
        box = QApplication.activeModalWidget()
        QTest.mouseClick(box.button(QMessageBox.Yes), Qt.LeftButton)

    QTimer.singleShot(50, accept)
    click(restore)
    qtbot.waitUntil(lambda: not busy(page))
    assert video.read_bytes() == b"synthetic media"
    assert "已恢复" in page.backup_details.toPlainText()
