"""Exercise saved workbench choices through fresh commands on a disposable EF catalogue.

Server process state, recognition and rescans are simulated. No external
service is contacted. FFmpeg creates two local clips, and compression, receipts, file
installation, verification, subtitle matching and recovery run as implemented.
"""

from __future__ import annotations

from contextlib import closing
from itertools import product
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

import config
from automation import intake
from automation.plans import file_identity
from tests.test_intake_checks import metadata as metadata
from tests.test_intake_coordinator import session as simulated_encoder
from tests.test_intake_flow import captions
from tests.test_intake_library import media as media, sql
from utils.tools import resolve_tool
from utils.trash import list_quarantine, restore_quarantined


STEPS = ("pair", "apply", "compress", "verify", "subtitles", "generate", "cleanup")
# Explicit user-visible choices, independent of the production validator.
FLOWS = (
    "pair",
    "verify",
    "verify subtitles",
    "compress verify",
    "compress verify subtitles",
    "pair apply verify",
    "pair apply verify subtitles",
    "pair apply verify subtitles generate",
    "pair apply compress verify",
    "pair apply compress verify subtitles",
    "pair apply compress verify subtitles generate",
    "pair apply compress verify subtitles cleanup",
    "pair apply compress verify subtitles generate cleanup",
)


def test_every_step_subset_has_one_unambiguous_meaning():
    from automation.intake_workflow import make_workflow

    accepted = []
    for flags in product([False, True], repeat=len(STEPS)):
        steps = [name for name, enabled in zip(STEPS, flags) if enabled]
        if " ".join(steps) not in FLOWS:
            with pytest.raises(ValueError):
                make_workflow(steps)
            continue
        for backend in ("local", "yingjian"):
            saved = make_workflow(steps, name="家庭影院", backend=backend)
            assert saved["steps"] == steps and saved["name"] == "家庭影院"
            assert saved["backend"] == (backend if "compress" in steps else "local")
            assert json.loads(json.dumps(saved)) == saved
        accepted.append(steps)
    assert len(accepted) == len(FLOWS) == 13
    with pytest.raises(ValueError):
        make_workflow(["verify", "unknown"])
    with pytest.raises(ValueError):
        make_workflow(["compress", "verify"], backend="unknown")


