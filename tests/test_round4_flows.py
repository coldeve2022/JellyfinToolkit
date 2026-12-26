"""Fourth-round acceptance: continue real UI workflows without a live library."""

from pathlib import Path
from threading import Event

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialogButtonBox

from tests import test_round2_shell as shell
from tests.test_input_workflows_followup import drop_urls
from ui.services import CallWorker, TaskManager, busy, events
from utils import library_source

window = shell.window
click = shell.click
nav = shell.nav


def test_connect_unique_account_choose_scope_and_scan_once(window, monkeypatch, qtbot):
    calls = []
    monkeypatch.setattr("utils.jellyfin_api.ping", lambda *a: (True, "test server"))
    monkeypatch.setattr("utils.library_api.list_users", lambda *a: [{"id":"demo", "name":"viewer"}])
    monkeypatch.setattr(library_source, "collect", lambda *a, **k: calls.append("collect") or [])
    monkeypatch.setattr(library_source, "describe", lambda cfg: "模拟数据")
    page = nav(window, 17)
    page.input_jf_server.setText("https://fixture.invalid")
    page.input_jf_key.setText("test-only")
    click(page.btn_jf_test)
    qtbot.waitUntil(lambda: not busy(page))
    assert page.combo_user.currentData() == "demo"
    assert window.cfg.jellyfin_user_id == ""
    click(page.btn_scope)
    bar = window.scope_bar
    qtbot.waitUntil(lambda: bar._dialog is not None and not busy(bar) and bar.library_list.count() == 1)
    assert bar.library_list.item(0).checkState() == Qt.Checked
    assert not calls and not window.cfg.library_scope_confirmed
    click(bar.scan_button)
    qtbot.waitUntil(lambda: calls == ["collect"] and not busy(window._pages[1]))
    assert window.cfg.library_scope_ids == ["demo"]
    assert window.cfg.jellyfin_user_id == "demo"
    assert window.stack.currentIndex() == 1 and bar._dialog is None


def test_multiple_accounts_no_guess_and_cancelled_setup_never_scans(window, monkeypatch, qtbot):
    monkeypatch.setattr("utils.jellyfin_api.ping", lambda *a: (True, "fixture"))
    monkeypatch.setattr("utils.library_api.list_users", lambda *a: [
        {"id":"one", "name":"Alice"}, {"id":"two", "name":"Bob"}])
    page = nav(window, 17)
    page.input_jf_server.setText("https://fixture.invalid")
    page.input_jf_key.setText("test-only")
    click(page.btn_jf_test)
    qtbot.waitUntil(lambda: not busy(page))
    click(page.btn_scope)
    assert window.stack.currentIndex() == 17
    assert not page.combo_user.currentData() and not window.cfg.jellyfin_user_id
    page.combo_user.setCurrentIndex(2)
    click(page.btn_scope)
    bar = window.scope_bar
    qtbot.waitUntil(lambda: bar._dialog is not None and not busy(bar))
    assert window.cfg.jellyfin_user_id == "two"
    click(bar._dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Cancel))
    assert not window.cfg.library_scope_confirmed
    assert window._pages[1]._worker is None


def test_drop_home_sidebar_and_busy_handoff_preserve_queue(window, tmp_path, qtbot):
    one = tmp_path / "one.mp4"
    two = tmp_path / "two.mp4"
    one.write_bytes(b"demo")
    two.write_bytes(b"demo")
    guide = nav(window, 0)
    assert all(drop_urls(guide, [one, one]))
    qtbot.waitUntil(lambda: len(guide._pending_inputs) == 1)
    click(guide._local_buttons["批量生成字幕"])
    page = window._pages[9]
    assert window.stack.currentIndex() == 9
    assert page.list_files.get_all_paths() == [str(one)]
    assert not page.worker and not guide._pending_inputs
    click(window.back_button)
    assert window.stack.currentIndex() == 0
    dest = window._nav_buttons[9]
    window.navigation.ensureWidgetVisible(dest)
    assert not any(drop_urls(dest, [two], Qt.MoveAction))
    assert all(drop_urls(dest, [two]))
    qtbot.waitUntil(lambda: window.stack.currentIndex() == 9)
    assert page.list_files.get_all_paths() == [str(one), str(two)]
    assert not list(tmp_path.glob("*.srt"))
    gate = Event()
    worker = CallWorker(lambda cancel: gate.wait(4))
    assert TaskManager.instance().submit(worker, page, "mock load")
    try:
        nav(window, 0)
        assert all(drop_urls(guide, [two]))
        qtbot.waitUntil(lambda: bool(guide._pending_inputs))
        click(guide._local_buttons["批量生成字幕"])
        assert window.stack.currentIndex() == 0
        assert list(map(Path, guide._pending_inputs)) == [two]
        click(guide._cancel_drop)
        assert not guide._pending_inputs
    finally:
        gate.set()
        qtbot.waitUntil(lambda: not busy(page))


