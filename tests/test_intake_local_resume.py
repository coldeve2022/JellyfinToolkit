"""Process loss and restart with synthetic videos, real CPU FFmpeg, no server."""
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

from automation import intake_local as local
from automation.plans import file_identity
from tests.test_intake_local import env as local_env, video, undo  # noqa: F401
from utils.file_ops import OperationJournal
from utils.profile_lock import ProfileLock


@pytest.fixture
def sample(request):
    return request.getfixturevalue("local_env")


def prepare(env, direct=True):
    rows = [dict(video(env, f"片段-{i}.mp4", direct=direct), id=str(i)) for i in range(2)]
    plan = local.prepare(env.cfg, rows, env.batch, direct=direct, cancel=lambda: False,
                         log=env.notes.append)
    assert all(item["state"] == "planned" for item in plan["items"])
    return rows, plan, env.batch / ("local-" + plan["id"])


def run(env, rows, plan, **options):
    args = dict(direct=plan["direct"], reconnect=False, cancel=lambda: False, log=env.notes.append,
                notify=env.progress.append, command=lambda: "")
    args.update(options)
    rows, plan = json.loads(json.dumps([rows, plan]))
    return local.run(env.cfg, rows, plan, env.batch, **args)


CHILD = r"""
import json, os, sys
sys.path.insert(0, sys.argv[1])
from automation import intake_local as local
from config import ToolkitConfig
rows, plan, folder = json.loads(sys.stdin.buffer.read())
def exit_now(item):
    assert item["state"] == "verified"
    os._exit(78)
local.run(ToolkitConfig(merge_ffmpeg_path=plan["tools"]["ffmpeg"]),
          rows, plan, folder, direct=plan["direct"], reconnect=False,
          cancel=lambda:False, command=lambda:"", notify=lambda _:None, log=lambda _:None,
          on_item=exit_now)
"""


