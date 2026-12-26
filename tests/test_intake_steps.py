"""Public entry points for partial work. All media and library data are disposable."""
from uuid import uuid4

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from automation import intake
from tests.test_intake_checks import cfg as cfg, metadata as metadata, synthetic as synthetic
from tests.test_intake_flow import run, setup_flow as setup_flow
from tests.test_intake_ui import host as host, library_case as library_case, media as media, wait
from tests.test_round2_shell import click
from ui.widgets import ScrollableListDialog


@pytest.mark.parametrize("route, compress, subs", [
    ("full", True, True), ("original", False, True),
    ("compact", True, False), ("verify_only", False, False),
])
def test_steps_survive_reopen_and_never_skip_library_verification(setup_flow, route, compress, subs):
    settings, src, dst, nfo, key = setup_flow
    old = dst.read_bytes()
    b = run(settings, key, "scan", route=route, inputs=[str(src)])
    row_id = b["rows"][0]["id"]
    applied = run(settings, key, "apply", b["rev"], ids=[row_id])
    assert applied["phase"] == ("ready" if compress else "verify")
    assert bool(intake.Store().recent("compress")) == compress
    assert intake.Store().recent("verify")[0][0] == key
    if not compress:
        with pytest.raises(ValueError):
            run(settings, key, "prepare", applied["rev"])
    checked = run(settings, key, "verify", applied["rev"])
    row = checked["rows"][0]
    assert row["verification"]["ok"] and row["verification"]["dbsize"]
    assert checked["route"] == route
    assert checked["phase"] == ("subtitles" if subs else "checked")
    assert ("subtitle" in row) == subs
    assert key in [r[0] for r in intake.Store().recent("finish")]
    if not subs:
        for command in ("approve", "generate", "preview", "clean", "route"):
            with pytest.raises(ValueError):
                run(settings, key, command, checked["rev"], ids=[row_id])
    done = run(settings, key, "finish", checked["rev"])
    assert done["phase"] == "done" and not intake.Store().recent("finish")
    run(settings, key, "rollback", done["rev"])
    assert dst.read_bytes() == old


def test_pair_only_requires_explicit_route_and_review(setup_flow):
    settings, src, dst, nfo, key = setup_flow
    old = dst.read_bytes(), nfo.read_bytes()
    b = run(settings, key, "scan", route="pair", inputs=[str(src)])
    assert intake.Store().recent("apply")[0][0] == key
    ids = [b["rows"][0]["id"]]
    with pytest.raises(ValueError, match="只做配对"):
        run(settings, key, "apply", b["rev"], ids=ids)
    with pytest.raises(ValueError):
        run(settings, key, "route", b["rev"], route="unsafe")
    edited = run(settings, key, "route", b["rev"], route="original")
    assert edited["phase"] == "paired" and edited["rev"] > b["rev"]
    with pytest.raises(ValueError, match="批次已变化"):
        run(settings, key, "apply", b["rev"], ids=ids)
    assert (dst.read_bytes(), nfo.read_bytes()) == old
    assert not edited["rows"][0].get("library_undo")


def test_standalone_results_cannot_authorize_mutations(cfg, metadata, tmp_path):
    key = uuid4().hex
    path = tmp_path / "孤岛.mp4"
    path.write_bytes(b"x" * 8192)
    b = run(cfg, key, "inventory", inputs=[str(path)])
    assert intake.clearance(b) == []
    assert not intake.Store().recent("finish")
    assert "孤岛" not in intake.report(b)
    ids = [b["rows"][0]["id"]]
    for command in ("apply", "verify", "prepare", "compress", "generate", "approve", "rollback",
                    "preview", "clean", "finish", "route"):
        with pytest.raises(ValueError):
            run(cfg, key, command, b["rev"], ids=ids)
    path.with_suffix(".srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf8")
    with pytest.raises(ValueError, match="变化"):
        run(cfg, key, "handoff", b["rev"], ids=ids)
    assert intake.Store().load(key) == b


def test_inflight_cannot_be_hidden_by_closing_a_batch(setup_flow):
    settings, src, _, _, key = setup_flow
    b = run(settings, key, "scan", inputs=[str(src)])
    b.update(phase="attention", inflight="apply:interrupted")
    intake.Store().save(b)
    with pytest.raises(ValueError, match="中断"):
        run(settings, key, "finish", b["rev"])
    assert not intake.Store().recent("finish") and intake.Store().load(key)["phase"] == "attention"


