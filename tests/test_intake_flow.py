"""End-to-end intake commands against a disposable EF library, with zero servers."""

from pathlib import Path
from uuid import uuid4

import pytest

from automation import intake
from automation import intake_library as lib
from tests.test_intake_library import case as library_case, media as media, sql  # noqa: F401


@pytest.fixture
def setup_flow(request):
    cfg, src, dst, nfo, _ = request.getfixturevalue("library_case")
    sql(cfg, "ALTER TABLE UserData ADD COLUMN PlaybackPositionTicks INTEGER")
    sql(cfg, "ALTER TABLE UserData ADD COLUMN IsFavorite INTEGER")
    sql(cfg, "UPDATE UserData SET PlaybackPositionTicks=12345, IsFavorite=1 WHERE UserId='user1'")
    sql(cfg, "UPDATE UserData SET PlaybackPositionTicks=67890, IsFavorite=0 WHERE UserId='user2'")
    cfg.library_scope_paths = [str(dst)]
    cfg.library_scope_confirmed = True
    cfg.jellyfin_user_id = "user1"
    return cfg, src, dst, nfo, uuid4().hex


def run(cfg, key, action, rev=0, *, expect_problem=False, **options):
    """Every step is a fresh worker. Only the durable batch state can cross calls."""
    notifications = []
    messages = []
    worker = intake.Pipeline(
        cfg,
        cancel=lambda: False,
        log=messages.append,
        notify=notifications.append,
        command=lambda: None,
    )
    worker.execute(action, key, revision=rev, **options)
    assert bool(worker.problems) == expect_problem, worker.problems
    stored = intake.Store().load(key)
    assert worker.batch == stored
    if action in ("apply", "verify", "rollback"):
        assert notifications[-1]["completed"] == notifications[-1]["total"]
        assert bool(notifications[-1]["failed"]) == expect_problem
        assert not stored.get("inflight")
    return stored


def captions():
    def tc(t):
        return f"00:{t // 60:02}:{t % 60:02},000"

    return "".join(
        f"{i + 1}\n{tc(i * 5)} --> {tc(i * 5 + 4)}\n这是第{i + 1}行中文字幕。\n\n"
        for i in range(61)
    )


@pytest.mark.parametrize("audio", [True, False])
def test_reopen_review_apply_inspect_finish_and_restore(setup_flow, audio):
    cfg, src, dst, nfo, key = setup_flow
    original = dst.read_bytes(), nfo.read_bytes()
    user_data = sql(cfg, "SELECT * FROM UserData ORDER BY UserId")
    assert {r[3] for r in user_data} == {12345, 67890}
    if audio:
        subtitle = dst.with_suffix(".zh.srt")
        subtitle.write_text(captions(), encoding="utf8")
        subtitle_bytes = subtitle.read_bytes()
    else:
        lib._probe(cfg, src).audio_codec = ""
    ignored = src.with_name("OTHER-204.mp4")
    ignored.write_bytes(b"o" * 15000)
    scan = run(cfg, key, "scan", inputs=[str(src), str(ignored)])
    row, not_selected = scan["rows"]
    assert scan["phase"] == "paired" and row["eligible"] and not not_selected["eligible"]
    assert not not_selected["selected"]
    assert intake.Store().recent()[0][0] == key
    reviewed = run(cfg, key, "load")
    assert reviewed == scan
    assert original == (dst.read_bytes(), nfo.read_bytes())
    applied = run(cfg, key, "apply", reviewed["rev"], ids=[row["id"]])
    assert applied["phase"] == "ready" and applied["rows"][1]["stage"] == "ignored"
    assert Path(applied["rows"][0]["library_undo"]["db_backup"]).is_file()
    assert src.read_bytes() == dst.read_bytes()
    assert sql(cfg, "SELECT Id,Path,Size,Tags FROM BaseItems") == [
        ("A", str(dst), 18000, "old|LTX破解")
    ]
    assert sql(cfg, "SELECT * FROM UserData ORDER BY UserId") == user_data
    assert sql(cfg, "SELECT COUNT(*) FROM MediaStreamInfos") == [(0,)]
    assert "<tag>LTX破解</tag>" in nfo.read_text(encoding="utf8")
    verified = run(cfg, key, "verify", applied["rev"])
    result = verified["rows"][0]
    assert verified["phase"] == "subtitles" and result["stage"] == "verified"
    assert result["verification"]["audio"] is audio
    assert result["verification"]["tag"] and result["verification"]["dbsize"]
    if audio:
        assert result["subtitle"]["state"] == "skipped_existing", result["subtitle"]
        assert result["subtitle"]["cue_count"] == 61
        assert Path(result["subtitle"]["path"]) == subtitle
    else:
        assert result["subtitle"]["state"] == "skipped_no_audio"
    assert intake.clearance(verified) == []
    done = run(cfg, key, "finish", verified["rev"])
    assert done["phase"] == "done"
    assert run(cfg, key, "load") == done
    assert intake.summary(done)["成片通过"] == 1
    report = intake.report(done)
    assert all(s not in report for s in (str(dst), str(src), cfg.jellyfin_db_path, "user1"))
    restored = run(cfg, key, "rollback", done["rev"])
    assert restored["phase"] == "rolled_back" and restored["rows"][0]["stage"] == "rolled_back"
    assert sql(cfg, "SELECT Id,Path,Size,Tags FROM BaseItems") == [("A", str(dst), 5000, "old")]
    assert sql(cfg, "SELECT * FROM UserData ORDER BY UserId") == user_data
    assert sql(cfg, "SELECT * FROM MediaStreamInfos") == [("A", "h264", b"\xff\x00")]
    assert original == (dst.read_bytes(), nfo.read_bytes())
    assert src.read_bytes() == b"a" * 18000 and ignored.read_bytes() == b"o" * 15000
    if audio:
        assert subtitle.read_bytes() == subtitle_bytes


