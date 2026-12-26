"""Read/write boundary regressions using only synthetic files and SQLite."""

from contextlib import closing
from types import SimpleNamespace
import sqlite3

import pytest


def test_latest_backup_excludes_sqlite_side_files_and_directories(tmp_path):
    from utils.db_transfer import latest_backup

    expected = tmp_path / "jellyfin.db.backup_20260101"
    expected.touch()
    for suffix in ("-wal", "-shm", "-journal"):
        expected.with_name(expected.name + suffix).touch()
    (tmp_path / "jellyfin.db.backup_20270101").mkdir()
    assert latest_backup(tmp_path) == expected


def test_nfo_preview_only_targets_sidecars_and_skips_backup_directories(tmp_path):
    from utils.nfo import preview_nfo_fixes

    for name in ("movie.ts.mp4", "movie.ts.log", "movie.ts.nfo", "movie.ts-poster.jpg"):
        (tmp_path / name).write_bytes(b"fixture")
    for name in ("_Merged_Originals", "Quarantine", "MEDIA-BACKUPS"):
        backup = tmp_path / name
        backup.mkdir()
        (backup / "backup.ts.nfo").touch()
    assert {row["source"] for row in preview_nfo_fixes([tmp_path])} == {
        str(tmp_path / "movie.ts.nfo"),
        str(tmp_path / "movie.ts-poster.jpg"),
    }


def test_nfo_preview_does_not_silently_report_missing_directory_as_empty(tmp_path):
    from utils.nfo import preview_nfo_fixes

    with pytest.raises(OSError):
        preview_nfo_fixes([tmp_path / "gone"])


def test_tag_write_never_picks_an_ambiguous_video_by_row_order(tmp_path):
    from utils.censor_tags import update_jellyfin_db_tags

    db = tmp_path / "library.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            CREATE TABLE BaseItems (Id TEXT PRIMARY KEY, Path TEXT, Genres TEXT, Tags TEXT);
            INSERT INTO BaseItems VALUES ('1','/movie.mp4','genre','tag');
            INSERT INTO BaseItems VALUES ('2','/Movie.mp4','genre','tag');
        """)
        ok, _ = update_jellyfin_db_tags(db, "/movie.mp4", backup=False)
        assert not ok
        assert conn.execute("SELECT DISTINCT Tags FROM BaseItems").fetchall() == [("tag",)]


def test_upgrade_retries_failed_backup_before_next_update(tmp_path, monkeypatch):
    from utils.media_upgrade import MediaUpgradeService

    db = tmp_path / "library.db"
    db.touch()
    service = MediaUpgradeService(SimpleNamespace(jellyfin_db_path=str(db)), tmp_path / "up")
    backups = []

    def update(_db, _path, *, backup, log):
        backups.append(backup)
        return len(backups) > 1, "simulated result"

    monkeypatch.setattr("utils.censor_tags.update_jellyfin_db_tags", update)
    for i in range(3):
        row = {"target": str(tmp_path / f"{i}.mp4")}
        row["tag_sync"] = service._tag_sync_plan(row)
        service._apply_tag_sync(row)
    assert backups == [True, True, False]


def test_api_configuration_never_falls_back_to_local_tag_update(tmp_path):
    from utils.media_upgrade import MediaUpgradeService

    db = tmp_path / "old-server.db"
    db.touch()
    cfg = SimpleNamespace(jellyfin_db_path=str(db), library_source="api")
    service = MediaUpgradeService(cfg, tmp_path / "up")
    assert service._tag_sync_plan({"target": str(tmp_path / "movie.mp4")}) is None


def test_strict_subtitle_check_distinguishes_permissions_from_missing_directory(
    tmp_path, monkeypatch
):
    from utils import subtitle_clean

    video = tmp_path / "movie.mp4"
    video.touch()
    assert (
        subtitle_clean.find_subtitles(video, index=subtitle_clean.SubtitleIndex(strict=True)) == []
    )

    def denied(_):
        raise PermissionError("denied")

    with monkeypatch.context() as patch:
        patch.setattr(subtitle_clean.os, "scandir", denied)
        with pytest.raises(PermissionError):
            subtitle_clean.find_subtitles(video, index=subtitle_clean.SubtitleIndex(strict=True))


def test_unavailable_probe_is_not_reported_as_a_damaged_movie(tmp_path):
    from automation.orchestrator import repair_report
    from utils.video_health import analyze_video

    video = tmp_path / "movie.mp4"
    video.touch()
    assert analyze_video(video, ffprobe="")["probe_failed"]
    probe = tmp_path / "nonexistent-ffprobe"
    report = repair_report([str(video)], ffprobe=str(probe))
    assert report["probe_failed"] == [str(video)]
    assert not report["corrupted"] and not report["incompatible"]


@pytest.mark.parametrize("output", ["", "{}", '{"streams":[{"codec_type":"audio"}]}'])
def test_absent_video_information_is_not_a_healthy_mp4(tmp_path, monkeypatch, output):
    from utils import video_health

    video = tmp_path / "movie.mp4"
    video.touch()
    monkeypatch.setattr(
        video_health.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=output, stderr=""),
    )
    assert video_health.analyze_video(video, ffprobe="probe")["probe_failed"]


def test_capability_check_stops_before_next_path(tmp_path):
    from utils.library_source import CollectionCancelled, capabilities

    rows = [SimpleNamespace(path=str(tmp_path / f"item{i}.mp4")) for i in range(12)]
    calls = []

    def stop():
        calls.append(True)
        return len(calls) >= 2

    with pytest.raises(CollectionCancelled):
        capabilities({}, rows, should_stop=stop)
    assert len(calls) == 2
