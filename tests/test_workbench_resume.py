"""Durable multi-file batches; all media and the EF library are test fixtures."""
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from automation import intake, intake_checks, intake_library, intake_resume
from automation.intake_workflow import Templates, make_workflow
from tests.test_intake_checks import metadata as metadata
from tests.test_intake_flow import captions, setup_flow as setup_flow
from tests.test_intake_ui import host as host, library_case as library_case, media as media, wait
from tests.test_intake_library import sql
from tests.test_round2_shell import click
from ui.widgets import ScrollableListDialog


@pytest.fixture
def two(setup_flow):
    cfg, src, dst, _, key = setup_flow
    src2 = src.with_name("UNIT-29-new.mp4")
    dst2 = dst.with_name("UNIT-29.mp4")
    src2.write_bytes(b"x" * 19000)
    dst2.write_bytes(b"y" * 7000)
    cfg.library_scope_paths.append(str(dst2))
    sql(cfg, "INSERT INTO BaseItems VALUES ('B',?,7000,'old',NULL,'Movie','initial')", str(dst2))
    sql(cfg, "INSERT INTO UserData VALUES('B','user1',5,456,1)")
    return SimpleNamespace(cfg=cfg, src=[src, src2], dst=[dst, dst2], key=key)


def command(job, action, *, stop_at=None, **kwargs):
    updates = []
    def cancelled():
        return stop_at is not None and any(s.get("completed", 0) >= stop_at for s in updates)
    worker = intake.Pipeline(job.cfg, cancel=cancelled, notify=updates.append,
                             command=lambda: "", log=lambda _: None)
    rev = 0 if action == "workflow" else intake.Store().load(job.key)["rev"]
    job.updates = updates
    worker.execute(action, job.key, revision=rev, **kwargs)
    assert not worker.problems, worker.problems
    return intake.Store().load(job.key)


def start(job, steps=("pair", "apply", "verify", "subtitles", "generate")):
    return command(job, "workflow", inputs=[str(p) for p in job.src],
                   workflow=make_workflow(steps, name="例行整理"))


def test_stop_and_reopen_at_every_file_boundary(two, monkeypatch):
    from workers import intake_subtitles

    job = two
    tracker = []
    def fake_recognize(cfg, video, *args, **kwargs):
        tracker.append(str(video))
        return captions().encode(), 0, "fixture"
    monkeypatch.setattr(intake_subtitles, "recognize", fake_recognize)
    original = [p.read_bytes() for p in job.dst]
    history = sql(job.cfg, "SELECT * FROM UserData ORDER BY ItemId,UserId")
    batch = start(job)
    assert all(r["selected"] for r in batch["rows"])
    ids = [r["id"] for r in batch["rows"]]
    for op, phase in [("apply", "verify"), ("verify", "subtitles"),
                      ("generate", "subtitles"), ("rollback", "rolled_back")]:
        with pytest.raises(InterruptedError):
            command(job, op, ids=ids if op in ("apply", "generate") else [], stop_at=1)
        stored = command(job, "load")
        assert stored["phase"] == "paused" and stored["pending"]["done"] == 1
        assert stored["pending"]["action"] == op and intake_resume.resumable(stored)
        assert intake.Store().recent("paused")[0][0] == job.key
        assert not stored.get("inflight")
        todo, = intake_resume.pending_rows(stored)
        assert todo["id"] == (ids[0] if op == "rollback" else ids[1])
        completed = stored["rows"][1 if op == "rollback" else 0]
        if op in ("apply", "generate", "rollback"):
            with pytest.raises(ValueError):
                command(job, "resume", ids=ids)
            assert command(job, "load") == stored
        batch = command(job, "resume", ids=[todo["id"]])
        assert batch["phase"] == phase and not batch.get("pending")
        assert job.updates[0]["current"] == 2 and job.updates[0]["completed"] == 1
        assert not job.updates[0]["samples"]
        assert not intake.Store().recent("paused")
        if op == "apply":
            assert completed["library_undo"] == batch["rows"][0]["library_undo"]
        if op == "generate":
            assert tracker == [str(p) for p in job.dst]
            assert completed["subtitle"]["path"] == batch["rows"][0]["subtitle"]["path"]
    assert [p.read_bytes() for p in job.dst] == original
    assert sql(job.cfg, "SELECT * FROM UserData ORDER BY ItemId,UserId") == history


