"""Isolated fake CLI transport. Never starts an encoder, a server, or an actual CLI."""

from contextlib import closing, nullcontext
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from automation import intake_compression as comp
from automation import _intake_db as db
from automation import _intake_yj as yj
from automation.plans import file_identity
from utils.file_ops import OperationJournal, safe_replace
from utils.trash import list_quarantine, restore_quarantined

OPTS = dict(cancel=lambda: False, log=lambda v: None)


def _database(path):
    with closing(sqlite3.connect(path)) as c, c:
        c.executescript("""
        CREATE TABLE videos(key TEXT PRIMARY KEY, data TEXT);
        CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE jobs(id TEXT PRIMARY KEY,data TEXT);
        CREATE TABLE batches(id TEXT PRIMARY KEY,state TEXT,data TEXT);
        INSERT INTO settings VALUES('queue_options','{"prior": true}');
        INSERT INTO jobs VALUES('old','{"state":"verified"}');
        """)


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    folder = tmp_path / "batch"
    folder.mkdir()
    cli = tmp_path / "stub.exe"
    cli.write_bytes(b"stub")
    catalogue = tmp_path / "data" / "catalogue.sqlite"
    catalogue.parent.mkdir()
    media = tmp_path / "test.mp4"
    media.write_bytes(b"synthetic video")
    cfg = SimpleNamespace(yj_cli=str(cli), yj_catalogue=str(catalogue))
    env = SimpleNamespace(
        file=media,
        db=catalogue,
        folder=folder,
        cfg=cfg,
        trace=[],
        progress=[],
        batch={},
        rows=[dict(id="r", src=str(media), dst=str(media), kind="direct")],
    )

    def invoke(cmd, **kwargs):
        assert cmd[:3] == [str(cli), "--data-dir", str(catalogue.parent)]
        verb = cmd[3]
        env.trace.append(verb)
        answer = dict(ok=True, schema_version=1)
        if verb == "version":
            answer.update(version="1.5.0")
        elif verb == "plan" and cmd[4:] == ["--queue"]:
            _database(catalogue)
            answer.update(batch=None)
        elif verb == "plan":
            assert cmd[4:] == ["--queue", "--replace"]
            with yj.connect(catalogue) as c:
                settings = dict(c.execute("SELECT key,value FROM settings"))
                assert json.loads(settings["queue_paths"]) == [str(media)]
                video = json.loads(c.execute("SELECT data FROM videos").fetchone()[0])
                assert isinstance(video["fps"], float) and "audio" not in video
            stamp = file_identity(media)
            env.batch = dict(
                id="fake",
                state="planned",
                options=json.loads(settings["queue_options"]),
                total=1,
                items=[
                    dict(
                        path=str(media),
                        state="pending",
                        old_size=stamp[0],
                        fingerprint=stamp[2:4] + stamp[:2],
                    )
                ],
            )
            answer.update(batch=env.batch)
            if getattr(env, "skip", False):
                answer.update(batch=None, skipped_completed=[str(media)])
            if getattr(env, "wrong", False):
                env.batch["options"]["keep_backup"] = False
        elif verb == "status":
            assert cmd[4:] == ["fake"]
            answer.update(batch=env.batch)
        else:
            assert cmd[4:] == ["fake"] + (
                ["--confirm-replace"] if verb in ("start", "resume") else []
            )
            env.batch["state"] = {
                "start": "running",
                "pause": "paused",
                "resume": "completed",
                "cancel": "cancelled",
            }[verb]
            if verb == "resume":
                media.write_bytes(b"encoded")
                env.batch["items"][0].update(state="verified", new_size=7)
            if verb == "start" and getattr(env, "lost", False):
                return SimpleNamespace(stdout="not json", returncode=1)
        return SimpleNamespace(stdout=json.dumps(answer), returncode=0)

    monkeypatch.setattr(
        yj, "subprocess", SimpleNamespace(run=invoke, DEVNULL=-3, SubprocessError=RuntimeError)
    )
    monkeypatch.setattr(
        yj,
        "probe",
        lambda _, p: dict(
            path=p,
            size=Path(p).stat().st_size,
            duration=300,
            width=640,
            height=320,
            codec="h264",
            fps=24.0,
            audio=True,
        ),
    )
    assert not comp.check_tools(cfg, **OPTS)["ok"]
    assert not env.trace
    assert comp.check_tools(cfg, initialize=True, **OPTS)["ok"]
    env.prepare = lambda: comp.prepare(cfg, env.rows, folder, direct=True, **OPTS)

    def run(plan, ops=(), *, reconnect=False, cancel=lambda: False):
        commands = iter(ops)
        return comp.run(
            cfg,
            env.rows,
            plan,
            folder,
            direct=True,
            reconnect=reconnect,
            command=lambda: next(commands),
            notify=env.progress.append,
            cancel=cancel,
            log=OPTS["log"],
        )

    env.run = run
    return env


