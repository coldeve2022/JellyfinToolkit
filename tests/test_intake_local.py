"""Exercise actual local FFmpeg, without a GPU, server, external catalogue or library data."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

from automation import intake_local as engine
from automation.plans import file_identity
from config import ToolkitConfig
from utils import proc


def _run(*cmd):
    return subprocess.run(
        list(map(str, cmd)), capture_output=True, check=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


@pytest.fixture
def env(tmp_path):
    encoder = shutil.which("ffmpeg")
    probe = shutil.which("ffprobe")
    if not encoder or not probe:
        pytest.skip("local FFmpeg and FFprobe required")
    return SimpleNamespace(
        root=tmp_path, batch=tmp_path / "batch", ffmpeg=encoder, ffprobe=probe,
        cfg=ToolkitConfig(merge_ffmpeg_path=encoder, yj_cli="", yj_catalogue=""), notes=[], progress=[],
    )


def video(env, filename="film.mp4", *, direct=True, crf=0, subtitle=False):
    path = env.root / filename
    extra = []
    if subtitle:
        cue = env.root / "words.srt"
        cue.write_text("1\n00:00:00,000 --> 00:00:01,600\nHello world\n")
        extra = ["-i", str(cue), "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s",
                 "-c:s", "mov_text" if path.suffix == ".mp4" else "srt", "-metadata:s:s:0", "language=eng"]
    _run(env.ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
         "testsrc2=s=320x180:r=12", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
         *extra, "-t", 3, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", crf,
         "-threads:v", 1, "-c:a", "aac", str(path))
    identity = file_identity(path)
    row = dict(id="row1", dst=str(path), src=str(path), stage="direct", kind="direct",
               review_stamp=identity[:4])
    if not direct:
        row.update(src=str(env.root / "never-read.mp4"), stage="applied", kind="matched",
                   library_undo=dict(output_identity=identity))
    return row


def prepare(env, row):
    return engine.prepare(env.cfg, [row], env.batch, direct=row["kind"] == "direct",
                          cancel=lambda: False, log=env.notes.append)


def execute(env, row, plan, *, command=lambda: "", cancel=lambda: False, reconnect=False):
    return engine.run(env.cfg, [row], json.loads(json.dumps(plan)), env.batch,
                      direct=row["kind"] == "direct", reconnect=reconnect, cancel=cancel,
                      notify=env.progress.append, log=env.notes.append, command=command)


def undo(env, row):
    return engine.rollback_item(env.cfg, row, env.batch, cancel=lambda: False, log=env.notes.append)


@pytest.mark.parametrize(("ext", "direct"), [("mp4", True), ("mkv", False)])
def test_real_tracks_backup_and_verified_rollback(env, ext, direct):
    row = video(env, f"feature.{ext}", direct=direct, subtitle=True)
    path = Path(row["dst"])
    original = path.read_bytes()
    plan = prepare(env, row)
    assert plan["state"] == "planned" and path.read_bytes() == original
    result = execute(env, row, plan)
    item = result["items"][0]
    assert item["state"] == "verified", item["reason"]
    assert result["state"] == "completed" and item["path"] == row["dst"]
    assert item["saved_bytes"] >= len(original) * .1
    assert item["output_identity"] == file_identity(path)
    assert Path(item["backup_path"]).read_bytes() == original
    if not direct:
        assert item["input_identity"] == row["library_undo"]["output_identity"]
        assert not Path(row["src"]).exists()
    probe = json.loads(_run(env.ffprobe, "-v", "error", "-show_streams", "-of", "json", path))
    assert [stream["codec_type"] for stream in probe["streams"]] == [
        "video", "audio", "audio", "subtitle",
    ]
    assert b"Hello world" in _run(env.ffmpeg, "-v", "error", "-i", path, "-map", "0:s:0", "-f", "srt", "-")
    assert env.progress[-1]["completed"] == 1 and env.progress[-1]["success"] == 1
    assert execute(env, row, plan, reconnect=True) == result
    with pytest.raises(ValueError):
        execute(env, row, plan)
    row["compression"] = item
    assert undo(env, row)["ok"]
    assert path.read_bytes() == original
    assert undo(env, row)["ok"]


def test_insufficient_real_savings_keep_low_bitrate_input(env):
    row = video(env, crf=46)
    before = file_identity(row["dst"])
    result = execute(env, row, prepare(env, row))
    item = result["items"][0]
    assert item["state"] == "skipped" and item["trial_size"] > before[0] * .90
    assert not item.get("operation_id") and before == file_identity(row["dst"])


def test_cancel_while_real_encoder_is_running(env, monkeypatch):
    row = video(env)
    plan = prepare(env, row)
    before = file_identity(row["dst"])
    running = []
    real = proc.run_streaming

    def tracked(cmd, **kwargs):
        if "-crf" in cmd:
            kwargs["on_started"] = running.append
        return real(cmd, **kwargs)

    monkeypatch.setattr(proc, "run_streaming", tracked)
    result = execute(env, row, plan, cancel=lambda: bool(running))
    assert result["state"] == "cancelled" and running[0].poll() is not None
    assert before == file_identity(row["dst"])
    assert not list(env.batch.rglob("encode-*"))


def test_pause_resume_and_command_stop(env):
    row = video(env)
    plan = prepare(env, row)
    requests = iter(["pause", "resume", "cancel"])
    result = execute(env, row, plan, command=lambda: next(requests, ""))
    assert any(event["paused"] for event in env.progress)
    assert result["state"] == "cancelled"


@pytest.mark.parametrize("direct", [True, False])
def test_changed_after_review_is_not_encoded(env, direct):
    row = video(env, direct=direct)
    plan = prepare(env, row)
    path = Path(row["dst"])
    path.write_bytes(b"edited after approval")
    result = execute(env, row, plan)
    assert result["state"] == "failed" and not result["items"][0].get("operation_id")
    assert path.read_bytes() == b"edited after approval"
    with pytest.raises(ValueError):
        prepare(env, row)


def test_changed_after_compression_blocks_rollback(env):
    row = video(env)
    row["compression"] = execute(env, row, prepare(env, row))["items"][0]
    assert row["compression"]["state"] == "verified"
    path = Path(row["dst"])
    path.write_bytes(b"other editor")
    assert not undo(env, row)["ok"] and path.read_bytes() == b"other editor"


def test_direct_intake_reopens_plan_and_rolls_back_without_a_server(env):
    from automation.intake import Pipeline, Store
    target = Path(video(env)["dst"])
    original = target.read_bytes()
    key = uuid4().hex

    def invoke(action, revision=0, **kwargs):
        worker = Pipeline(env.cfg, cancel=lambda: False, log=env.notes.append,
                          notify=env.progress.append, command=lambda: "")
        worker.execute(action, key, revision=revision, backend="local", **kwargs)
        assert not worker.problems, worker.problems
        return Store().load(key)

    found = invoke("direct", inputs=[str(target)])
    plan = invoke("prepare", found["rev"], ids=[found["rows"][0]["id"]])
    assert plan["phase"] == "planned" and target.read_bytes() == original
    outcome = invoke("compress", plan["rev"])
    assert outcome["phase"] == "done"
    assert outcome["rows"][0]["compression"]["state"] == "verified"
    assert target.read_bytes() != original
    rollback = invoke("rollback", outcome["rev"])
    assert rollback["phase"] == "rolled_back" and target.read_bytes() == original


def test_plan_tampering_and_network_paths_are_refused(env):
    row = video(env)
    plan = prepare(env, row)
    plan["options"]["min_save"] = 0
    with pytest.raises(ValueError):
        execute(env, row, plan)
    with pytest.raises(ValueError):
        prepare(env, dict(row, dst="//invalid.test/share/media.mp4"))


@pytest.mark.parametrize("override", [
    {"width": 3840, "height": 2160}, {"pix_fmt": "yuv420p10le"},
    {"color_transfer": "smpte2084"}, {"codec_name": "hevc"},
    {"disposition": {"attached_pic": 1}},
])
def test_unsuitable_streams_are_excluded_before_encoding(env, monkeypatch, override):
    row = video(env)
    stream = dict(codec_type="video", codec_name="h264", width=320, height=180, pix_fmt="yuv420p")
    stream.update(override)
    monkeypatch.setattr(engine.media, "probe_output", lambda *a: (
        0, json.dumps(dict(streams=[stream], format={"format_name": "mov,mp4", "duration": "2"}))))
    plan = prepare(env, row)
    assert plan["state"] == plan["items"][0]["state"] == "skipped"
    assert not list(env.batch.rglob("*.sqlite"))