def test_resume_scan_does_not_reprobe_unchanged_files(two, monkeypatch):
    job = two
    probes = []
    original = intake_library._probe
    def probe(cfg, path):
        probes.append(Path(path))
        return original(cfg, path)
    monkeypatch.setattr(intake_library, "_probe", probe)
    progress = []
    worker = intake.Pipeline(job.cfg, cancel=lambda: bool(progress), notify=progress.append,
                             log=lambda _: None, command=lambda: "")
    with pytest.raises(InterruptedError):
        worker.execute("workflow", job.key, inputs=list(map(str, job.src)),
                       workflow=make_workflow(["pair"]))
    before = command(job, "load")
    assert before["pending"]["done"] == 1 and before["rows"][0]["eligible"]
    probes.clear()
    result = command(job, "resume")
    assert result["phase"] == "paired" and len(result["rows"]) == 2
    assert job.src[0] not in probes and job.src[1] in probes


def test_workflow_snapshot_and_changed_sidecars_during_scan(two, metadata, monkeypatch):
    job = two
    calls = []
    def probe(tool, path, cancel):
        calls.append(path)
        return dict(metadata(), duration=305.0)
    monkeypatch.setattr(intake_checks, "_probe", probe)
    templates = Templates()
    original = make_workflow(["verify", "subtitles"], name="春日")
    templates.save(original)
    with pytest.raises(InterruptedError):
        command(job, "workflow", inputs=list(map(str, job.src)), workflow=templates.get(), stop_at=1)
    first = command(job, "load")
    assert first["pending"]["done"] == 1 and first["rows"][0]["subtitle"]["state"] == "missing"
    templates.save(make_workflow(["verify"], name="春日"), replace=True)
    templates.delete("春日")
    job.src[0].with_suffix(".srt").write_text(captions(), encoding="utf8")
    result = command(job, "resume")
    assert calls == job.src and result["workflow"] == original
    assert [r["subtitle"]["state"] for r in result["rows"]] == ["skipped_existing", "missing"]


def test_unconfirmed_process_crash_is_not_a_resume_authorization(two, monkeypatch):
    job = two
    batch = start(job)
    class SimulatedPowerLoss(BaseException):
        pass
    def unknown(*args, **kwargs):
        raise SimulatedPowerLoss()
    monkeypatch.setattr(intake_library, "apply_item", unknown)
    with pytest.raises(SimulatedPowerLoss):
        command(job, "apply", ids=[r["id"] for r in batch["rows"]])
    partial = command(job, "load")
    assert partial["inflight"].startswith("apply:") and not intake_resume.resumable(partial)
    for action in ("resume", "apply", "finish", "preview", "clean", "rollback"):
        with pytest.raises(ValueError):
            command(job, action, ids=[r["id"] for r in partial["rows"]])
    assert partial == command(job, "load")


def test_resume_rechecks_media_and_scope(two):
    job = two
    batch = start(job)
    with pytest.raises(InterruptedError):
        command(job, "apply", ids=[r["id"] for r in batch["rows"]], stop_at=1)
    saved = command(job, "load")
    todo, = intake_resume.pending_rows(saved)
    job.cfg.jellyfin_user_id = "other"
    with pytest.raises(ValueError, match="观看用户"):
        command(job, "resume", ids=[todo["id"]])
    assert saved == command(job, "load")
    job.cfg.jellyfin_user_id = "user1"
    job.src[1].write_bytes(b"changed" * 3400)
    worker = intake.Pipeline(job.cfg, cancel=lambda: False, notify=lambda _: None,
                             command=lambda: "", log=lambda _: None)
    worker.execute("resume", job.key, revision=saved["rev"], ids=[todo["id"]])
    assert worker.problems and job.dst[1].read_bytes() == b"y" * 7000
    assert command(job, "load")["rows"][1]["stage"] == "failed"