def test_preparation_only_restores_settings_preserves_jobs_and_metadata(adapter):
    a = adapter
    with yj.connect(a.db, write=True) as conn:
        conn.execute(
            "INSERT INTO videos VALUES(?,?)",
            (
                str(a.file).lower(),
                json.dumps(dict(path=str(a.file), users={"prior": 1}, ids=["1"])),
            ),
        )
    before = file_identity(a.file)
    plan = a.prepare()
    assert Path(plan["snapshot"]).exists()
    assert a.run(plan, reconnect=True)["state"] == "planned"
    assert "start" not in a.trace and file_identity(a.file) == before
    with yj.connect(a.db) as c:
        assert c.execute("SELECT key,value FROM settings").fetchall() == [
            ("queue_options", '{"prior": true}')
        ]
        assert c.execute("SELECT id FROM jobs").fetchall() == [("old",)]
        obj = json.loads(c.execute("SELECT data FROM videos").fetchone()[0])
        assert obj["users"] == {"prior": 1} and obj["ids"] == ["1"]


def test_confirm_once_pause_resume_and_reconnect(adapter):
    a = adapter
    before = file_identity(a.file)
    plan = a.prepare()
    result = a.run(plan, ["pause", "resume"])
    assert result["state"] == "completed"
    assert [snap["paused"] for snap in a.progress] == [False, True, False]
    assert a.progress[-1]["completed"] == 1 and a.progress[-1]["eta_deadline"] is None
    assert result["items"][0]["input_identity"] == before
    assert result["items"][0]["output_identity"] == file_identity(a.file)
    assert a.run(plan, reconnect=True)["state"] == "completed"
    assert a.trace.count("start") == 1
    a.file.write_bytes(b"wrong result")
    assert a.run(plan, reconnect=True)["state"] == "failed"


def test_remote_cancel_distinct_from_detach_and_lost_ack(adapter):
    a = adapter
    a.lost = True
    plan = a.prepare()
    with pytest.raises(comp.CompressionStatusError):
        a.run(plan)
    out = a.run(plan, reconnect=True, cancel=lambda: True)
    assert out["monitoring_stopped"] and out["may_be_running"] and "cancel" not in a.trace
    a.batch["state"] = "paused"
    out = a.run(plan, ["cancel"], reconnect=True)
    assert out["state"] == "cancelled" and not out["may_be_running"] and a.trace.count("start") == 1
    a.batch["state"] = "planned"
    with pytest.raises(comp.CompressionStatusError):
        a.run(plan)
    assert a.trace.count("start") == 1


def test_invalid_options_or_status_or_changed_input_prevent_execution(adapter):
    a = adapter
    a.wrong = True
    with pytest.raises(ValueError, match="备份"):
        a.prepare()
    a.wrong = False
    plan = a.prepare()
    a.batch["items"][0]["path"] = "other.mp4"
    with pytest.raises(comp.CompressionStatusError):
        a.run(plan)
    a.batch["items"][0]["path"] = str(a.file)
    a.file.write_bytes(b"changed")
    with pytest.raises(ValueError, match="发生|变化"):
        a.run(plan)
    assert "start" not in a.trace


def test_skip_requires_exact_list_and_foreign_queue_untouched(adapter):
    a = adapter
    a.skip = True
    assert a.prepare()["state"] == "skipped"
    with yj.connect(a.db, write=True) as c:
        c.execute("INSERT INTO settings VALUES('queue_paths','[1]')")
    with pytest.raises(ValueError, match="待处理"):
        a.prepare()
    with yj.connect(a.db) as c:
        assert c.execute("SELECT value FROM settings WHERE key='queue_paths'").fetchone() == (
            "[1]",
        )


def test_check_tools_cannot_initialize_nonempty_directory(adapter):
    a = adapter
    a.db.rename(a.db.with_suffix(".bak"))
    assert not comp.check_tools(a.cfg, initialize=True, **OPTS)["ok"]
    assert not a.db.exists() and a.trace.count("plan") == 1