def test_stale_revision_context_and_selection_block_before_any_write(setup_flow):
    cfg, src, dst, nfo, key = setup_flow
    batch = run(cfg, key, "scan", inputs=[str(src)])
    ids = [batch["rows"][0]["id"]]
    before = dst.read_bytes(), nfo.read_bytes()
    with pytest.raises(ValueError, match="批次已变化"):
        run(cfg, key, "apply", batch["rev"] - 1, ids=ids)
    cfg.jellyfin_user_id = "user2"
    with pytest.raises(ValueError, match="观看用户"):
        run(cfg, key, "apply", batch["rev"], ids=ids)
    cfg.jellyfin_user_id = "user1"
    with pytest.raises(ValueError, match="勾选"):
        run(cfg, key, "apply", batch["rev"], ids=["unknown"])
    assert intake.Store().load(key) == batch
    assert not (intake.batch_root() / key).exists()
    assert before == (dst.read_bytes(), nfo.read_bytes())


def test_post_scan_file_and_later_playback_conflicts_are_persistent(setup_flow):
    cfg, src, dst, nfo, key = setup_flow
    reviewed = run(cfg, key, "scan", inputs=[str(src)])
    src.write_bytes(b"x" * 18000)
    failed = run(
        cfg, key, "apply", reviewed["rev"], ids=[reviewed["rows"][0]["id"]], expect_problem=True
    )
    assert failed["phase"] == "attention" and failed["rows"][0]["stage"] == "failed"
    assert dst.read_bytes() == b"b" * 5000 and sql(cfg, "SELECT Size FROM BaseItems") == [(5000,)]
    assert run(cfg, key, "load") == failed
    key = uuid4().hex
    reviewed = run(cfg, key, "scan", inputs=[str(src)])
    applied = run(cfg, key, "apply", reviewed["rev"], ids=[reviewed["rows"][0]["id"]])
    new = dst.read_bytes(), nfo.read_bytes()
    sql(cfg, "UPDATE UserData SET PlaybackPositionTicks=998877 WHERE UserId='user2'")
    failed = run(cfg, key, "verify", applied["rev"], expect_problem=True)
    assert failed["rows"][0]["stage"] == "bad" and "UserData" in failed["rows"][0]["error"]
    assert not failed["rows"][0].get("subtitle")
    rejected = run(cfg, key, "rollback", failed["rev"], expect_problem=True)
    assert rejected["phase"] == "attention" and "UserData" in rejected["rows"][0]["error"]
    assert new == (dst.read_bytes(), nfo.read_bytes())
    assert sql(cfg, "SELECT PlaybackPositionTicks FROM UserData WHERE UserId='user2'") == [
        (998877,)
    ]