def test_ui_continue_opens_then_reviews_only_the_remaining_rows(host, two, qtbot, monkeypatch):
    w, _, _ = host
    assert w.cfg is two.cfg
    batch = start(two, ["pair", "apply", "verify"])
    with pytest.raises(InterruptedError):
        command(two, "apply", ids=[r["id"] for r in batch["rows"]], stop_at=1)
    w.nav_search.setText("续办")
    QTest.keyClick(w.nav_search, Qt.Key_Return)
    p = w._pages[16].intake
    assert p.resume_stage.currentData() == "paused" and p.resume_batch.currentData() == two.key
    click(p.resume_button)
    wait(p, qtbot, "paused")
    assert p.next_action == "resume" and two.dst[1].read_bytes() == b"y" * 7000
    shown = []
    def confirm(*args, **kwargs):
        shown.append(kwargs["lines"])
        return len(shown) == 2
    monkeypatch.setattr(ScrollableListDialog, "ask", confirm)
    click(p.primary)
    assert len(shown[0]) == 1 and str(two.src[1]) in shown[0][0]
    assert not p.running
    click(p.primary)
    wait(p, qtbot, "checked")
    assert len(shown) == 2 and [p.read_bytes() for p in two.dst] == [p.read_bytes() for p in two.src]


def test_repeated_drop_opens_paused_batch_without_replaying_any_write(host, two, qtbot):
    w, _, _ = host
    recipe = make_workflow(["pair", "apply", "verify"], name="续办测试")
    Templates().save(recipe)
    paths = list(map(str, two.src))
    paired = command(two, "workflow", inputs=paths, workflow=recipe)
    with pytest.raises(InterruptedError):
        command(two, "apply", ids=[r["id"] for r in paired["rows"]], stop_at=1)
    before = command(two, "load")
    assert w.open_queue("自动化工作台", list(reversed(paths)))
    p = w._pages[16].intake
    wait(p, qtbot, "paused")
    assert p.batch == before and len(intake.Store().recent()) == 1
    assert p.next_action == "resume" and two.dst[1].read_bytes() == b"y" * 7000
    assert two.dst[0].read_bytes() == two.src[0].read_bytes()


@pytest.mark.parametrize("field,value", [
    ("action", "unsafe"), ("action", []), ("total", -1), ("done", 3), ("done", False),
    ("origin", "done"), ("failed", 8),
])
def test_damaged_pending_marker_fails_closed(two, field, value):
    paired = start(two)
    with pytest.raises(InterruptedError):
        command(two, "apply", ids=[r["id"] for r in paired["rows"]], stop_at=1)
    stored = command(two, "load")
    stored["pending"][field] = value
    intake.Store().save(stored, [])
    with pytest.raises(ValueError, match="中断记录"):
        command(two, "load")
    assert two.dst[1].read_bytes() == b"y" * 7000


def test_ui_dragged_local_recipe_preflights_then_requires_compression_review(host, qtbot, monkeypatch, tmp_path):
    from tests.test_intake_local import video
    from utils.tools import resolve_tool

    ff = resolve_tool("ffmpeg")
    if not ff or not resolve_tool("ffprobe"):
        pytest.skip("local FFmpeg required")
    w, _, _ = host
    w.cfg.jellyfin_server = w.cfg.jellyfin_db_path = ""
    w.cfg.merge_ffmpeg_path = ff
    path = Path(video(SimpleNamespace(ffmpeg=ff, root=tmp_path), "海岸.mp4")["dst"])
    before = path.read_bytes()
    Templates().save(make_workflow(["compress", "verify", "subtitles"], name="小片整理"))
    assert w.open_queue("自动化工作台", [str(path)])
    p = w._pages[16].intake
    wait(p, qtbot, "planned")
    assert path.read_bytes() == before
    assert p.next_action == "compress" and not p.backend.isVisible()
    replies = iter([False, True, True])
    monkeypatch.setattr(ScrollableListDialog, "ask", lambda *args, **kwargs: next(replies))
    click(p.primary)
    assert not p.running and path.read_bytes() == before
    click(p.primary)
    wait(p, qtbot, "inventory")
    assert path.stat().st_size < len(before) and p.undo.isEnabled()
    assert p.next_action == "send_missing"
    p.undo.click()
    wait(p, qtbot, "rolled_back")
    assert path.read_bytes() == before


