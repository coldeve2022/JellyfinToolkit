"""Operate the real shell, including the shared task history and stage handoffs."""
from pathlib import Path
import json

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog

import config
from automation import intake
from main import _register_pages
from tests.test_intake_library import case as library_case, media as media_fixture, sql  # noqa: F401
from tests.test_intake_flow import setup_flow as setup_flow
from tests.test_intake_local import env as local_fixture, video
from tests.test_input_workflows_followup import drop_urls
from tests.test_round2_shell import click, nav
from ui.main_window import MainWindow
from ui.services import TaskManager, busy
from ui.widgets import ScrollableListDialog

media = media_fixture
local_env = local_fixture


@pytest.fixture
def host(setup_flow, qtbot, monkeypatch):
    cfg, src, dst, nfo, _ = setup_flow
    cfg.reduce_motion = True
    cfg.censor_sync_jellyfin = cfg.censor_sync_nfo = cfg.release_enabled = False
    cfg.whisper_device = "cpu"
    cfg.whisper_tool_path = str(src.parent / "demo-tool.exe")
    w = MainWindow(cfg)
    _register_pages(w, cfg)
    qtbot.addWidget(w)
    w.resize(1100, 720)
    w.show()
    w.activateWindow()
    yield w, src, dst
    w.close()
    qtbot.waitUntil(lambda: not TaskManager.instance().running(), timeout=8000)


def wait(p, qtbot, phase=None):
    qtbot.waitUntil(lambda: not p.running and not busy(p), timeout=25000)
    if phase:
        assert p.batch and p.batch["phase"] == phase, (p.notice.text(), p.log.toPlainText())


def test_library_path_from_guide_to_recovery(host, qtbot, monkeypatch):
    from tests.test_intake_subtitles import CAPTION
    import workers.intake_subtitles as engine

    w, src, dst = host
    old = dst.read_bytes()
    guide = nav(w, 0)
    assert all(drop_urls(guide, [src]))
    qtbot.waitUntil(lambda: bool(guide._pending_inputs))
    click(guide.intake_button)
    assert w.stack.currentIndex() == 16
    page = w._pages[16]
    p = page.intake
    wait(p, qtbot, "paired")
    assert p.isVisible() and not page.btn_audit.isVisible()
    assert p.primary.isEnabled() and p.next_action == "apply"
    assert p.model.rowCount() == 1
    key = p.batch["id"]
    click(p.select_all)
    assert not p.primary.isEnabled()
    click(p.select_all)
    answers, review = [False, True, True, True, True], []

    def approve(*a, **kw):
        review.append(kw)
        return answers.pop(0)

    monkeypatch.setattr(ScrollableListDialog, "ask", approve)
    click(p.primary)
    assert dst.read_bytes() == old and not p.running
    assert str(dst) in review[-1]["lines"][0]
    click(p.primary)
    wait(p, qtbot, "ready")
    assert src.read_bytes() == dst.read_bytes()
    assert sql(w.cfg, "SELECT Id FROM BaseItems") == [("A",)]
    assert p.alternative == "verify"
    click(p.alt)
    wait(p, qtbot, "subtitles")
    assert p.next_action == "generate"
    monkeypatch.setattr(engine, "recognize", lambda *a, **kw: (CAPTION.encode(), 0, "fixture"))
    click(p.primary)
    wait(p, qtbot, "subtitles")
    srt = dst.with_suffix(".srt")
    assert not srt.exists() and p.next_action == "approve"
    click(p.primary)
    wait(p, qtbot, "subtitles")
    assert "今天" in str(review[-1]["lines"]) and srt.is_file()
    click(p.keep)
    wait(p, qtbot, "done")
    click(p.new)
    assert not p.batch
    center = nav(w, 18)
    record = next(r for r in reversed(center.manager.records) if r.get("intake_id") == key)
    center.tasks.selectRow(center._rows[record["id"]][0].row())
    click(center.btn_origin)
    wait(p, qtbot, "done")
    assert p.batch["id"] == key and p.isVisible()
    click(p.more)
    menu = p.more.menu()
    assert menu.isVisible()
    QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(p.more.action_for(p.undo)).center())
    wait(p, qtbot, "rolled_back")
    assert not answers
    assert dst.read_bytes() == old and not srt.exists() and src.is_file()
    assert "test-only" not in intake.report(p.batch)


