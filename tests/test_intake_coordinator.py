"""Exercise persisted intake commands through a fake YingJian endpoint, never an encoder."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from automation import intake
from automation import intake_compression as comp
from automation import intake_library as library
from automation import intake_subtitles as subtitles
from automation.plans import file_identity
from config import ToolkitConfig


@pytest.fixture
def session(tmp_path, monkeypatch):
    media = tmp_path / "film.mp4"
    media.write_bytes(b"synthetic source")
    temp = tmp_path / "busy.part.mp4"
    temp.write_bytes(b"incomplete")
    cli = tmp_path / "fixture.exe"
    cli.write_bytes(b"never execute")
    db = tmp_path / "catalogue.sqlite"
    db.touch()
    cfg = ToolkitConfig(yj_cli=str(cli), yj_catalogue=str(db), jellyfin_api_key="test-only-secret")
    s = SimpleNamespace(
        key=uuid4().hex,
        cfg=cfg,
        media=media,
        temp=temp,
        trace=[],
        events=[],
        logs=[],
        batch={},
        on_start="running",
        lost_ack=False,
    )

    def plan(_cli, _db, videos, folder, cancel, log):
        assert list(videos) == [str(media)] and folder == intake.batch_root() / s.key
        size, mtime, dev, ino, _ = file_identity(media)
        s.batch = dict(
            id="fake-batch",
            state="planned",
            options=dict(replace=True, keep_backup=True),
            total=1,
            items=[
                dict(
                    state="pending",
                    path=str(media),
                    old_size=size,
                    fingerprint=[dev, ino, size, mtime],
                )
            ],
        )
        return dict(batch=s.batch), str(tmp_path / "fixture.sqlite")

    def remote(_cli, _db, verb, *args):
        assert _cli == cli and _db == db and args[0] == "fake-batch"
        s.trace.append(verb)
        if verb == "status":
            if getattr(s, "unreachable", False):
                raise RuntimeError("status unavailable")
            return dict(batch=s.batch)
        assert intake.monitor_owner() == s.key
        if verb in ("start", "resume"):
            assert args[-1] == "--confirm-replace"
        item = s.batch["items"][0]
        s.batch["state"] = {
            "start": s.on_start,
            "pause": "paused",
            "resume": "completed",
            "cancel": "cancelled",
        }[verb]
        if s.batch["state"] == "completed":
            media.write_bytes(b"encoded")
            item.update(state="verified", new_size=media.stat().st_size)
        elif s.batch["state"] in (
            "failed",
            "interrupted",
            "blocked",
            "cancelled",
            "completed_with_errors",
        ):
            item.update(state="failed", error="test terminal error")
        if verb == "start" and s.lost_ack:
            raise RuntimeError("lost ack")
        return dict(ok=True)

    monkeypatch.setattr(comp.yj, "inspect", lambda _: (cli, db, "1.5.0"))
    monkeypatch.setattr(comp.yj, "probe", lambda *_: {})
    monkeypatch.setattr(comp.yj, "enqueue", plan)
    monkeypatch.setattr(comp.yj, "cli_call", remote)
    monkeypatch.setattr(
        comp, "_online", lambda *_: pytest.fail("direct mode must not contact a server")
    )

    def execute(action, *, ops=(), detach=False, rev=None, **kwargs):
        # Every command starts from scratch, as after a window or app restart.
        revision = 0 if action == "direct" else intake.Store().load(s.key)["rev"]
        commands = iter(ops)
        events = []

        def notify(snap):
            events.append(snap)
            s.events.append(snap)

        worker = intake.Pipeline(
            cfg,
            cancel=lambda: detach and any(e.get("paused") for e in events),
            log=s.logs.append,
            notify=notify,
            command=lambda: next(commands),
        )
        worker.execute(
            action, s.key, revision=revision if rev is None else rev, backend="yingjian", **kwargs
        )
        return worker

    s.do = execute
    s.read = lambda: intake.Store().load(s.key)
    execute("direct", inputs=[str(media), str(temp)])
    initial = s.read()
    assert initial["phase"] == "paired" and len(initial["rows"]) == 1
    execute("prepare", ids=[initial["rows"][0]["id"]])
    assert s.read()["phase"] == "planned" and "start" not in s.trace
    return s


def test_pause_detach_restart_and_resume_are_one_external_batch(session):
    s = session
    before = file_identity(s.media)
    with pytest.raises(InterruptedError):
        s.do("compress", ops=["pause", ""], detach=True)
    assert s.trace.count("start") == 1 and s.trace.count("pause") == 1 and "cancel" not in s.trace
    assert s.read()["phase"] == "monitor" and intake.monitor_owner() == s.key
    assert s.read()["compression_result"]["remote_state"] == "paused"
    trace = list(s.trace)
    s.do("load")
    for action in ("finish", "compress", "rollback"):
        with pytest.raises(ValueError):
            s.do(action)
    assert s.trace == trace
    worker = s.do("reconnect", ops=["resume"])
    b = s.read()
    assert b["phase"] == "done" and not b.get("inflight") and not worker.problems
    assert (
        s.trace.count("start") == 1 and s.trace.count("resume") == 1 and not intake.monitor_owner()
    )
    item = b["rows"][0]["compression"]
    assert item["state"] == "verified" and item["input_identity"] == before
    assert item["output_identity"] == file_identity(s.media)
    assert s.temp.read_bytes() == b"incomplete"
    assert "test-only-secret" not in repr(b)


def test_lost_ack_is_recoverable_and_uses_original_configuration(session):
    s = session
    s.lost_ack = True
    with pytest.raises(comp.CompressionStatusError):
        s.do("compress")
    assert intake.monitor_owner() == s.key
    cli = s.cfg.yj_cli
    s.cfg.yj_cli = "another.exe"
    trace = list(s.trace)
    with pytest.raises(ValueError):
        s.do("reconnect")
    assert s.trace == trace and s.read()["phase"] == "monitor"
    s.cfg.yj_cli = cli
    # Recreate the missing monitor claim on reconnect before sending any command.
    (intake.batch_root() / "monitor").unlink()
    worker = s.do("reconnect", ops=["cancel"])
    assert worker.problems and s.read()["phase"] == "attention" and not intake.monitor_owner()
    assert s.trace.count("start") == s.trace.count("cancel") == 1


def test_reconnect_to_pending_batch_never_starts_without_new_confirmation(session):
    s = session
    s.unreachable = True
    with pytest.raises(comp.CompressionStatusError):
        s.do("compress")
    assert s.read()["phase"] == "monitor" and intake.monitor_owner() == s.key
    s.unreachable = False
    s.do("reconnect")
    assert s.read()["phase"] == "planned" and not intake.monitor_owner() and "start" not in s.trace
    s.on_start = "completed"
    s.do("compress")
    assert s.read()["phase"] == "done" and s.trace.count("start") == 1


def test_externally_paused_batch_only_accepts_explicit_resume(session):
    s = session
    s.batch["state"] = "paused"
    s.do("compress", ops=["resume"])
    assert s.events[0]["paused"] and s.read()["phase"] == "done"
    assert s.trace.count("resume") == 1 and "start" not in s.trace


def test_another_monitor_owner_cannot_be_overwritten(session):
    s = session
    key = uuid4().hex
    marker = intake.batch_root() / "monitor"
    marker.write_text(key, encoding="ascii")
    with pytest.raises((ValueError, FileExistsError)):
        s.do("compress")
    assert (
        intake.monitor_owner() == key and s.read()["phase"] == "planned" and "start" not in s.trace
    )


@pytest.mark.parametrize(
    "state", ["failed", "interrupted", "blocked", "cancelled", "completed_with_errors", "completed"]
)
def test_confirmed_terminal_state_releases_monitor(session, state):
    s = session
    s.on_start = state
    worker = s.do("compress")
    b = s.read()
    assert not intake.monitor_owner() and not b["inflight"]
    assert b["compression_result"]["remote_state"] == state
    assert b["compression_result"]["state"] == (
        "failed" if state in ("blocked", "completed_with_errors") else state
    )
    assert b["compression_result"]["may_be_running"] is False
    if state == "completed":
        assert b["phase"] == "done" and not worker.problems
        assert intake.summary(b)["压缩通过"] == 1
    else:
        assert worker.problems and b["phase"] == "attention"
        assert b["rows"][0]["stage"] == "failed" and intake.summary(b)["压缩通过"] == 0
        assert s.media.read_bytes() == b"synthetic source"
    with pytest.raises(ValueError):
        s.do("compress")
    assert s.trace.count("start") == 1


def test_stale_revision_or_changed_catalogue_cannot_claim_monitor(session):
    s = session
    with pytest.raises(ValueError):
        s.do("compress", rev=s.read()["rev"] - 1)
    s.cfg.yj_catalogue = str(s.media.parent / "changed.sqlite")
    with pytest.raises(ValueError):
        s.do("compress")
    assert s.read()["phase"] == "planned" and "start" not in s.trace and not intake.monitor_owner()


@pytest.mark.parametrize("changed", ["file", "subtitle", "db", "finish"])
def test_cleanup_rechecks_after_reopen_before_any_move(session, monkeypatch, changed):
    s = session
    b = s.read()
    b.update(phase="subtitles", direct=False, context=intake.context(s.cfg, False))
    row = b["rows"][0]
    sub = dict(state="approved", subtitle_identity=["first"])
    verify = dict(ok=True, identity=file_identity(s.media))
    row.update(
        kind="matched",
        stage="verified",
        compression=dict(state="verified"),
        verification=verify,
        subtitle=sub,
        library_undo={"fixture": True},
    )
    intake.Store().save(b)
    monkeypatch.setattr(
        comp, "cleanup_plan", lambda *_a, **_kw: [dict(path=str(s.media), safe=True, size=1)]
    )
    monkeypatch.setattr(comp, "cleanup", lambda *_a, **_kw: pytest.fail("unexpected cleanup"))
    monkeypatch.setattr(subtitles, "inspect", lambda *_a, **_kw: {row["id"]: sub})
    monkeypatch.setattr(library, "verify_item", lambda *_a, **_kw: verify)
    s.do("preview")
    assert s.read()["phase"] == "cleanup"
    s.do("load")
    if changed == "file":
        verify["identity"] = ["changed"]
    elif changed == "subtitle":
        sub["subtitle_identity"] = ["changed"]
    elif changed == "db":
        verify["ok"] = False
    else:
        s.do("finish")
    with pytest.raises(ValueError):
        s.do("clean")
    assert s.media.read_bytes() == b"synthetic source" and "cleanup_result" not in s.read()