@pytest.mark.parametrize("direct", [True, False])
def test_process_exit_before_batch_sync_reuses_receipt_and_allows_undo(sample, direct, monkeypatch):
    rows, plan, folder = prepare(sample, direct)
    originals = [Path(r["dst"]).read_bytes() for r in rows]
    child = subprocess.run(
        [sys.executable, "-I", "-B", "-c", CHILD, str(Path(__file__).resolve().parents[1])],
        input=json.dumps([rows, plan, str(sample.batch)]).encode(), cwd=sample.root,
        env=dict(os.environ, JELLYFIN_TOOLKIT_DATA_DIR=str(sample.root / "child"),
                 JELLYFIN_TOOLKIT_OFFLINE="1"),
        timeout=45, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert child.returncode == 78, child.stderr
    assert not (folder / "result.json").exists()
    receipt = json.loads((folder / "item-1.json").read_text(encoding="utf8"))
    assert receipt["output_identity"] == file_identity(rows[0]["dst"])
    assert not (folder / "item-2.json").exists()
    with pytest.raises(ValueError):
        run(sample, rows, plan)
    observed = []
    encode = local.media.encode

    def track(tools, path, *args):
        observed.append(str(path))
        return encode(tools, path, *args)

    monkeypatch.setattr(local.media, "encode", track)
    items = []
    result = run(sample, rows, plan, resume=True, on_item=items.append)
    assert result["state"] == "completed" and not result["resumable"]
    assert items == result["items"] and items[0] == receipt
    assert observed == [rows[1]["dst"]]
    assert len(OperationJournal(folder / "operations.sqlite").all()) == 2
    assert sample.progress[-1]["success"] == 2 and sample.progress[-1]["samples"] == 1
    assert run(sample, rows, plan, resume=True) == result
    assert observed == [rows[1]["dst"]]
    for r, item, original in zip(rows, items, originals):
        r.update(compression=item)
        assert undo(sample, r)["ok"] and Path(r["dst"]).read_bytes() == original
    with pytest.raises(ValueError):
        run(sample, rows, plan, resume=True)


@pytest.mark.parametrize("when", ["after_encode", "pause", "after_commit"])
def test_stop_points_preserve_exact_completion_count(sample, when, monkeypatch):
    rows, plan, folder = prepare(sample)
    stop = False
    commands = iter(["pause", "cancel"]) if when == "pause" else iter(())
    method = local.media if when == "after_encode" else local
    name = "encode" if when == "after_encode" else "safe_replace"
    original = getattr(method, name)

    def tracked(*args, **kwargs):
        nonlocal stop
        result = original(*args, **kwargs)
        stop = True
        return result

    with monkeypatch.context() as during:
        during.setattr(method, name, tracked)
        partial = run(sample, rows, plan, cancel=lambda: stop, command=lambda: next(commands, ""))
    assert partial["state"] == "cancelled" and partial["resumable"] and not partial["blocked"]
    count = int(when == "after_commit")
    assert len(list(folder.glob("item-*.json"))) == count
    assert sample.progress[-1]["completed"] == count
    assert len(OperationJournal(folder / "operations.sqlite").all()) == count
    if not count:
        assert file_identity(rows[0]["dst"]) == plan["items"][0]["input_identity"]
    for row, item in zip(rows, partial["items"]):
        row["compression"] = item
    done = run(sample, rows, plan, resume=True)
    assert done["state"] == "completed"
    assert len(OperationJournal(folder / "operations.sqlite").all()) == 2


def test_encoder_failure_retries_only_the_failure(sample, monkeypatch):
    rows, plan, folder = prepare(sample)
    encode = local.media.encode
    encoded = []

    def flaky(tools, path, *args):
        encoded.append(str(path))
        if len(encoded) == 1:
            raise RuntimeError("temporary encode failure")
        return encode(tools, path, *args)

    monkeypatch.setattr(local.media, "encode", flaky)
    result = run(sample, rows, plan)
    assert result["state"] == "failed" and result["resumable"]
    assert [i["state"] for i in result["items"]] == ["failed", "verified"]
    resumed = run(sample, rows, plan, resume=True)
    assert resumed["state"] == "completed"
    assert encoded == [rows[0]["dst"], rows[1]["dst"], rows[0]["dst"]]
    assert len(OperationJournal(folder / "operations.sqlite").all()) == 2


@pytest.mark.parametrize("damage", ["backup", "output", "pending", "receipt", "journal", "claim", "empty_db"])
def test_inconsistent_recovery_evidence_refuses_all_new_encodes(sample, monkeypatch, damage):
    rows, plan, folder = prepare(sample)
    items = []
    run(sample, rows, plan, on_item=items.append, cancel=lambda: bool(items))
    item, = items
    if damage == "receipt":
        (folder / "item-1.json").unlink()
    elif damage == "claim":
        (folder / "claimed").unlink()
    elif damage == "empty_db":
        (folder / "operations.sqlite").write_bytes(b"")
    elif damage == "journal":
        OperationJournal(folder / "operations.sqlite").update(item["operation_id"], "staged")
    else:
        path = Path({"backup": item["backup_path"], "output": rows[0]["dst"],
                     "pending": rows[1]["dst"]}[damage])
        old = path.stat()
        path.write_bytes(b"x" * old.st_size)
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    before = [file_identity(r["dst"]) for r in rows]
    monkeypatch.setattr(local.media, "encode", lambda *_: pytest.fail("unapproved resume"))
    with pytest.raises(ValueError):
        run(sample, rows, plan, resume=True)
    assert [file_identity(r["dst"]) for r in rows] == before


def test_precommit_stop_cannot_publish_or_increment_count(sample, monkeypatch):
    rows, plan, folder = prepare(sample)
    staged = []
    update = OperationJournal.update

    def stop_at_stage(self, op_id, state, **args):
        result = update(self, op_id, state, **args)
        if state == "staged":
            staged.append(op_id)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(OperationJournal, "update", stop_at_stage)
        interrupted = run(sample, rows, plan, cancel=lambda: bool(staged))
    assert interrupted["state"] == "cancelled" and interrupted["resumable"]
    assert OperationJournal(folder / "operations.sqlite").get(staged[0])["state"] == "cancelled"
    assert sample.progress[-1]["completed"] == 0 and not (folder / "item-1.json").exists()
    assert file_identity(rows[0]["dst"]) == plan["items"][0]["input_identity"]
    assert run(sample, rows, plan, resume=True)["state"] == "completed"


def test_no_resume_before_first_run_or_while_locked(sample):
    rows, plan, folder = prepare(sample)
    with pytest.raises(ValueError):
        run(sample, rows, plan, resume=True)
    stopped = run(sample, rows, plan, cancel=lambda: True)
    assert stopped["resumable"]
    with ProfileLock(folder), pytest.raises(ValueError):
        run(sample, rows, plan, resume=True)
    assert file_identity(rows[0]["dst"]) == plan["items"][0]["input_identity"]


def test_tool_directory_unavailable_before_launch_leaves_original_plan_ready(sample):
    from automation.intake import Pipeline, Store

    # Use the normal local PATH fallback while the configured tools directory
    # exists. Only the disposable directory vanishes, never a real executable.
    tools = sample.root / "tools"
    tools.mkdir()
    sample.cfg.merge_ffmpeg_path = str(tools)
    path = Path(video(sample)["dst"])
    original = path.read_bytes()
    key = uuid4().hex

    def worker():
        return Pipeline(sample.cfg, cancel=lambda: False, log=sample.notes.append,
                        notify=sample.progress.append, command=lambda: "")

    worker().execute("direct", key, inputs=[str(path)])
    b = Store().load(key)
    worker().execute("prepare", key, revision=b["rev"], ids=[b["rows"][0]["id"]])
    ready = Store().load(key)
    folder = Store().root / key / ("local-" + ready["plan"]["id"])
    hidden = tools.rename(sample.root / "offline-tools")
    attempt = worker()
    with pytest.raises(ValueError, match="FFmpeg"):
        attempt.execute("compress", key, revision=ready["rev"])
    assert not attempt.changed and Store().load(key) == ready and ready["phase"] == "planned"
    assert not (folder / "claimed").exists() and not (folder / "operations.sqlite").exists()
    assert path.read_bytes() == original
    hidden.rename(tools)
    worker().execute("compress", key, revision=ready["rev"])
    done = Store().load(key)
    assert done["phase"] == "done" and done["rows"][0]["compression"]["state"] == "verified"
    assert len(OperationJournal(folder / "operations.sqlite").all()) == 1
    worker().execute("rollback", key, revision=done["rev"])
    assert path.read_bytes() == original


@pytest.mark.parametrize("inventory", [False, True])
def test_pipeline_resumes_only_remaining_items_and_preserves_undo(sample, monkeypatch, inventory):
    from automation.intake import Pipeline, Store
    from automation.intake_workflow import make_workflow

    paths = [video(sample, f"feature-{i}.mkv")["dst"] for i in range(2)]
    originals = [Path(p).read_bytes() for p in paths]
    key = uuid4().hex
    encoded = []
    encode = local.media.encode

    def track(tools, src, *args):
        encoded.append(str(src))
        return encode(tools, src, *args)

    def invoke(action, *, stop=False, **kwargs):
        events = []
        worker = Pipeline(sample.cfg, cancel=lambda: stop and bool(events) and events[-1].get("success") == 1,
                          notify=events.append, command=lambda: "", log=sample.notes.append)
        rev = 0 if action in ("direct", "workflow") else Store().load(key)["rev"]
        worker.execute(action, key, revision=rev, **kwargs)
        assert not worker.problems, worker.problems
        return Store().load(key), events, worker

    monkeypatch.setattr(local.media, "encode", track)
    if inventory:
        b, _, _ = invoke("workflow", inputs=paths,
                         workflow=make_workflow(["compress", "verify", "subtitles"]))
    else:
        b, _, _ = invoke("direct", inputs=paths)
    ids = [r["id"] for r in b["rows"]]
    invoke("prepare", ids=ids)
    with pytest.raises(InterruptedError):
        invoke("compress", stop=True)
    b = Store().load(key)
    assert b["phase"] == "paused" and b["pending"]["done"] == 1 and b["pending"]["total"] == 2
    first = b["rows"][0]["compression"]
    assert first["state"] == "verified" and encoded == paths[:1]
    b, events, _ = invoke("resume")
    assert b["phase"] == ("inventory" if inventory else "done")
    assert b["rows"][0]["compression"] == first and encoded == paths
    assert "pending" not in b and not b.get("inflight")
    assert any(e.get("current") == 2 and e["completed"] == 1 and not e["samples"] for e in events)
    assert any(e.get("success") == e.get("completed") == e.get("total") == 2 and e["samples"] == 1
               for e in events)
    if inventory:
        assert all(r["subtitle"]["state"] == "missing" for r in b["rows"])
        _, _, worker = invoke("handoff", ids=ids)
        assert worker.handoff == paths
    restored, _, _ = invoke("rollback")
    assert restored["phase"] == "rolled_back"
    assert [Path(p).read_bytes() for p in paths] == originals