def test_recheck_failure_cannot_reuse_an_earlier_pass(setup_flow, monkeypatch):
    from automation import intake_library

    settings, src, _, _, key = setup_flow
    b = run(settings, key, "scan", inputs=[str(src)])
    b = run(settings, key, "apply", b["rev"], ids=[b["rows"][0]["id"]])
    b = run(settings, key, "verify", b["rev"])
    assert b["rows"][0]["stage"] == "verified"

    def fail(*args, **kwargs):
        raise OSError("probe stopped")

    monkeypatch.setattr(intake_library, "verify_item", fail)
    b = run(settings, key, "verify", b["rev"], expect_problem=True)
    assert b["phase"] == "verify" and b["rows"][0]["stage"] == "bad"
    assert not b["rows"][0]["verification"] and not intake.clearance(b)


def _search(w, text):
    w.nav_search.setFocus()
    w.nav_search.setText(text)
    QTest.keyClick(w.nav_search, Qt.Key_Return)
    assert w.stack.currentIndex() == 16
    return w._pages[16].intake


def test_real_file_check_to_inventory_and_filtered_handoff(host, qtbot, synthetic):
    w, _, _ = host
    w.cfg.library_source = "api"
    w.cfg.jellyfin_server = w.cfg.jellyfin_db_path = ""
    w.cfg.merge_ffmpeg_path = ""
    videos = [synthetic(name + ".mp4") for name in ("Sea", "River", "Island")]
    videos[2].with_suffix(".srt").write_text("1\n00:00:00,050 --> 00:00:01,100\n清晨\n", encoding="utf8")
    p = _search(w, "文件校验")
    assert p.mode == "filecheck" and not p.batch
    assert p.receive(videos)
    wait(p, qtbot, "filecheck")
    assert p.model.rowCount() == 3 and p.next_action == "scan_subs"
    click(p.primary)
    wait(p, qtbot, "inventory")
    assert len(p._to_generate()) == 2
    p.search.setText("Sea")
    assert "1 个" in p.primary.text()
    click(p.primary)
    wait(p, qtbot)
    qtbot.waitUntil(lambda: w.stack.currentIndex() == 9)
    assert w._pages[9].list_files.get_all_paths() == [str(videos[0])]
    assert not any(path.with_suffix(".srt").exists() for path in videos[:2])


def test_review_route_and_resume_from_finish_have_no_implicit_writes(host, qtbot, monkeypatch):
    w, src, dst = host
    old = dst.read_bytes()
    p = _search(w, "ltx")
    p.route.setCurrentIndex(p.route.findData("pair"))
    assert p.receive([str(src)])
    wait(p, qtbot, "paired")
    assert p.next_action == "export"
    key = p.batch["id"]
    p.review_route.setFocus()
    QTest.keyClick(p.review_route, Qt.Key_Up)
    wait(p, qtbot, "paired")
    assert p.batch["route"] == "verify_only" and p.next_action == "apply"
    assert dst.read_bytes() == old
    monkeypatch.setattr(ScrollableListDialog, "ask", lambda *args, **kwargs: True)
    click(p.primary)
    wait(p, qtbot, "verify")
    assert "字幕" not in p.primary.text()
    click(p.primary)
    wait(p, qtbot, "checked")
    stamp = dst.stat().st_mtime_ns
    _search(w, "批次收尾")
    assert p.mode == "resume" and p.resume_batch.currentData() == key
    assert p.resume_stage.currentData() == "finish" and not p.batch
    click(p.resume_button)
    wait(p, qtbot, "checked")
    assert p.next_action == "finish" and p.alternative == "verify"
    click(p.primary)
    wait(p, qtbot, "done")
    assert dst.stat().st_mtime_ns == stamp and p.undo.isEnabled()


@pytest.mark.parametrize("width,height", [(900, 600), (1100, 720)])
def test_task_modes_keep_picker_and_tab_positions(host, qtbot, width, height):
    from PySide6.QtCore import QPoint

    w, _, _ = host
    w.resize(width, height)
    p = _search(w, "ltx")
    w.setProperty("reduceMotion", False)
    QTest.qWait(65)
    tab = p.modes.mapTo(w, QPoint())
    anchor = p.prompt.mapTo(w, QPoint())
    for index in (1, 2, 3, 4, 0):
        QTest.mouseClick(p.modes, Qt.LeftButton, pos=p.modes.tabRect(index).center())
        QTest.qWait(30)
        assert p.modes.currentIndex() == index
        assert p.modes.mapTo(w, QPoint()) == tab
        assert abs(p.prompt.mapTo(w, QPoint()).y() - anchor.y()) <= 1
        if index == 4:
            assert p.resume_button.isVisible() and not p.resume_button.isEnabled()
        else:
            assert p.folder_button.isVisible() and p.files_button.isVisible()