@pytest.mark.parametrize("tail", [".part", ".bt.xltd", ".qkdownloading"])
def test_new_download_marker_on_remaining_source_blocks_write(two, tail):
    paired = start(two)
    with pytest.raises(InterruptedError):
        command(two, "apply", ids=[r["id"] for r in paired["rows"]], stop_at=1)
    marker = Path(str(two.src[1]) + tail)
    marker.write_bytes(b"downloading")
    old = two.dst[1].read_bytes()
    b = command(two, "load")
    runner = intake.Pipeline(two.cfg, cancel=lambda: False, notify=lambda _: None,
                             command=lambda: "", log=lambda _: None)
    runner.execute("resume", two.key, revision=b["rev"], ids=[b["rows"][1]["id"]])
    assert runner.problems and two.dst[1].read_bytes() == old and marker.read_bytes() == b"downloading"


def test_real_stop_button_then_new_window_keeps_first_result(host, two, qtbot, monkeypatch):
    from copy import deepcopy
    from threading import Event

    from main import _register_pages
    from ui.main_window import MainWindow

    w, _, _ = host
    entered, proceed = Event(), Event()
    applied = []
    original = intake_library.apply_item

    def controlled(*args, **kwargs):
        result = original(*args, **kwargs)
        applied.append(result["dst"])
        if len(applied) == 1:
            entered.set()
            assert proceed.wait(timeout=12)
        return result

    monkeypatch.setattr(intake_library, "apply_item", controlled)
    monkeypatch.setattr(ScrollableListDialog, "ask", lambda *args, **kwargs: True)
    Templates().save(make_workflow(["pair", "apply", "verify"], name="停下再继续"))
    paths = list(map(str, two.src))
    assert w.open_queue("自动化工作台", paths)
    p = w._pages[16].intake
    wait(p, qtbot, "paired")
    key = p.batch["id"]
    click(p.primary)
    try:
        qtbot.waitUntil(entered.is_set, timeout=10000)
        assert p.stop.isVisible() and p.stop.isEnabled()
        click(p.stop)
    finally:
        proceed.set()
    wait(p, qtbot, "paused")
    assert applied == [str(two.dst[0])]
    assert p.batch["pending"]["done"] == 1
    w.close()
    qtbot.waitUntil(lambda: not w.isVisible())
    again = MainWindow(deepcopy(w.cfg))
    qtbot.addWidget(again)
    _register_pages(again, again.cfg)
    again.resize(900, 600)
    again.show()
    assert again.open_queue("自动化工作台", paths)
    panel = again._pages[16].intake
    wait(panel, qtbot, "paused")
    assert panel.batch["id"] == key and panel.next_action == "resume"
    click(panel.primary)
    wait(panel, qtbot, "checked")
    assert applied == list(map(str, two.dst)) and panel.next_action == "finish"
    assert all(r.get("verification", {}).get("ok") for r in panel.batch["rows"])
    again.close()


def test_cancel_at_delivery_restores_intake_without_starting_next_stage(host, qtbot, monkeypatch):
    from ui import intake as view
    from ui.services import stop_page

    w, src, _ = host
    w.open_intake()
    p = w._pages[16].intake
    schedule = view.after_stopped

    def stop_between_result_and_delivery(owner, callback, **kwargs):
        schedule(owner, callback, **kwargs)
        stop_page(owner)

    monkeypatch.setattr(view, "after_stopped", stop_between_result_and_delivery)
    monkeypatch.setattr(p, "_advance_recipe", lambda *_: pytest.fail("cancelled a pending follow-up"))
    assert p.start_recipe([src], make_workflow(["pair"]))
    wait(p, qtbot, "paired")
    assert p.primary.isEnabled() and p.next_action == "export"