def test_explicit_choice_and_tag_only_in_same_batch(setup_flow):
    cfg, src, dst, nfo, key = setup_flow
    additional = dst.with_name("UNIT-0012-different.mp4")
    additional.write_bytes(b"u" * 9000)
    tagged = dst.with_name("WEST-554.mp4")
    tagged.write_bytes(b"t" * 13000)
    cfg.library_scope_paths = [str(dst.parent)]
    for item, path in (("B", additional), ("C", tagged)):
        sql(
            cfg,
            "INSERT INTO BaseItems VALUES(?,?,?,NULL,NULL,'Movie',NULL)",
            item,
            str(path),
            path.stat().st_size,
        )
    scan = run(cfg, key, "scan", inputs=[str(src), str(tagged)])
    ambiguous, only_tag = scan["rows"]
    assert ambiguous["kind"] == "suspected" and not ambiguous["eligible"]
    assert only_tag["kind"] == "unmatched" and only_tag["eligible"]
    ids = [ambiguous["id"], only_tag["id"]]
    with pytest.raises(ValueError, match="勾选"):
        run(cfg, key, "apply", scan["rev"], ids=ids)
    index = next(i for i, c in enumerate(ambiguous["candidates"]) if c["item_id"] == "A")
    chosen = run(cfg, key, "choose", scan["rev"], ids=ids[:1], index=index)
    assert chosen["rows"][0]["item_id"] == "A" and chosen["rows"][0]["eligible"]
    applied = run(cfg, key, "apply", chosen["rev"], ids=ids)
    assert len({row["library_undo"]["db_backup"] for row in applied["rows"]}) == 1
    assert sql(cfg, "SELECT Id,Size,Genres FROM BaseItems ORDER BY Id") == [
        ("A", 18000, "LTX破解"),
        ("B", 9000, None),
        ("C", 13000, "LTX破解"),
    ]
    verified = run(cfg, key, "verify", applied["rev"])
    assert intake.summary(verified)["成片通过"] == 2
    assert not intake.clearance(verified)
    restored = run(cfg, key, "rollback", verified["rev"])
    assert all(r["stage"] == "rolled_back" for r in restored["rows"])
    assert sql(cfg, "SELECT Id,Size,Genres FROM BaseItems ORDER BY Id") == [
        ("A", 5000, None),
        ("B", 9000, None),
        ("C", 13000, None),
    ]
    assert additional.read_bytes() == b"u" * 9000 and tagged.read_bytes() == b"t" * 13000


def test_ffmpeg_real_mp4s_full_roundtrip_without_audio(request):
    import os
    import subprocess
    from utils.tools import resolve_tool

    cfg, src, dst, nfo, _ = request.getfixturevalue("media")
    ff = resolve_tool("ffmpeg")
    if not ff or not resolve_tool("ffprobe"):
        pytest.skip("Needs pre-existing FFmpeg and ffprobe")
    key = uuid4().hex
    for path, w in ((src, 96), (dst, 64)):
        subprocess.run(
            [
                ff,
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "yuv420p",
                "-video_size",
                f"{w}x64",
                "-framerate",
                "1",
                "-i",
                "pipe:0",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                str(path),
            ],
            check=True,
            timeout=30,
            input=os.urandom(w * 64 * 3 // 2 * 305),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    original = dst.read_bytes()
    sql(cfg, "UPDATE BaseItems SET Size=?", len(original))
    scan = run(cfg, key, "scan", inputs=[str(src)])
    assert scan["rows"][0]["eligible"], scan
    applied = run(cfg, key, "apply", scan["rev"], ids=[scan["rows"][0]["id"]])
    verified = run(cfg, key, "verify", applied["rev"])
    row = verified["rows"][0]
    assert row["verification"]["ok"] and row["verification"]["dur"] == 305
    assert row["subtitle"]["state"] == "skipped_no_audio"
    assert dst.read_bytes() == src.read_bytes()
    finished = run(cfg, key, "finish", verified["rev"])
    persisted = run(cfg, key, "load")
    assert finished == persisted
    restored = run(cfg, key, "rollback", persisted["rev"])
    assert restored["phase"] == "rolled_back"
    assert dst.read_bytes() == original