def test_task_origin_returns_without_restarting_and_backup_visited_once(window, qtbot, monkeypatch):
    from utils.file_ops import OperationJournal
    from utils.task_progress import task_history_row

    page = nav(window, 12)
    manager = TaskManager.instance()
    runs = []
    worker = CallWorker(lambda cancel: runs.append(1))
    assert manager.submit(worker, page, "test job")
    qtbot.waitUntil(lambda: not manager.running())
    record = manager.records[-1]
    assert record["origin"] == "repair" and "origin" not in task_history_row(record)
    tasks = nav(window, 18)
    tasks.tasks.selectRow(tasks._rows[record["id"]][0].row())
    click(tasks.btn_origin)
    assert window.stack.currentIndex() == 12 and runs == [1]
    click(window.back_button)
    assert window.stack.currentIndex() == 18
    reads = []
    monkeypatch.setattr(OperationJournal, "all", lambda self: reads.append(1) or [])
    tabs = tasks.tabs.tabBar()
    for index in (1, 0, 1):
        QTest.mouseClick(tabs, Qt.LeftButton, pos=tabs.tabRect(index).center())
        QTest.qWait(40)
        qtbot.waitUntil(lambda: not busy(tasks))
    assert reads == [1]
    events.media_changed.emit([])
    tasks.tabs.setCurrentIndex(0)
    tasks.tabs.setCurrentIndex(1)
    qtbot.waitUntil(lambda: len(reads) == 2 and not busy(tasks))


def test_audit_routes_only_actionable_paths_and_revokes_stale_report(window, tmp_path, qtbot):
    paths = [tmp_path / f"test-{i}.mp4" for i in range(4)]
    for path in paths:
        path.write_bytes(b"test fixture")
    missing, bad, incompatible, unknown = map(str, paths)
    assert window.scope_bar.apply_selection([], [], [str(tmp_path)])
    page = nav(window, 16)
    page._on_report({"status":"planned", "plan":{"id":"test", "actions":[]}, "stages":{
        "subtitles":{"items":[missing, missing]},
        "repair_report":{"corrupted":[bad], "incompatible":[incompatible], "probe_failed":[unknown]},
    }})
    page._on_finished()
    click(page.destinations["批量生成字幕"])
    assert window._pages[9].list_files.get_all_paths() == [missing]
    click(window.back_button)
    click(page.destinations["视频修复转码"])
    assert window._pages[12].file_list.get_all_paths() == [bad, incompatible]
    assert window._pages[12]._worker is None
    click(window.back_button)
    events.media_changed.emit([missing])
    assert page._preview_plan is None and not page._review_inputs
    assert not page.followups.isVisible()


def test_audit_subtitles_reuses_one_index_and_rechecks_next_time(tmp_path, monkeypatch):
    from automation.orchestrator import find_missing_subtitles
    import os

    files = [str(tmp_path / f"movie-{n}.mp4") for n in range(40)]
    real = os.scandir
    scans = []
    def observe(folder):
        if Path(folder) == tmp_path:
            scans.append(folder)
        return real(folder)
    monkeypatch.setattr(os, "scandir", observe)
    assert find_missing_subtitles(files, [".srt"]) == files
    assert len(scans) == 1
    (tmp_path / "movie-0.zh.srt").write_text("fixture")
    assert find_missing_subtitles(files, [".srt"]) == files[1:]
    assert len(scans) == 2
    with pytest.raises(InterruptedError):
        find_missing_subtitles(files, [".srt"], should_stop=lambda: True)


def test_subtitle_selection_rechecks_only_explicit_subset(window, qtbot, tmp_path):
    page = nav(window, 8)
    paths = [tmp_path / f"episode-{i}.mp4" for i in range(3)]
    for path in paths:
        path.write_bytes(b"test")
    page._on_missing_batch(list(map(str, paths)))
    page.result_list.item(1).setSelected(True)
    paths[1].with_suffix(".zh.srt").write_text("new")
    click(page.btn_generate)
    qtbot.waitUntil(lambda: not busy(page))
    assert window.stack.currentIndex() == 8
    assert page.result_list.get_all_paths() == [str(paths[0]), str(paths[2])]
    page.result_list.item(1).setSelected(True)
    click(page.btn_generate)
    qtbot.waitUntil(lambda: window.stack.currentIndex() == 9)
    assert window._pages[9].list_files.get_all_paths() == [str(paths[2])]