def test_online_gate_requires_authenticated_matching_item(tmp_path, monkeypatch):
    library = tmp_path / "library.db"
    library.touch()
    row = {
        "database": str(library),
        "database_id": [library.stat().st_dev, library.stat().st_ino],
        "db_path": "a.mp4",
        "dst": "a.mp4",
        "item_id": "item",
        "source_identity": [8],
    }
    cfg = SimpleNamespace(
        jellyfin_api_key="stub", jellyfin_server="http://example.invalid", library_path_mappings=[]
    )
    monkeypatch.setattr(db, "database", lambda _: library)
    monkeypatch.setattr(db, "connect", lambda _: nullcontext())
    monkeypatch.setattr(db, "read", lambda *_: ({"size": 8, "tag": True}, None, None))
    monkeypatch.setattr(comp.api, "_get_user_id", lambda *_: "user")
    probe = SimpleNamespace(ok=True, kind="jellyfin", authenticated=False)
    monkeypatch.setattr(comp.api, "server_probe", lambda *_: probe)
    data = {"Path": "other", "Id": "item"}
    monkeypatch.setattr(comp.api, "_req", lambda *args, **kwargs: (200, data))
    with pytest.raises(ValueError, match="验证"):
        comp._online(cfg, [row], OPTS["cancel"])
    probe.authenticated = True
    with pytest.raises(ValueError, match="回读"):
        comp._online(cfg, [row], OPTS["cancel"])
    data["Path"] = row["db_path"]
    comp._online(cfg, [row], OPTS["cancel"])


@pytest.fixture
def reviewed(tmp_path):
    import config

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    batch = tmp_path / "batch"
    journal = OperationJournal(batch / "library-operations.db")
    src = tmp_path / "fresh.mp4"
    src.write_bytes(b"new copy content")
    dst = tmp_path / "library.mp4"
    dst.write_bytes(b"before")
    result = safe_replace(src, dst, kind="intake_video", journal=journal)
    assert result["ok"]
    operation = journal.get(result["operation_id"])
    before = file_identity(dst)
    dst.write_bytes(b"encoded")
    after = file_identity(dst)
    row = dict(
        id="r",
        kind="matched",
        source_registered=False,
        src=str(src),
        dst=str(dst),
        stage="verified",
        source_identity=file_identity(src),
        verification=dict(
            ok=True, path=str(dst), identity=after, tag=True, dbsize=True, size=after[0], dur=6
        ),
        compression=dict(
            state="verified", path=str(dst), input_identity=before, output_identity=after
        ),
        subtitle=dict(state="approved"),
        library_undo=dict(
            output_identity=before,
            source_sha256=before[-1],
            journal=str(journal.path),
            db_backup=str(batch / "library-before.db"),
            operations=[operation],
        ),
    )
    return batch, src, dst, row


def test_cleanup_is_recoverable_and_never_walks_for_siblings(reviewed):
    batch, src, dst, row = reviewed
    work = src.parent / ".vsm-work"
    work.mkdir()
    foreign = work / "other.original"
    foreign.write_bytes(src.read_bytes())
    approved = comp.cleanup_plan(None, [row], batch, **OPTS)
    assert len(approved) == 1 and approved[0]["safe"]
    out = comp.cleanup(None, [row], approved, batch, **OPTS)
    assert out["freed_bytes"] == 0 and out["quarantined_bytes"] == 16 and out["deleted_files"] == 1
    assert not src.exists() and dst.read_bytes() == b"encoded" and foreign.is_file()
    assert Path(row["library_undo"]["operations"][0]["backup_path"]).read_bytes() == b"before"
    assert list_quarantine()[0]["id"] == out["operation_ids"][0]
    assert (
        restore_quarantined(out["operation_ids"][0])[0] and src.read_bytes() == foreign.read_bytes()
    )


@pytest.mark.parametrize(
    "changed", ["source", "registered", "target", "subtitle", "unmatched", "compression", "other_batch", "forged"]
)
def test_changed_or_unapproved_cleanup_never_moves_anything(reviewed, changed):
    batch, src, dst, row = reviewed
    approved = comp.cleanup_plan(None, [row], batch, **OPTS)
    if changed == "source":
        src.write_bytes(b"new content copy")
    elif changed == "registered":
        row["source_registered"] = True
    elif changed == "target":
        dst.write_bytes(b"touched")
    elif changed == "subtitle":
        row["subtitle"]["state"] = "review"
    elif changed == "unmatched":
        row["kind"] = "unmatched"
    elif changed == "compression":
        row["compression"]["state"] = "skipped"
    elif changed == "other_batch":
        batch = batch / "other"
    elif changed == "forged":
        approved[0]["path"] = str(dst)
    out = comp.cleanup(None, [row], approved, batch, **OPTS)
    assert out["skipped"] and out["deleted_files"] == 0 and src.is_file() and dst.is_file()
    assert not list_quarantine()
