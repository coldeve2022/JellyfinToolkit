"""A complete CPU-only intake, rescan simulation, quarantine and recovery in tmp_path."""

from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

import pytest

from automation import intake
from automation.plans import file_identity
from tests.test_intake_library import media as media, sql
from utils.file_ops import OperationJournal
from utils.trash import list_quarantine, restore_quarantined


def _silent_film(ffmpeg, path, dimensions, crf):
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s={dimensions}:r=2",
            "-an",
            "-t",
            "305",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-threads:v",
            "1",
            "-crf",
            str(crf),
            str(path),
        ],
        check=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_scan_replace_compress_wait_for_rescan_then_quarantine_and_restore(
    media, tmp_path, monkeypatch
):
    cfg, src, dst, nfo, _ = media
    assert Path(cfg.jellyfin_db_path) == tmp_path / "fixture.db"
    assert (
        src.parent == dst.parent == nfo.parent == tmp_path
        and intake.batch_root().is_relative_to(tmp_path)
    )
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    monkeypatch.setenv("NVIDIA_VISIBLE_DEVICES", "none")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("Requires a local FFmpeg and ffprobe installation")
    cfg.merge_ffmpeg_path = ffmpeg
    cfg.yj_cli = cfg.yj_catalogue = cfg.jellyfin_server = cfg.jellyfin_api_key = ""
    _silent_film(ffmpeg, src, "160x90", 0)
    _silent_film(ffmpeg, dst, "96x64", 28)
    source, old = file_identity(src), file_identity(dst)
    sql(cfg, "UPDATE BaseItems SET Size=? WHERE Id='A'", old[0])
    users = sql(cfg, "SELECT * FROM UserData ORDER BY UserId")
    key = uuid4().hex

    def step(action, expect_problem=False, **kwargs):
        # Re-open the saved checkpoint for each user command.
        revision = 0 if action == "scan" else intake.Store().load(key)["rev"]
        events = []
        worker = intake.Pipeline(
            cfg, cancel=lambda: False, log=lambda _: None, notify=events.append, command=lambda: ""
        )
        worker.execute(action, key, revision=revision, backend="local", **kwargs)
        assert bool(worker.problems) is expect_problem, worker.problems
        stored = intake.Store().load(key)
        assert worker.batch == stored and not stored.get("inflight")
        if action in {"apply", "compress", "verify"}:
            assert events[-1]["completed"] == events[-1]["total"] == 1
            assert bool(events[-1]["failed"]) is expect_problem
        return stored

    scanned = step("scan", inputs=[str(src)])
    (row,) = scanned["rows"]
    assert row["kind"] == "matched" and row["selected"] and not row["source_registered"], row
    assert row["src_duration"] == row["old_duration"] == 305
    assert row["src_codec"] == row["old_codec"] == "h264"
    applied = step("apply", ids=[row["id"]])
    assert applied["phase"] == "ready" and file_identity(dst)[-1] == source[-1]
    assert "<tag>LTX破解</tag>" in nfo.read_text(encoding="utf-8")
    undo = applied["rows"][0]["library_undo"]
    original = Path(
        next(o["backup_path"] for o in undo["operations"] if o["kind"] == "intake_video")
    )
    assert file_identity(original)[-1] == old[-1]
    prepared = step("prepare")
    assert prepared["phase"] == "planned" and prepared["plan"]["paths"] == [str(dst)]
    assert prepared["plan"]["options"]["encoder"] == "libx264"
    compressed = step("compress")
    item = compressed["rows"][0]["compression"]
    assert compressed["phase"] == "verify" and item["state"] == "verified", item
    assert item["frames"] == 610 and item["input_identity"] == undo["output_identity"]
    assert (
        item["output_identity"] == file_identity(dst) and item["output_size"] * 10 <= source[0] * 9
    )
    assert file_identity(Path(item["backup_path"]))[-1] == source[-1]

    # The compressed file is ready but the fixture DB still reports the pre-encode byte count.
    assert sql(cfg, "SELECT Id,Path,Size FROM BaseItems") == [("A", str(dst), source[0])]
    rejected = step("verify", expect_problem=True)
    bad = rejected["rows"][0]
    assert rejected["phase"] == "verify" and bad["stage"] == "bad"
    assert not bad["verification"]["dbsize"] and "Size" in bad["error"]
    assert not intake.clearance(rejected) and not bad.get("subtitle")
    for action in ("preview", "clean"):
        with pytest.raises(ValueError):
            step(action)
    assert not list_quarantine() and file_identity(src) == source

    # Simulate only Jellyfin's Size refresh in this new throwaway SQLite fixture.
    # This is not a live service scan and does not patch the application code.
    sql(cfg, "UPDATE BaseItems SET Size=? WHERE Id='A' AND Path=?", dst.stat().st_size, str(dst))
    verified = step("verify")
    (final,) = intake.clearance(verified)
    assert verified["phase"] == "subtitles" and final["verification"]["dbsize"]
    assert final["verification"]["dur"] == 305 and final["verification"]["audio"] is False
    assert final["subtitle"]["state"] == "skipped_no_audio"
    preview = step("preview")
    [entry] = preview["cleanup_entries"]
    assert entry["safe"] and entry["path"] == str(src) and file_identity(src) == source
    assert step("load") == preview
    done = step("clean")
    result = done["cleanup_result"]
    assert done["phase"] == "done" and result["deleted_files"] == 1 and not src.exists()
    assert result["quarantined_bytes"] == source[0] and result["freed_bytes"] == 0
    (operation,) = result["operation_ids"]
    journal = OperationJournal()
    entry = journal.get(operation)
    assert entry["kind"] == "quarantine" and entry["state"] == "succeeded"
    assert list_quarantine() == [entry] and file_identity(entry["target"])[-1] == source[-1]
    assert restore_quarantined(operation)[0]
    assert journal.get(operation)["state"] == "rolled_back" and not list_quarantine()
    assert file_identity(src)[-1] == source[-1] and file_identity(dst) == item["output_identity"]
    assert (
        file_identity(original)[-1] == old[-1]
        and file_identity(item["backup_path"])[-1] == source[-1]
    )
    assert sql(cfg, "SELECT * FROM UserData ORDER BY UserId") == users
    assert sql(cfg, "SELECT Id,Path,Size FROM BaseItems") == [("A", str(dst), item["output_size"])]
