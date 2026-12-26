"""Synthetic EF and local video fixtures. Never locate a live server or data directory."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from automation import intake_library as lib
from config import ToolkitConfig
from utils.tools import resolve_tool


OP = dict(cancel=lambda: False, log=lambda _: None)


def scan(cfg, p):
    return lib.scan(cfg, [str(p)], progress=lambda _: None, **OP)[0]


@pytest.fixture
def media(tmp_path, monkeypatch):
    db = tmp_path / "fixture.db"
    src = tmp_path / "www.98t.la@[LTX]UNIT-012_restored.mp4"
    dst = tmp_path / "UNIT-12.mp4"
    nfo = dst.with_suffix(".nfo")
    src.write_bytes(b"a" * 18000)
    dst.write_bytes(b"b" * 5000)
    nfo.write_bytes(b"\xef\xbb\xbf<movie>\r\n  <title>test</title>\r\n</movie>")
    with closing(sqlite3.connect(db)) as con, con:
        con.executescript("""
        CREATE TABLE BaseItems(Id TEXT PRIMARY KEY,Path TEXT,Size INTEGER,Tags TEXT,Genres TEXT,Type TEXT,DateModified TEXT);
        CREATE TABLE ItemValues(ItemValueId TEXT,Type INTEGER,Value TEXT);
        CREATE TABLE ItemValuesMap(ItemValueId TEXT,ItemId TEXT);
        CREATE TABLE MediaStreamInfos(ItemId TEXT, Codec TEXT, Extra BLOB);
        CREATE TABLE UserData(ItemId TEXT, UserId TEXT, Rating REAL);
        INSERT INTO ItemValues VALUES('tag',2,'LTX破解'),('genre',4,'LTX破解');
        INSERT INTO ItemValuesMap VALUES('other','A');
        INSERT INTO MediaStreamInfos VALUES('A','h264',x'FF00');
        INSERT INTO UserData VALUES('A','user1',4),('A','user2',3);
        """)
        con.execute(
            "INSERT INTO BaseItems VALUES ('A',?,5000,'old',NULL,'Movie','initial')", (str(dst),)
        )
    cfg = ToolkitConfig(library_source="db", jellyfin_db_path=str(db), min_video_size_mb=0)
    monkeypatch.setattr(lib.db, "stopped", lambda: None)
    return cfg, src, dst, nfo, tmp_path / "batch"


@pytest.fixture
def case(media, monkeypatch):
    info = SimpleNamespace(
        duration=305.0, video_codec="h264", audio_codec="aac", width=320, height=200
    )
    monkeypatch.setattr(lib, "_probe", lambda *_: info)
    return media


def sql(cfg, statement, *args):
    with closing(sqlite3.connect(cfg.jellyfin_db_path)) as con, con:
        return list(con.execute(statement, args))


def test_apply_verify_and_targeted_rollback(case):
    cfg, src, dst, nfo, batch = case
    text = nfo.read_bytes()
    row = scan(cfg, src)
    assert row["kind"] == "matched", row
    assert row["src_size"] == 18000 and row["old_size"] == 5000
    out = lib.apply_item(cfg, row, batch, **OP)
    out = json.loads(json.dumps(out))
    assert out["library_undo"]["operations"][0]["kind"] == "intake_video"
    assert src.read_bytes() == dst.read_bytes() == b"a" * 18000
    assert "<genre>LTX破解</genre>" in nfo.read_text(encoding="utf8")
    assert sql(cfg, "SELECT Size,Tags,Genres FROM BaseItems") == [(18000, "old|LTX破解", "LTX破解")]
    assert len(sql(cfg, "SELECT * FROM ItemValuesMap")) == 3
    assert sql(cfg, "SELECT * FROM MediaStreamInfos") == []
    assert lib.verify_item(cfg, out, **OP)["ok"]
    sql(cfg, "INSERT INTO UserData VALUES('B','user1',2)")
    lib.rollback_item(cfg, out, batch, **OP)
    assert dst.read_bytes() == b"b" * 5000 and nfo.read_bytes() == text
    assert src.read_bytes() == b"a" * 18000
    assert sql(cfg, "SELECT * FROM MediaStreamInfos") == [("A", "h264", b"\xff\x00")]
    assert sql(cfg, "SELECT * FROM ItemValuesMap") == [("other", "A")]
    assert sql(cfg, "SELECT Size,Tags,Genres,DateModified FROM BaseItems") == [
        (5000, "old", None, "initial")
    ]
    assert len(sql(cfg, "SELECT * FROM UserData")) == 3


def test_unmatched_requires_registered_path_and_never_clears_streams(case):
    cfg, src, dst, nfo, batch = case
    other = src.with_name("XAAA-99.mp4")
    other.write_bytes(b"c" * 14000)
    assert not scan(cfg, other)["eligible"]
    row = scan(cfg, dst)
    assert row["kind"] == "unmatched"
    out = lib.apply_item(cfg, row, batch, **OP)
    assert lib.verify_item(cfg, out, **OP)["ok"]
    assert len(sql(cfg, "SELECT * FROM MediaStreamInfos")) == 1
    assert scan(cfg, dst)["kind"] == "same"
    lib.rollback_item(cfg, out, batch, **OP)
    assert sql(cfg, "SELECT Tags FROM BaseItems") == [("old",)]


def test_multi_candidate_explicit_and_stale_inputs(case):
    cfg, src, dst, nfo, batch = case
    other = src.with_name("UNIT-0012-new.mp4")
    other.write_bytes(b"x" * 9000)
    sql(cfg, "INSERT INTO BaseItems VALUES('B',?,9000,NULL,NULL,'Movie',NULL)", str(other))
    row = scan(cfg, src)
    assert row["kind"] == "suspected" and not row["eligible"]
    idx = next(i for i, c in enumerate(row["candidates"]) if c["item_id"] == "A")
    choice = lib.choose_candidate(cfg, row, idx, **OP)
    assert choice["eligible"] and choice["dst"] == str(dst)
    nfo.write_text("<movie><title>changed</title></movie>", encoding="utf8")
    with pytest.raises(ValueError):
        lib.apply_item(cfg, choice, batch, **OP)
    assert dst.read_bytes() == b"b" * 5000


def test_out_of_scope_source_registration_prevents_cleanup(case):
    cfg, src, dst, nfo, batch = case
    cfg.library_scope_paths = [str(dst)]
    row = scan(cfg, src)
    assert row["source_registered"] is False
    out = lib.apply_item(cfg, row, batch, **OP)
    sql(cfg, "INSERT INTO BaseItems VALUES('B',?,18000,NULL,NULL,'Movie',NULL)", str(src))
    verification = lib.verify_item(cfg, out, **OP)
    assert not verification["ok"] and verification["source_registered"] is True
    lib.rollback_item(cfg, out, batch, **OP)
    registered = scan(cfg, src)
    assert registered["eligible"] and registered["source_registered"] is True
    assert not registered["selected"]
    assert registered["item_id"] == "A"


def test_two_external_downloads_reopen_service_and_reverse_independently(case, monkeypatch):
    cfg, src, dst, nfo, batch = case
    library = src.parent / "library"
    library.mkdir()
    downloads = src.parent / "downloads"
    downloads.mkdir()
    cfg.library_scope_paths = [str(library)]
    cfg.library_scope_confirmed = True
    files = []
    for i, (code, item) in enumerate([("UNIT-12", "A"), ("UNIT-13", "B")]):
        folder = library / code
        folder.mkdir()
        old = folder / (code + ".mp4")
        side = folder / "movie.nfo"
        new = downloads / (code + "_[LTX].mp4")
        new.write_bytes(bytes([65 + i]) * 16000)
        old.write_bytes(bytes([70 + i]) * 5000)
        side.write_text(f"<movie><title>{item}</title></movie>", encoding="utf8")
        files.append((old, side, new, old.read_bytes(), side.read_bytes()))
        if item == "A":
            sql(cfg, "UPDATE BaseItems SET Path=? WHERE Id='A'", str(old))
        else:
            sql(cfg, "INSERT INTO BaseItems VALUES('B',?,5000,NULL,NULL,'Movie',NULL)", str(old))
    rows = lib.scan(cfg, [str(downloads)], progress=lambda _: None, **OP)
    assert len(rows) == 2 and all(r["eligible"] for r in rows)

    def running():
        raise RuntimeError("Jellyfin 正在运行")

    with monkeypatch.context() as m:
        m.setattr(lib.db, "stopped", running)
        with pytest.raises(RuntimeError, match="正在运行"):
            lib.apply_item(cfg, rows[0], batch, **OP)
    applied = [lib.apply_item(cfg, r, batch, **OP) for r in rows]
    assert len({r["library_undo"]["db_backup_sha256"] for r in applied}) == 1
    with monkeypatch.context() as m:
        m.setattr(lib.db, "stopped", running)
        with closing(sqlite3.connect(cfg.jellyfin_db_path)) as reader:
            reader.execute("BEGIN")
            assert (
                reader.execute("SELECT COUNT(*) FROM BaseItems WHERE Size=16000").fetchone()[0] == 2
            )
            assert all(lib.verify_item(cfg, r, **OP)["ok"] for r in applied)
            with pytest.raises(RuntimeError, match="正在运行"):
                lib.rollback_item(cfg, applied[1], batch, **OP)
    lib.rollback_item(cfg, applied[1], batch, **OP)
    assert lib.verify_item(cfg, applied[0], **OP)["ok"]
    assert sql(cfg, "SELECT Size FROM BaseItems ORDER BY Id") == [(16000,), (5000,)]
    lib.rollback_item(cfg, applied[0], batch, **OP)
    for old, side, new, video, xml in files:
        assert old.read_bytes() == video and side.read_bytes() == xml
        assert new.stat().st_size == 16000


def test_shared_movie_nfo_refuses_to_guess_owner(case):
    cfg, src, dst, nfo, batch = case
    dst.with_name("movie.nfo").write_text("<movie><title>shared</title></movie>", encoding="utf8")
    row = scan(cfg, src)
    assert not row["eligible"] and "归属不明确" in row["reason"]


@pytest.mark.parametrize("change", ["nfo", "file", "backup", "user", "path", "id", "size"])
def test_drift_never_overwritten(case, change):
    cfg, src, dst, nfo, batch = case
    out = lib.apply_item(cfg, scan(cfg, src), batch, **OP)
    if change == "nfo":
        nfo.write_bytes(b"<movie><title>new change</title></movie>")
    elif change == "file":
        dst.write_bytes(b"x" * 18000)
    elif change == "backup":
        Path(out["library_undo"]["db_backup"]).write_bytes(b"corrupt")
    elif change == "user":
        sql(cfg, "UPDATE UserData SET Rating=5")
    else:
        sql(cfg, f"UPDATE BaseItems SET {change}='0'")
    before = (dst.read_bytes(), nfo.read_bytes())
    if change != "backup":
        assert not lib.verify_item(cfg, out, **OP)["ok"]
    with pytest.raises(ValueError):
        lib.rollback_item(cfg, out, batch, **OP)
    assert before == (dst.read_bytes(), nfo.read_bytes())


def test_user_data_trigger_reverts_db_and_files(case):
    cfg, src, dst, nfo, batch = case
    sql(
        cfg,
        "CREATE TRIGGER drift AFTER UPDATE ON BaseItems BEGIN UPDATE UserData SET Rating=10; END",
    )
    before = (dst.read_bytes(), nfo.read_bytes())
    with pytest.raises(ValueError, match="UserData"):
        lib.apply_item(cfg, scan(cfg, src), batch, **OP)
    assert before == (dst.read_bytes(), nfo.read_bytes())
    assert sql(cfg, "SELECT Rating FROM UserData") == [(4.0,), (3.0,)]


def test_fail_closed_on_unsupported_sources_and_incomplete_files(case):
    cfg, src, dst, nfo, batch = case
    temp = src.parent / "download.part" / src.name
    temp.parent.mkdir()
    temp.write_bytes(src.read_bytes())
    assert not scan(cfg, temp)["eligible"]
    src.write_bytes(b"\0" * 20000)
    assert not scan(cfg, src)["eligible"]
    src.write_bytes(b"a" * 18000)
    cfg.library_source = "api"
    assert not scan(cfg, src)["eligible"]
    cfg.library_source = "db"
    sql(cfg, "DELETE FROM ItemValues WHERE Type=4")
    assert not scan(cfg, src)["eligible"]


def test_server_process_protects_db(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=b'"jellyfin.exe","321"\r\n')
    )
    with pytest.raises(RuntimeError, match="停止服务"):
        lib.db.stopped()


def test_real_local_video(media):
    cfg, src, dst, nfo, batch = media
    ff = resolve_tool("ffmpeg")
    if not ff or not resolve_tool("ffprobe"):
        pytest.skip("Requires pre-existing FFmpeg and ffprobe")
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
    sql(cfg, "UPDATE BaseItems SET Size=?", dst.stat().st_size)
    old = dst.read_bytes()
    row = scan(cfg, src)
    assert row["eligible"], row
    out = lib.apply_item(cfg, row, batch, **OP)
    verification = lib.verify_item(cfg, out, **OP)
    assert verification["ok"] and verification["dur"] == 305, verification
    lib.rollback_item(cfg, out, batch, **OP)
    assert dst.read_bytes() == old


def test_compressed_file_requires_recorded_identity_and_refresh(case):
    cfg, src, dst, nfo, batch = case
    out = lib.apply_item(cfg, scan(cfg, src), batch, **OP)
    dst.write_bytes(b"z" * 12500)
    assert not lib.verify_item(cfg, out, **OP)["ok"]
    out["compression"] = dict(
        state="verified",
        input_identity=out["library_undo"]["output_identity"],
        output_identity=lib.file_identity(dst),
    )
    check = lib.verify_item(cfg, out, **OP)
    assert not check["ok"] and not check["dbsize"]
    assert sql(cfg, "SELECT Size FROM BaseItems") == [(18000,)]
    lib.check_rollback(cfg, out, batch, **OP)
    assert dst.read_bytes() == b"z" * 12500
    sql(cfg, "UPDATE BaseItems SET Size=12500")
    with pytest.raises(ValueError, match="Size"):
        lib.check_rollback(cfg, out, batch, **OP)
    assert lib.verify_item(cfg, out, **OP)["ok"]
    with pytest.raises(ValueError, match="视频已变化"):
        lib.rollback_item(cfg, out, batch, **OP)


def test_cancel_after_video_commit_undoes_stage(case, monkeypatch):
    cfg, src, dst, nfo, batch = case
    original = lib.file_ops.safe_replace
    stopped = False

    def stop_after_copy(*args, **kwargs):
        nonlocal stopped
        result = original(*args, **kwargs)
        stopped = True
        return result

    monkeypatch.setattr(lib.file_ops, "safe_replace", stop_after_copy)
    before = dst.read_bytes(), nfo.read_bytes()
    with pytest.raises((InterruptedError, RuntimeError), match="停止"):
        lib.apply_item(cfg, scan(cfg, src), batch, cancel=lambda: stopped, log=lambda _: None)
    assert before == (dst.read_bytes(), nfo.read_bytes())
    assert sql(cfg, "SELECT Size FROM BaseItems") == [(5000,)]


def test_real_scope_selection_under_exclusive_write(case):
    cfg, src, dst, nfo, batch = case
    sql(cfg, "ALTER TABLE BaseItems ADD COLUMN PhysicalLocations TEXT")
    sql(
        cfg,
        "INSERT INTO BaseItems (Id,Type,PhysicalLocations) VALUES ('folder','CollectionFolder',?)",
        json.dumps([str(src.parent)]),
    )
    scopes = lib.db.discover_db_scopes(cfg.jellyfin_db_path)
    cfg.library_scope_ids = [scopes[0]["id"]]
    out = lib.apply_item(cfg, scan(cfg, src), batch, **OP)
    cfg.library_scope_ids = ["gone"]
    assert not lib.verify_item(cfg, out, **OP)["ok"]
    cfg.library_scope_ids = [scopes[0]["id"]]
    lib.rollback_item(cfg, out, batch, **OP)
    assert dst.read_bytes() == b"b" * 5000
