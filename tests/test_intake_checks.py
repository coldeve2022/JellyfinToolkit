"""Synthetic local inputs only. No library, server, user files or GPU."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from automation import intake_checks as checks
from automation._subtitle_inventory import Stale, checked_video
from config import ToolkitConfig
from utils import library_source


@pytest.fixture
def cfg(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("a local inspection must not access a media library")

    monkeypatch.setattr(library_source, "collect", forbidden)
    monkeypatch.setattr(library_source, "resolve", forbidden)
    return ToolkitConfig(library_source="api", jellyfin_server="", jellyfin_db_path="",
                         min_video_size_mb=2000, exclude_path_keywords=["omit-this-folder"])


def _snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes())
            for p in root.rglob("*") if p.is_file()}


def _scan(cfg, *inputs, subs=False, progress=None):
    sink = progress if progress is not None else []
    result = checks.scan(cfg, inputs, subtitles=subs, cancel=lambda: False,
                         log=lambda _: None, notify=sink.append)
    assert len({r["id"] for r in result}) == len(result)
    for row in result:
        assert row["src"] == row["dst"]
        assert row["eligible"] is False and row["selected"] is False
        assert not {"verification", "library_undo", "compression"} & row.keys()
        assert row["kind"] == ("inventory" if subs else "filecheck")
        assert bool(row.get("error")) == (row["stage"] == "bad")
        if subs:
            assert row["subtitle"]["can_review"] is False
        else:
            assert "subtitle" not in row
        with pytest.raises(Stale):
            checked_video(cfg, row, lambda: False)
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    return result


@pytest.fixture
def synthetic(tmp_path, cfg):
    ff = shutil.which("ffmpeg")
    if not ff or not shutil.which("ffprobe"):
        pytest.skip("Requires local ffmpeg and ffprobe")
    cfg.merge_ffmpeg_path = ff

    def make(name, *, audio=True, embedded=False):
        output = tmp_path / name
        inputs = []
        if audio:
            inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        if embedded:
            text = tmp_path / "track.srt"
            text.write_text("1\n00:00:00,100 --> 00:00:01,100\nHello there\n", encoding="utf-8")
            inputs += ["-i", str(text), "-c:s", "srt", "-metadata:s:s:0", "language=eng"]
        subprocess.run([
            ff, "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=128x72:r=10",
            *inputs, "-t", "1.5", "-c:v", "libx264", "-threads:v", "1", "-pix_fmt", "yuv420p",
            "-c:a", "aac", str(output),
        ], check=True, capture_output=True, timeout=30,
           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return output

    return make


def test_real_short_file_has_its_own_status_and_progress(cfg, synthetic, tmp_path):
    path = synthetic("短片.mp4")
    invalid = tmp_path / "bad.mp4"
    invalid.write_bytes(b"not a movie")
    before = _snapshot(tmp_path)
    progress = []
    rows = _scan(cfg, path, path, invalid, tmp_path, progress=progress)
    assert len(rows) == 2 and rows[0]["stage"] == "checked"
    assert rows[0]["src_size"] == path.stat().st_size
    assert rows[0]["duration"] == pytest.approx(1.5, abs=.1)
    assert (rows[0]["codec"], rows[0]["width"], rows[0]["height"]) == ("h264", 128, 72)
    assert rows[0]["nonzero_ratio"] > .02 and rows[1]["stage"] == "bad"
    assert progress[0]["current"] == 1 and progress[-1]["progress"] == 100
    assert progress[-1]["success"] == progress[-1]["failed"] == 1
    assert _snapshot(tmp_path) == before


def test_real_inventory_keeps_english_chinese_and_embedded_evidence(cfg, synthetic, tmp_path):
    base = synthetic("series.mp4")
    second = synthetic("series.2.mp4")
    embedded = synthetic("episode.mkv", embedded=True)
    silent = synthetic("no-audio.mp4", audio=False)
    subs = tmp_path / "Subs"
    subs.mkdir()
    zh = subs / "SERIES.2.zh-Hans.sRt"
    zh.write_text("1\n00:00:00,100 --> 00:00:01,400\n你好，今天去看电影。\n", encoding="utf-8-sig")
    (tmp_path / "series.2.en.vtt").write_text("WEBVTT\n\n00:00.100 --> 00:01.400\nHello there\n")
    before = _snapshot(tmp_path)
    rows = _scan(cfg, base, second, embedded, silent, subs=True)
    assert all(r["stage"] == "checked" for r in rows)
    missing, existing, internal, no_audio = [r["subtitle"] for r in rows]
    assert missing["state"] == "missing" and not missing["tracks"]
    assert existing["state"] == "skipped_existing" and existing["path"] == str(zh)
    assert existing["languages"] == ["en", "zh"] and existing["track_count"] == 2
    assert existing["cue_count"] == 1 and existing["last_ms"] == 1400
    assert "电影" in existing["preview"]
    assert internal["state"] == "review" and internal["embedded_tracks"][0]["language"] == "eng"
    assert no_audio["state"] == "skipped_no_audio"
    assert _snapshot(tmp_path) == before


@pytest.fixture
def metadata(monkeypatch):
    def inspect(*_):
        return dict(duration=1.5, width=128, height=72, codec="h264",
                    audio=True, audio_count=1, embedded_tracks=[])
    monkeypatch.setattr(checks, "_probe", inspect)
    return inspect


def test_filters_work_products_exclusions_and_duplicate_selections(cfg, tmp_path, metadata):
    wanted = tmp_path / "movie.mp4"
    wanted.write_bytes(b"A" * 2048)
    for name in [
        "film.part.mp4", "trailer.mp4", "theme_video.mp4", "film.partial.mkv",
        "temp_repair_123.mp4", "film.tmp.mp4", "film.bt.xltd.mp4", "pending.mp4", "busy.mp4",
        "_merged_originals/a.mp4", ".vsm-work/b.mp4", ".toolkit-infer-temp/c.mp4",
        "quarantine/d.mp4", "omit-this-folder/e.mp4", "extras/f.mp4",
    ]:
        p = tmp_path / name
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(b"x" * 2048)
    (tmp_path / "pending.mp4.aria2").touch()
    (tmp_path / "busy.mp4.qkdownloading").touch()
    linked = tmp_path / "linked.mp4"
    linked.write_bytes(b"l" * 2048)
    os.link(linked, tmp_path / "other-link.mp4")
    rows = _scan(cfg, tmp_path, wanted, tmp_path / "film.tmp.mp4", "//invalid.test/movie.mp4")
    assert [row["src"] for row in rows] == [str(wanted)]


def test_single_zero_region_in_small_file_is_detected(cfg, tmp_path, metadata):
    data = bytearray(b"A" * 12000)
    data[4320:5320] = bytes(1000)
    path = tmp_path / "hole.mp4"
    path.write_bytes(data)
    row, = _scan(cfg, path, subs=True)
    assert row["stage"] == "bad" and "六点" in row["error"]
    assert row["subtitle"]["state"] == "review"


def test_change_during_probe_prevents_missing_classification(cfg, monkeypatch, tmp_path, metadata):
    path = tmp_path / "changed.mp4"
    path.write_bytes(b"A" * 2048)

    def change(*args):
        path.write_bytes(b"A" * 4096)
        return metadata(*args)

    monkeypatch.setattr(checks, "_probe", change)
    row, = _scan(cfg, path, subs=True)
    assert row["stage"] == "bad" and row["subtitle"]["state"] == "review"


@pytest.mark.parametrize("case", ["bad_srt", "duplicate_stem", "unreadable_directory", "bad_link"])
def test_uncertain_subtitles_never_mean_missing(cfg, tmp_path, metadata, case, monkeypatch):
    media = tmp_path / "example.mp4"
    media.write_bytes(b"A" * 1024)
    if case == "duplicate_stem":
        media.with_suffix(".mkv").touch()
    elif case == "unreadable_directory":
        def denied(self, path):
            raise PermissionError("read denied")
        monkeypatch.setattr(checks.DirectoryIndex, "sidecars", denied)
    else:
        track = media.with_suffix(".srt")
        track.write_bytes(b"\xff\xff")
        if case == "bad_link":
            os.link(track, tmp_path / "other.srt")
    row, = _scan(cfg, media, subs=True)
    assert row["subtitle"]["state"] == "review"
    if case in ("duplicate_stem", "unreadable_directory", "bad_link"):
        assert row["stage"] == "bad"
    if case == "bad_link":
        assert row["subtitle"]["tracks"][0]["path"] == str(track)


def test_directory_change_during_batch_refreshes_later_entries(cfg, tmp_path, monkeypatch, metadata):
    first = tmp_path / "one.mp4"
    second = tmp_path / "two.mp4"
    for path in (first, second):
        path.write_bytes(b"a" * 2000)

    def probe(tool, path, cancel):
        if path == second:
            second.with_suffix(".srt").write_text(
                "1\n00:00:00,100 --> 00:00:01,400\n你好，今天去看电影。\n", encoding="utf-8")
            stamp = tmp_path.stat().st_mtime_ns + 2_000_000_000
            os.utime(tmp_path, ns=(stamp, stamp))
        return metadata()

    monkeypatch.setattr(checks, "_probe", probe)
    results = _scan(cfg, first, second, subs=True)
    assert [r["subtitle"]["state"] for r in results] == ["missing", "skipped_existing"]


@pytest.mark.parametrize("codec", ["unknown", ""])
def test_unknown_audio_codec_does_not_produce_work(cfg, tmp_path, monkeypatch, codec):
    path = tmp_path / "unknown.mp4"
    path.write_bytes(b"a" * 2000)
    monkeypatch.setattr(checks.tools, "resolve_tool", lambda *a, **kw: str(path))

    def response(command, *_):
        assert command[command.index("-protocol_whitelist") + 1] == "file"
        return 0, json.dumps(dict(streams=[
            dict(codec_type="video", codec_name="h264", width=100, height=100, duration=1),
            dict(codec_type="audio", codec_name=codec),
        ]))

    monkeypatch.setattr(checks, "probe_output", response)
    row, = _scan(cfg, path, subs=True)
    assert row["stage"] == "bad" and row["subtitle"]["state"] == "review"


def test_existing_but_unavailable_probe_does_not_create_work(cfg, tmp_path, monkeypatch):
    path = tmp_path / "video.mp4"
    path.write_bytes(b"fake")
    monkeypatch.setattr(checks.tools, "resolve_tool", lambda *args, **kwargs: None)
    row, = _scan(cfg, path, subs=True)
    assert row["stage"] == "bad" and "ffprobe" in row["error"]
    assert row["subtitle"]["state"] != "missing"


def test_cancel_between_probe_and_sampling_never_delivers_success(cfg, tmp_path, metadata):
    path = tmp_path / "movie.mp4"
    path.write_bytes(b"a" * 2000)
    events = []
    with pytest.raises(InterruptedError):
        checks.scan(cfg, [path], subtitles=True, cancel=lambda: len(events) >= 2,
                    log=lambda _: None, notify=events.append)
    assert events and all(evt["completed"] == 0 for evt in events)