@pytest.fixture(scope="module")
def movies(tmp_path_factory):
    ff = resolve_tool("ffmpeg")
    if not ff or not resolve_tool("ffprobe"):
        pytest.skip("Needs a pre-existing FFmpeg and ffprobe")
    ff = str(Path(ff).resolve())
    folder = tmp_path_factory.mktemp("workbench-clips")
    clips = []
    for width, height, crf in ((160, 90, 0), (96, 64, 32)):
        output = folder / f"clip-{width}.mp4"
        subprocess.run(
            [
                ff,
                "-v",
                "error",
                "-nostdin",
                "-n",
                "-f",
                "lavfi",
                "-i",
                f"testsrc2=s={width}x{height}:r=2",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=cl=mono:r=16000",
                "-t",
                "305",
                "-c:v",
                "libx264",
                "-threads:v",
                "1",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                str(crf),
                "-c:a",
                "aac",
                str(output),
            ],
            capture_output=True,
            check=True,
            timeout=40,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        clips.append(output.read_bytes())
    return ff, *clips


@pytest.fixture
def library(media, movies, tmp_path, monkeypatch):
    from workers import intake_subtitles

    cfg, src, dst, nfo, _ = media
    assert Path(cfg.jellyfin_db_path) == tmp_path / "fixture.db"
    assert intake.batch_root().resolve().is_relative_to(tmp_path.resolve())
    cfg.merge_ffmpeg_path, source, old = movies
    src.write_bytes(source)
    dst.write_bytes(old)
    sql(cfg, "UPDATE BaseItems SET Size=? WHERE Id='A'", len(old))
    cfg.library_scope_confirmed = True
    cfg.library_scope_paths = [str(dst)]
    cfg.jellyfin_server = cfg.yj_cli = cfg.yj_catalogue = ""
    cfg.jellyfin_api_key = "offline-secret-not-for-history"
    cfg.jellyfin_user_id = "user1"
    cfg.release_enabled = cfg.ai_enabled = False
    called = []

    def no_server(*args, **kwargs):
        pytest.fail("An offline workflow tried to connect to a server")

    def recognize(_cfg, path, folder, **kwargs):
        assert path == dst and folder.is_relative_to(intake.batch_root())
        called.append(path)
        return captions().encode(), 0, "synthetic"

    monkeypatch.setattr(socket.socket, "connect", no_server)
    monkeypatch.setattr(socket.socket, "connect_ex", no_server)
    monkeypatch.setattr(intake_subtitles, "recognize", recognize)
    return SimpleNamespace(cfg=cfg, src=src, dst=dst, nfo=nfo, calls=called, key=uuid4().hex)


def _runner(lib):
    return intake.Pipeline(
        lib.cfg, cancel=lambda: False, notify=lambda _: None, log=lambda _: None, command=lambda: ""
    )


def _read(lib):
    return intake.Store().load(lib.key)


def _step(lib, action, **args):
    revision = 0 if action == "workflow" else _read(lib)["rev"]
    worker = _runner(lib)
    worker.execute(action, lib.key, revision=revision, **args)
    assert not worker.problems, worker.problems
    saved = _read(lib)
    assert worker.batch == saved and not saved.get("inflight")
    # Merely reopening cannot execute another step or change the revision.
    reopened = _runner(lib)
    reopened.execute("load", lib.key)
    assert reopened.batch == saved and not reopened.changed
    assert "offline-secret-not-for-history" not in repr(saved)
    return saved


def _forbid(lib, action, **args):
    before = _read(lib)
    with pytest.raises((ValueError, RuntimeError)):
        _runner(lib).execute(action, lib.key, revision=before["rev"], **args)
    assert _read(lib) == before


def _library_state(lib):
    return (
        lib.dst.read_bytes(),
        lib.nfo.read_bytes(),
        sql(lib.cfg, "SELECT * FROM BaseItems ORDER BY Id"),
        sql(lib.cfg, "SELECT * FROM MediaStreamInfos ORDER BY ItemId"),
        sql(lib.cfg, "SELECT * FROM ItemValuesMap ORDER BY ItemId,ItemValueId"),
        sql(lib.cfg, "SELECT * FROM UserData ORDER BY ItemId,UserId"),
    )


@pytest.mark.parametrize("flow", FLOWS, ids=lambda s: s.replace(" ", "-"))
def test_saved_workflow_roundtrip(library, flow):
    from automation.intake_workflow import make_workflow

    lib = library
    steps = flow.split()
    workflow = make_workflow(steps, name="离线练习")
    before = _library_state(lib)
    source = file_identity(lib.src)
    prior_subtitle = lib.dst.with_suffix(".zh.srt")
    installed = lib.dst.with_suffix(".srt")
    if "cleanup" in steps and "generate" not in steps:
        prior_subtitle.write_text(captions(), encoding="utf8")
    batch = _step(lib, "workflow", inputs=[str(lib.src)], workflow=workflow)
    assert batch["workflow"] == workflow and len(batch["rows"]) == 1
    assert _library_state(lib) == before and file_identity(lib.src) == source
    selected = [batch["rows"][0]["id"]]
    assert not lib.calls and not list_quarantine()
    if "pair" not in steps and "compress" not in steps:
        assert batch["phase"] == ("inventory" if "subtitles" in steps else "filecheck")
        for action in (
            "apply",
            "prepare",
            "compress",
            "generate",
            "approve",
            "preview",
            "clean",
            "rollback",
        ):
            _forbid(lib, action, ids=selected)
        assert not intake.clearance(batch) and _library_state(lib) == before
        return

    assert batch["phase"] == "paired"
    if steps == ["pair"]:
        _forbid(lib, "apply", ids=selected)
        _forbid(lib, "prepare", ids=selected)
        _forbid(lib, "route", route="full")
        assert _library_state(lib) == before
        return
    direct = "apply" not in steps
    assert batch["direct"] is direct
    if direct:
        _forbid(lib, "apply", ids=selected)
    else:
        batch = _step(lib, "apply", ids=selected)
        assert batch["phase"] == ("ready" if "compress" in steps else "verify")
        assert file_identity(lib.dst)[-1] == source[-1]
        assert sql(lib.cfg, "SELECT Id, Path, Size FROM BaseItems") == [
            ("A", str(lib.dst), source[0])
        ]
        assert not lib.calls and not installed.exists()

    if "compress" in steps:
        target = lib.src if direct else lib.dst
        stamp = file_identity(target)
        _forbid(lib, "prepare", ids=selected if direct else [], backend="yingjian")
        batch = _step(lib, "prepare", ids=selected if direct else [])
        assert batch["phase"] == "planned" and file_identity(target) == stamp
        batch = _step(lib, "compress")
        row = batch["rows"][0]
        assert row["compression"]["state"] == "verified"
        assert row["compression"]["output_identity"] == file_identity(target)
        assert target.stat().st_size < stamp[0]
        if direct:
            assert batch["phase"] == ("inventory" if "subtitles" in steps else "done")
            assert not intake.clearance(batch) and _library_state(lib) == before
            if "subtitles" in steps:
                assert row["subtitle"]["state"] == "missing"
                transfer = _runner(lib)
                transfer.execute("handoff", lib.key, revision=batch["rev"], ids=selected)
                assert transfer.handoff == [str(lib.src)] and _read(lib) == batch
                late = lib.src.with_suffix(".srt")
                late.write_text(captions(), encoding="utf8")
                _forbid(lib, "handoff", ids=selected)
                assert late.read_text(encoding="utf8") == captions()
            for command in ("apply", "clean", "approve", "generate"):
                _forbid(lib, command, ids=selected)
            assert _step(lib, "rollback")["phase"] == "rolled_back"
            assert file_identity(lib.src)[-1] == source[-1]
            assert _library_state(lib) == before
            return
        assert batch["phase"] == "verify"
        # Simulate only the server's size refresh in this test's private EF DB.
        assert sql(lib.cfg, "SELECT Size FROM BaseItems") == [(source[0],)]
        sql(lib.cfg, "UPDATE BaseItems SET Size=? WHERE Id='A'", target.stat().st_size)
    else:
        _forbid(lib, "prepare")
    _forbid(lib, "clean")
    checked = _step(lib, "verify")
    row = checked["rows"][0]
    assert checked["workflow"] == workflow
    assert row["verification"]["ok"] and row["verification"]["dbsize"]
    assert checked["phase"] == ("subtitles" if "subtitles" in steps else "checked")
    assert not lib.calls and not installed.exists()
    if "generate" in steps:
        assert row["subtitle"]["state"] == "missing"
        candidate = _step(lib, "generate", ids=selected)
        sub = candidate["rows"][0]["subtitle"]
        assert sub["state"] == "review" and Path(sub["path"]).is_file()
        assert not installed.exists() and lib.calls == [lib.dst]
        checked = _step(lib, "approve", ids=selected)
        assert checked["rows"][0]["subtitle"]["state"] == "approved"
        assert installed.read_text(encoding="utf8") == captions()
    else:
        _forbid(lib, "generate", ids=selected)
        assert not lib.calls
    if "cleanup" in steps:
        assert len(intake.clearance(checked)) == 1
        preview = _step(lib, "preview")
        assert preview["phase"] == "cleanup" and file_identity(lib.src) == source
        assert [e["path"] for e in preview["cleanup_entries"] if e["safe"]] == [str(lib.src)]
        done = _step(lib, "clean")
        assert done["phase"] == "done" and not lib.src.exists()
        (operation,) = done["cleanup_result"]["operation_ids"]
        _forbid(lib, "rollback")
        assert restore_quarantined(operation)[0]
        assert file_identity(lib.src)[-1] == source[-1]
    else:
        assert not intake.clearance(checked)
        _forbid(lib, "preview")
        assert _step(lib, "finish")["phase"] == "done"
    assert not list_quarantine()
    if "compress" in steps:
        # Undo is conservative after a rescan. Restore the synthetic Size we
        # explicitly changed above before exercising the normal rollback path.
        sql(lib.cfg, "UPDATE BaseItems SET Size=? WHERE Id='A'", source[0])
    assert _step(lib, "rollback")["phase"] == "rolled_back"
    assert _library_state(lib) == before and not installed.exists()
    if prior_subtitle.exists() or ("cleanup" in steps and "generate" not in steps):
        assert prior_subtitle.read_text(encoding="utf8") == captions()


def test_template_storage_has_one_explicit_default_per_profile(tmp_path, monkeypatch):
    from automation.intake_workflow import Templates, make_workflow

    first = make_workflow(["verify"], name="仅校验")
    second = make_workflow(["compress", "verify"], name="备份压缩", backend="yingjian")
    amended = make_workflow(["verify", "subtitles"], name=first["name"])
    root = Templates()
    assert root.path.is_relative_to(tmp_path) and not root.path.exists()
    assert not root.list() and root.get() is None and not root.path.exists()
    root.save(first)
    Templates().save(second, default=False)
    assert Templates().get() == first
    assert Templates().get(second["name"]) == second
    with pytest.raises(ValueError):
        root.save(amended)
    assert root.get() == first
    root.save(amended, replace=True)
    assert Templates().get() == amended
    assert Templates().get(second["name"]) == second
    root.save(second, replace=True)
    assert Templates().get() == second
    assert Templates().list() == [second["name"], first["name"]]
    with monkeypatch.context() as patch:
        patch.setattr(config, "DATA_DIR", tmp_path / "other-profile" / "data")
        assert Templates().get() is None
        Templates().save(first)
        assert Templates().list() == [first["name"]]
    assert Templates().get() == second
    root.delete(second["name"])
    assert Templates().get() is None
    with pytest.raises(ValueError):
        root.get(second["name"])
    assert root.get(first["name"]) == amended


def test_invalid_template_cannot_replace_an_existing_default():
    from automation.intake_workflow import Templates, make_workflow

    store = Templates()
    valid = make_workflow(["pair", "apply", "verify"], name="收藏")
    store.save(valid)
    for changes in (
        {"steps": ["apply", "verify"]},
        {"steps": ["verify", "pair", "apply"]},
        {"steps": ["verify", "verify"]},
        {"steps": "pair"},
        {"version": True},
        {"name": "../album"},
        {"name": "demo\nwrite"},
        {"name": "a" * 37},
        {"backend": "other"},
        {"inputs": ["unreviewed.mp4"]},
        {"selected": True},
        {"approved_plan_id": "arbitrary"},
        {"jellyfin_api_key": "synthetic-secret"},
    ):
        with pytest.raises(ValueError):
            store.save({**valid, **changes}, replace=True)
        assert Templates().get() == valid
    # Treat the local store as fallible input too. A corrupt default must not
    # silently load stronger permissions from another otherwise valid recipe.
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE templates SET recipe=?", (json.dumps(dict(valid, name="不同名称")),))
    with pytest.raises(ValueError):
        Templates().get()


def test_saved_batch_does_not_inherit_template_edits_or_stale_approvals(library):
    from automation.intake_workflow import make_workflow, Templates

    lib = library
    store = Templates()
    original = make_workflow(["pair"], name="配对")
    store.save(original)
    initial = _step(lib, "workflow", inputs=[str(lib.src)], workflow=store.get())
    before = _library_state(lib)
    stronger = make_workflow(STEPS, name="配对")
    store.save(stronger, replace=True)
    ids = [initial["rows"][0]["id"]]
    assert _read(lib)["workflow"] == original
    _forbid(lib, "apply", ids=ids)
    store.delete("配对")
    _forbid(lib, "apply", ids=ids, workflow=stronger)
    assert _library_state(lib) == before
    assert not lib.calls and not list_quarantine()


def test_revision_conflict_and_config_change_leave_selection_unchanged(library):
    from automation.intake_workflow import make_workflow

    lib = library
    plan = make_workflow(["pair", "apply", "verify"])
    first = _step(lib, "workflow", inputs=[str(lib.src)], workflow=plan)
    selected = [first["rows"][0]["id"]]
    old = _read(lib)
    before = _library_state(lib)
    first.update(selection=[])
    intake.Store().save(first, [])
    assert _read(lib)["rows"][0]["selected"] is False
    with pytest.raises(RuntimeError):
        intake.Store().save(old)
    with pytest.raises(ValueError):
        _runner(lib).execute("apply", lib.key, revision=old["rev"], ids=selected)
    assert not _read(lib)["rows"][0]["selected"]
    lib.cfg.jellyfin_user_id = "user2"
    _forbid(lib, "apply", ids=selected)
    lib.cfg.jellyfin_user_id = "user1"
    lib.cfg.library_scope_paths = []
    _forbid(lib, "apply", ids=selected)
    assert _library_state(lib) == before and not lib.calls


def test_live_write_and_external_monitor_block_mutations_but_allow_reopen(library, qtbot):
    from threading import Event

    from PySide6.QtWidgets import QWidget

    from automation.intake_workflow import make_workflow
    from ui.services import CallWorker, TaskManager
    from workers.intake import IntakeWorker

    lib = library
    plan = make_workflow(["pair", "apply", "verify"])
    saved = _step(lib, "workflow", inputs=[str(lib.src)], workflow=plan)
    original = _library_state(lib)
    manager = TaskManager()
    owner, other = QWidget(), QWidget()
    qtbot.addWidget(owner)
    qtbot.addWidget(other)
    release = Event()
    writer = CallWorker(lambda _: release.wait(12))
    job = IntakeWorker(
        lib.cfg, "apply", lib.key, revision=saved["rev"], ids=[saved["rows"][0]["id"]]
    )
    marker = intake.batch_root() / "monitor"
    marker_owner = uuid4().hex
    try:
        assert manager.submit(writer, other, "模拟另一项写入", mutating=True)
        assert not manager.submit(job, owner, "入库", mutating=True)
        release.set()
        qtbot.waitUntil(lambda: not manager.running(), timeout=8000)
        marker.write_text(marker_owner, encoding="ascii")
        _forbid(lib, "apply", ids=[saved["rows"][0]["id"]])
        assert not manager.submit(job, owner, "入库", mutating=True)
        assert "重连" in manager.start_error and not job.isRunning()
        assert not manager.submit(
            IntakeWorker(lib.cfg, "reconnect", lib.key), owner, "重连", mutating=True
        )
        inspect = IntakeWorker(lib.cfg, "load", lib.key)
        assert manager.submit(inspect, owner, "读取批次")
        qtbot.waitUntil(lambda: not manager.running(), timeout=8000)
        assert manager.records[-1]["status"] == "succeeded"
        assert intake.monitor_owner() == marker_owner and _read(lib) == saved
        assert _library_state(lib) == original
        raw = (config.DATA_DIR / "task_history.json").read_text(encoding="utf8")
        assert lib.cfg.jellyfin_api_key not in raw and lib.src.name not in raw
        assert json.loads(raw)[-1]["intake_id"] == lib.key
        restarted = TaskManager()
        try:
            assert restarted.records[-1]["intake_id"] == lib.key
            assert not restarted.running()
        finally:
            restarted._timer.stop()
            restarted.deleteLater()
    finally:
        release.set()
        manager.stop_all()
        qtbot.waitUntil(lambda: not manager.running(), timeout=8000)
        manager._timer.stop()
        manager.deleteLater()


@pytest.fixture
def external(request):
    """Existing fake transport; no encoder executable or server is invoked."""
    from automation.intake_workflow import make_workflow

    job = request.getfixturevalue("simulated_encoder")
    job.key = uuid4().hex
    job.trace.clear()
    plan = make_workflow(["compress", "verify", "subtitles"], backend="yingjian", name="续办")
    paired = _step(job, "workflow", workflow=plan, inputs=[str(job.media)])
    job.selected = [paired["rows"][0]["id"]]
    return job


def test_ambiguous_external_prepare_cannot_be_reissued_after_reopen(external, monkeypatch):
    from automation import intake_compression

    pending = external
    enqueue = intake_compression.yj.enqueue
    issued = []

    def lost(*args, **kwargs):
        reply, _ = enqueue(*args, **kwargs)
        issued.append(reply["batch"]["id"])
        raise RuntimeError("fixture: lost response after external queue creation")

    monkeypatch.setattr(intake_compression.yj, "enqueue", lost)
    with pytest.raises(RuntimeError, match="lost response"):
        pending.do("prepare", ids=pending.selected)
    assert pending.read()["inflight"] == "prepare"
    pending.do("load")
    for command in ("resume", "finish", "prepare", "compress", "reconnect"):
        _forbid(pending, command, ids=pending.selected, backend="yingjian")
    assert issued == ["fake-batch"] and not pending.trace


def test_paused_remote_finishes_once_then_only_local_inventory_resumes(
    external, metadata, monkeypatch
):
    from automation import intake_checks

    pending = external
    pending.do("prepare", ids=pending.selected)
    with pytest.raises(InterruptedError):
        pending.do("compress", ops=["pause", ""], detach=True)
    assert intake.monitor_owner() == pending.key and pending.read()["phase"] == "monitor"
    _forbid(pending, "resume")
    _forbid(pending, "compress")

    def interrupt(*a, **kw):
        raise InterruptedError("fixture: interrupted before subtitle inspection")

    with monkeypatch.context() as patch:
        patch.setattr(intake_checks, "scan", interrupt)
        with pytest.raises(InterruptedError, match="subtitle inspection"):
            pending.do("reconnect", ops=["resume"])
    stored = pending.read()
    assert stored["phase"] == "paused" and stored["pending"]["action"] == "post_inventory"
    assert not intake.monitor_owner()
    assert pending.trace.count("start") == pending.trace.count("resume") == 1
    trace = list(pending.trace)
    pending.do("load")
    pending.do("resume")
    assert pending.read()["phase"] == "inventory"
    assert pending.read()["rows"][0]["compression"]["state"] == "verified"
    assert pending.do("handoff", ids=pending.selected).handoff == [str(pending.media)]
    assert pending.trace == trace


def test_lost_start_reply_and_wrong_monitor_cannot_launch_twice(external, metadata):
    pending = external
    pending.do("prepare", ids=pending.selected)
    pending.on_start = "completed"
    pending.lost_ack = True
    with pytest.raises(RuntimeError):
        pending.do("compress")
    assert pending.read()["phase"] == "monitor" and intake.monitor_owner() == pending.key
    assert pending.trace.count("start") == 1
    marker = intake.batch_root() / "monitor"
    other = uuid4().hex
    marker.write_text(other, encoding="ascii")
    trace = list(pending.trace)
    _forbid(pending, "reconnect")
    assert pending.trace == trace and intake.monitor_owner() == other
    marker.write_text(pending.key, encoding="ascii")
    pending.do("reconnect")
    batch = pending.read()
    assert batch["phase"] == "inventory" and not intake.monitor_owner()
    assert batch["rows"][0]["subtitle"]["state"] == "missing"
    assert pending.trace.count("start") == 1 and "resume" not in pending.trace
    assert not intake.clearance(batch)


def test_preflight_failure_never_freezes_an_unsubmitted_external_batch(external, monkeypatch):
    from automation import intake_compression

    def unavailable(*args, **kwargs):
        raise ValueError("fixture: cannot locate the CLI")

    job = external
    before = job.read()
    with monkeypatch.context() as patch:
        patch.setattr(intake_compression.yj, "inspect", unavailable)
        with pytest.raises(ValueError, match="cannot locate"):
            job.do("prepare", ids=job.selected)
    assert not job.trace and not job.read().get("inflight")
    assert job.read() == before
    job.do("prepare", ids=job.selected)
    assert job.read()["phase"] == "planned" and "start" not in job.trace


def test_interruption_after_terminal_commit_can_only_release_its_own_claim(
    external, monkeypatch, metadata
):
    job = external
    job.do("prepare", ids=job.selected)
    job.on_start = "completed"
    marker = intake.batch_root() / "monitor"
    unlink = Path.unlink

    class SimulatedPowerLoss(BaseException):
        pass

    def crash(path, *args, **kwargs):
        if path == marker:
            raise SimulatedPowerLoss()
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", crash)
        with pytest.raises(SimulatedPowerLoss):
            job.do("compress")
    record = job.read()
    assert intake.monitor_owner() == job.key
    assert record["remote_terminal"] == record["plan"]["id"]
    assert record["compression_result"]["may_be_running"] is False
    assert record["phase"] == "paused" and record["pending"]["action"] == "post_inventory"
    trace = list(job.trace)
    stamp = file_identity(job.media)
    assert trace.count("start") == 1
    job.do("load")
    with pytest.raises(ValueError):
        job.do("release_monitor", rev=record["rev"] - 1)
    assert intake.monitor_owner() == job.key

    foreign = uuid4().hex
    marker.write_text(foreign, encoding="ascii")
    _forbid(job, "release_monitor")
    assert intake.monitor_owner() == foreign
    marker.write_text(job.key, encoding="ascii")

    job.do("release_monitor")
    assert not intake.monitor_owner()
    assert job.read()["phase"] == "paused" and job.trace == trace
    job.do("resume")
    assert job.read()["phase"] == "inventory" and job.trace == trace
    assert file_identity(job.media) == stamp


def test_cancelling_manual_subtitle_approval_returns_to_the_explicit_review(library):
    from automation.intake_workflow import make_workflow

    lib = library
    flow = make_workflow(["pair", "apply", "verify", "subtitles", "generate"])
    batch = _step(lib, "workflow", workflow=flow, inputs=[str(lib.src)])
    selected = [batch["rows"][0]["id"]]
    _step(lib, "apply", ids=selected)
    _step(lib, "verify")
    review = _step(lib, "generate", ids=selected)
    candidate = review["rows"][0]["subtitle"]
    stamp = file_identity(candidate["path"])
    progress = []
    # A real stop after dispatch but before the first write checkpoint.
    runner = intake.Pipeline(
        lib.cfg,
        cancel=lambda: bool(progress),
        log=lambda _: None,
        notify=progress.append,
        command=lambda: "",
    )
    with pytest.raises(InterruptedError):
        runner.execute("approve", lib.key, revision=review["rev"], ids=selected)
    stored = _read(lib)
    assert stored["phase"] == "subtitles" and not stored.get("inflight")
    assert not stored.get("pending") and not stored["rows"][0].get("_todo")
    assert stored["rows"][0]["subtitle"] == candidate
    assert not lib.dst.with_suffix(".srt").exists() and file_identity(candidate["path"]) == stamp
    _forbid(lib, "resume", ids=selected)
    approved = _step(lib, "approve", ids=selected)
    assert approved["rows"][0]["subtitle"]["state"] == "approved"
    assert _step(lib, "rollback")["phase"] == "rolled_back"
    assert not lib.dst.with_suffix(".srt").exists()


@pytest.mark.parametrize("change", ["wrong_receipt", "may_still_run", "unfinished_write"])
def test_unproven_terminal_state_cannot_release_the_external_lock(external, metadata, change):
    job = external
    job.do("prepare", ids=job.selected)
    job.on_start = "completed"
    job.do("compress")
    terminal = job.read()
    assert terminal["phase"] == "inventory"
    if change == "wrong_receipt":
        terminal["remote_terminal"] = "another-remote-batch"
    elif change == "may_still_run":
        terminal["compression_result"]["may_be_running"] = True
    else:
        terminal["inflight"] = "compress"
    intake.Store().save(terminal, [])
    marker = intake.batch_root() / "monitor"
    marker.write_text(job.key, encoding="ascii")
    trace = list(job.trace)
    _forbid(job, "release_monitor")
    assert intake.monitor_owner() == job.key and job.trace == trace


@pytest.mark.parametrize("point", ["copy", "hash"])
def test_stop_during_quarantine_staging_has_real_cancel_receipt_and_can_resume(library, point, monkeypatch):
    import shutil
    from automation import _intake_quarantine as quarantine
    from automation.intake_workflow import make_workflow
    from utils.file_ops import OperationJournal

    lib = library
    source = file_identity(lib.src)
    lib.dst.with_suffix(".zh.srt").write_text(captions(), encoding="utf8")
    workflow = make_workflow(["pair", "apply", "compress", "verify", "subtitles", "cleanup"])
    scan = _step(lib, "workflow", inputs=[str(lib.src)], workflow=workflow)
    _step(lib, "apply", ids=[scan["rows"][0]["id"]])
    assert _step(lib, "prepare")["phase"] == "planned"
    assert _step(lib, "compress")["rows"][0]["compression"]["state"] == "verified"
    output = file_identity(lib.dst)
    sql(lib.cfg, "UPDATE BaseItems SET Size=? WHERE Id='A'", output[0])
    _step(lib, "verify")
    preview = _step(lib, "preview")
    assert len(preview["cleanup_entries"]) == 1 and preview["cleanup_entries"][0]["safe"]

    copy = shutil.copy2
    staged = stopping = False

    def stage(src, dst, *args, **kwargs):
        nonlocal staged, stopping
        result = copy(src, dst, *args, **kwargs)
        if Path(src) == lib.src:
            staged = True
            stopping = point == "copy"
        return result

    def digest(path, poll):
        def request():
            nonlocal stopping
            if point == "hash" and staged and Path(path) == lib.src:
                stopping = True
            return poll()

        return file_identity(path, request)

    worker = _runner(lib)
    worker.cancel = lambda: stopping
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copy2", stage)
        patch.setattr(quarantine, "file_identity", digest)
        with pytest.raises(InterruptedError):
            worker.execute("clean", lib.key, revision=preview["rev"])
    assert staged and stopping
    b = _read(lib)
    assert b["phase"] == "cleanup" and b["cleanup_pending"] and not b.get("inflight")
    assert b["cleanup_entries"] == preview["cleanup_entries"]
    assert not b["cleanup_result"]["operation_ids"] and not list_quarantine()
    (entry,) = [r for r in OperationJournal().all() if r["kind"] == "quarantine"]
    assert entry["state"] == "cancelled" and not Path(entry["target"]).exists()
    assert not Path(entry["stage_path"]).exists()
    assert file_identity(lib.src) == source and file_identity(lib.dst) == output
    done = _step(lib, "clean")
    assert done["phase"] == "done" and done["cleanup_result"]["deleted_files"] == 1
    (op,) = done["cleanup_result"]["operation_ids"]
    assert op != entry["id"] and not lib.src.exists() and restore_quarantined(op)[0]
    assert file_identity(lib.src)[-1] == source[-1] and file_identity(lib.dst) == output


def test_cancel_quarantine_reopen_confirm_remaining_and_restore_both(library, movies, tmp_path):
    """A stopped cleanup keeps the first receipt and asks again for the untouched source."""
    from automation.intake_workflow import make_workflow
    from utils.file_ops import OperationJournal

    lib = library
    ffmpeg, _, _ = movies
    src2 = tmp_path / "RIVER-702_new.mp4"
    dst2 = tmp_path / "RIVER-702.mp4"
    nfo2 = dst2.with_suffix(".nfo")
    # Mirror actual fixture frames so the two approved inputs have different
    # hashes, rather than weakening the duplicate-content guard.
    for origin, output, crf in ((lib.src, src2, 0), (lib.dst, dst2, 31)):
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-n",
                "-i",
                str(origin),
                "-vf",
                "hflip",
                "-c:v",
                "libx264",
                "-threads:v",
                "1",
                "-crf",
                str(crf),
                "-c:a",
                "copy",
                str(output),
            ],
            check=True,
            capture_output=True,
            timeout=40,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    nfo2.write_text("<movie><title>第二部合成样片</title></movie>", encoding="utf8")
    lib.cfg.library_scope_paths.append(str(dst2))
    sql(
        lib.cfg,
        "INSERT INTO BaseItems VALUES('B',?,?,'river',NULL,'Movie','initial-B')",
        str(dst2),
        dst2.stat().st_size,
    )
    sql(lib.cfg, "INSERT INTO MediaStreamInfos VALUES('B','h264',x'ABCD')")
    sql(lib.cfg, "INSERT INTO ItemValuesMap VALUES('river','B')")
    sql(lib.cfg, "INSERT INTO UserData VALUES('B','user1',8),('B','user2',6)")
    pairs = {"A": (lib.src, lib.dst), "B": (src2, dst2)}
    sources = {str(src): file_identity(src) for src, _ in pairs.values()}
    assert len({signature[-1] for signature in sources.values()}) == 2
    sidecars = {}
    for item, (_, target) in pairs.items():
        path = target.with_suffix(".zh.srt")
        path.write_text(captions().replace("这是第", f"影片{item}第"), encoding="utf8")
        sidecars[path] = path.read_bytes()
    original = _library_state(lib), dst2.read_bytes(), nfo2.read_bytes()
    recipe = make_workflow(["pair", "apply", "compress", "verify", "subtitles", "cleanup"])
    plan = _step(lib, "workflow", inputs=list(sources), workflow=recipe)
    assert len(plan["rows"]) == 2 and all(row["eligible"] for row in plan["rows"])
    applied = _step(lib, "apply", ids=[r["id"] for r in plan["rows"]])
    assert applied["phase"] == "ready"
    assert {row["item_id"] for row in applied["rows"]} == set(pairs)
    assert all(file_identity(dst)[-1] == sources[str(src)][-1] for src, dst in pairs.values())
    assert _step(lib, "prepare")["phase"] == "planned"
    compressed = _step(lib, "compress")
    assert all(r["compression"]["state"] == "verified" for r in compressed["rows"])
    output = {dst: file_identity(dst) for _, dst in pairs.values()}
    # Only imitate the scanner's Size update in this test's disposable EF catalogue.
    for item, (_, dst) in pairs.items():
        sql(lib.cfg, "UPDATE BaseItems SET Size=? WHERE Id=?", output[dst][0], item)
    verified = _step(lib, "verify")
    assert len(intake.clearance(verified)) == 2 and not lib.calls
    assert all(r["subtitle"]["state"] == "skipped_existing" for r in verified["rows"])
    preview = _step(lib, "preview")
    assert {e["path"] for e in preview["cleanup_entries"] if e["safe"]} == set(sources)
    moves = []

    def stop_after_move(message):
        if "已移入隔离区，可在任务中心恢复" in message:
            moves.append(message)

    worker = intake.Pipeline(
        lib.cfg,
        cancel=lambda: bool(moves),
        notify=lambda _: None,
        log=stop_after_move,
        command=lambda: "",
    )
    with pytest.raises(InterruptedError):
        worker.execute("clean", lib.key, revision=preview["rev"])
    pending = _read(lib)
    assert len(moves) == 1 and pending["phase"] == "cleanup" and not pending.get("inflight")
    partial = pending["cleanup_result"]
    assert partial["deleted_files"] == 1
    (first,) = partial["operation_ids"]
    (remaining,) = [e for e in pending["cleanup_entries"] if e["safe"]]
    (isolated,) = list_quarantine()
    assert isolated["id"] == first and not Path(isolated["source"]).exists()
    assert {remaining["path"], isolated["source"]} == set(sources)
    assert file_identity(remaining["path"]) == sources[remaining["path"]]
    reopened = _runner(lib)
    reopened.execute("load", lib.key)
    assert reopened.batch == pending and not reopened.changed
    with pytest.raises(ValueError):
        _runner(lib).execute("clean", lib.key, revision=preview["rev"])
    assert _read(lib) == pending and list_quarantine() == [isolated]

    # A new explicit confirmation uses the current revision, never the old list.
    done = _step(lib, "clean")
    result = done["cleanup_result"]
    assert done["phase"] == "done" and result["deleted_files"] == 2
    ids = result["operation_ids"]
    assert len(ids) == len(set(ids)) == 2 and first in ids
    assert result["quarantined_bytes"] == sum(s[0] for s in sources.values())
    assert result["freed_bytes"] == 0 and not result["errors"]
    assert {entry["id"] for entry in list_quarantine()} == set(ids)
    assert all(not Path(p).exists() for p in sources)
    assert all(file_identity(p) == identity for p, identity in output.items())
    assert restore_quarantined(first)[0]
    _forbid(lib, "rollback")
    (other,) = set(ids) - {first}
    assert restore_quarantined(other)[0] and not list_quarantine()
    journal = OperationJournal()
    assert all(journal.get(op)["state"] == "rolled_back" for op in ids)
    assert all(file_identity(p)[-1] == identity[-1] for p, identity in sources.items())
    for item, (src, _) in pairs.items():
        sql(lib.cfg, "UPDATE BaseItems SET Size=? WHERE Id=?", sources[str(src)][0], item)
    restored = _step(lib, "rollback")
    assert restored["phase"] == "rolled_back"
    assert all(row["stage"] == "rolled_back" for row in restored["rows"])
    assert (_library_state(lib), dst2.read_bytes(), nfo2.read_bytes()) == original
    assert all(path.read_bytes() == raw for path, raw in sidecars.items())