def test_ctrl_k_and_real_direct_compression_without_yingjian(host, local_env, qtbot, monkeypatch):
    w, _, _ = host
    w.cfg.jellyfin_db_path = w.cfg.yj_cli = w.cfg.yj_catalogue = ""
    w.cfg.library_scope_paths = []
    w.cfg.library_scope_confirmed = False
    w.cfg.merge_ffmpeg_path = local_env.ffmpeg
    row = video(local_env, "试用片段.mp4", subtitle=True)
    target = Path(row["dst"])
    original = target.read_bytes()
    w.nav_search.setFocus()
    QTest.keyClicks(w.nav_search, "ltx")
    QTest.keyClick(w.nav_search, Qt.Key_Return)
    assert w.stack.currentIndex() == 16 and not w.scope_bar._dialog
    p = w._pages[16].intake
    assert p.isVisible()
    QTest.mouseClick(p.modes, Qt.LeftButton, pos=p.modes.tabRect(1).center())
    assert p.mode == "direct"
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *args: ([str(target)], ""))
    click(p.files_button)
    wait(p, qtbot, "paired")
    assert p.batch["direct"] and p.backend.currentData() == "local"
    click(p.primary)
    wait(p, qtbot, "planned")
    assert target.read_bytes() == original, p.log.toPlainText()
    monkeypatch.setattr(ScrollableListDialog, "ask", lambda *a, **kw: True)
    click(p.primary)
    wait(p, qtbot, "done")
    assert target.stat().st_size < len(original) and p.undo.isEnabled()
    p.undo.click()
    wait(p, qtbot, "rolled_back")
    assert target.read_bytes() == original


def test_inputs_and_history_use_toolkit_configuration(host, qtbot, tmp_path):
    w, src, dst = host
    replace = nav(w, 10)
    replace.list_restored.add_item(src.name, str(src))
    click(replace.intake_button)
    p = w._pages[16].intake
    wait(p, qtbot, "paired")
    key = p.batch["id"]
    assert p.batch["rows"][0]["dst"] == str(dst)
    assert replace.list_restored.count() == 1
    p.settings.click()
    settings = w._pages[17]
    assert settings.yj_section.toggle.isChecked() and settings.input_yj_cli.isVisible()
    settings.input_yj_cli.setText(str(tmp_path / "YingJianCLI.exe"))
    settings.input_yj_catalogue.setText(str(tmp_path / "Data" / "catalogue.sqlite"))
    click(settings.btn_save)
    assert config.ToolkitConfig.load().yj_catalogue == str(tmp_path / "Data" / "catalogue.sqlite")
    click(w.back_button)
    assert p.isVisible() and p.batch["id"] == key
    data = json.loads((config.DATA_DIR / "task_history.json").read_text(encoding="utf8"))
    assert any(r.get("intake_id") == key for r in data)
    assert str(src) not in str(data)


def test_checkmarks_persist_and_filter_never_selects_hidden_rows(host, qtbot):
    w, src, dst = host
    assert w.open_intake([str(src)])
    p = w._pages[16].intake
    wait(p, qtbot, "paired")
    original = dst.read_bytes()
    idx = p.model.index(0, 0)
    assert p.model.setData(idx, Qt.Unchecked, Qt.CheckStateRole)
    key = p.batch["id"]
    assert intake.Store().load(key)["rows"][0]["selected"] is False
    click(p.new)
    assert p.open_batch(key)
    wait(p, qtbot, "paired")
    assert not p.primary.isEnabled()
    p.search.setText("no-match")
    assert not p.select_all.isVisible() and not p.primary.isEnabled()
    p.search.clear()
    assert p.select_all.isVisible()
    click(p.select_all)
    assert p.primary.isEnabled() and dst.read_bytes() == original


def test_detached_external_writer_protects_other_pages(host, qtbot):
    from ui.services import CallWorker
    w, _, _ = host
    page = nav(w, 16)
    manager = TaskManager.instance()
    folder = intake.batch_root()
    folder.mkdir(exist_ok=True, parents=True)
    (folder / "monitor").write_text("f"*32, encoding="ascii")
    operations = []
    assert not manager.submit(CallWorker(lambda stop: operations.append("write")), page, "write", True)
    assert "重连" in manager.start_error
    assert manager.submit(CallWorker(lambda stop: operations.append("read")), page, "read")
    qtbot.waitUntil(lambda: not manager.running(page))
    assert operations == ["read"]
