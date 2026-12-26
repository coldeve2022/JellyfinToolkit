"""YingJian 1.5 JSON/SQLite adapter. Never remove jobs or sweep a work directory."""

from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from uuid import uuid4

from utils.file_ops import snapshot_sqlite
from utils.merge import probe_part
from utils.tools import resolve_tool
from utils.video_preflight import local_input

OPTIONS = dict(
    encoder="hevc_nvenc",
    cq=23,
    min_save=10,
    hw_decode=True,
    nvenc_preset="p4",
    auto_fit=True,
    quality_floor=93,
    batch_savings=True,
    profile="library",
    replace=True,
    keep_backup=True,
)
_ACTIVE = {"running", "paused", "queued", "encoding", "starting", "pausing", "cancelling"}


def ordinary(path):
    path = Path(path)
    if (
        ".." in path.parts
        or not local_input(path)
        or not path.is_file()
        or path.stat().st_nlink != 1
    ):
        raise ValueError(f"需要独立的本地普通文件，不能使用链接或网络路径：{path}")
    return path


def tools(cfg, *, initialize=False):
    cli = ordinary(cfg.yj_cli)
    db = Path(cfg.yj_catalogue)
    if db.name != "catalogue.sqlite" or not local_input(db.parent) or not db.parent.is_dir():
        raise ValueError("请指定本地独立目录中的 catalogue.sqlite")
    if not os.path.lexists(db):
        if not initialize or any(db.parent.iterdir()):
            raise ValueError("映简目录库不存在。只能在明确选择的空目录内初始化")
        cli_call(cli, db, "plan", "--queue")
    ordinary(db)
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(str(db) + suffix):
            ordinary(str(db) + suffix)
    return cli, db


def cli_call(cli, db, *args):
    # The remote encoder can outlive this short-lived control process.
    try:
        result = subprocess.run(
            [str(cli), "--data-dir", str(db.parent), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8-sig",
            errors="replace",
            timeout=120 if args[0] in {"plan", "start"} else 30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        data = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise RuntimeError(f"映简 {args[0]} 未返回有效结果（{type(exc).__name__}）") from exc
    if (
        result.returncode
        or not isinstance(data, dict)
        or data.get("ok") is not True
        or data.get("schema_version") != 1
    ):
        raise RuntimeError(f"映简 {args[0]} 失败或接口不兼容，退出码 {result.returncode}")
    return data


@contextmanager
def connect(db, *, write=False):
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(db.as_uri() + "?mode=" + mode, uri=True, timeout=3)) as conn, conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn


def inspect(cfg, initialize=False):
    cli, db = tools(cfg, initialize=initialize)
    with connect(db) as conn:
        if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("映简目录库完整性检查失败")
        for table, cols in (
            ("videos", "key data"),
            ("settings", "key value"),
            ("jobs", "id data"),
            ("batches", "id state data"),
        ):
            fields = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if not set(cols.split()) <= fields:
                raise ValueError(f"映简目录库缺少 {table} 或必要字段")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' LIMIT 1").fetchone():
            raise ValueError("映简目录库包含不支持的触发器")
    version = cli_call(cli, db, "version").get("version")
    if not isinstance(version, str) or not version.startswith("1.5."):
        raise ValueError("当前仅支持已核对过接口的映简 1.5.x")
    return cli, db, version


def probe(cfg, path):
    tool = resolve_tool("ffprobe", configured_path=getattr(cfg, "merge_ffmpeg_path", ""))
    p = probe_part(tool, path, timeout=30, local_only=True)
    if not p.ok or not (p.duration > 0 and p.width and p.height and p.fps > 0 and p.video_codec):
        raise ValueError(f"{Path(path).name} 视频探测不完整：{p.error or '缺少时长、画幅或帧率'}")
    return dict(
        path=path,
        size=p.size,
        duration=p.duration,
        width=p.width,
        height=p.height,
        fps=float(p.fps),
        codec=p.video_codec,
        audio=bool(p.audio_codec),
        err=None,
    )


def _settings(conn):
    return dict(
        conn.execute("SELECT key,value FROM settings WHERE key IN ('queue_paths','queue_options')")
    )


def _populate(conn, videos):
    if any(state in _ACTIVE for (state,) in conn.execute("SELECT state FROM batches")):
        raise ValueError("映简正在处理其他批次，请先完成或重连")
    for (raw,) in conn.execute("SELECT data FROM jobs"):
        if json.loads(raw).get("state") in _ACTIVE:
            raise ValueError("映简有活动任务，未改动队列")
    for path, info in videos.items():
        key = path.lower()
        record = conn.execute("SELECT data FROM videos WHERE key=?", (key,)).fetchone()
        if record:
            video = json.loads(record[0])
            if not isinstance(video, dict) or Path(video.get("path", "")) != Path(path):
                raise ValueError("映简已有记录与所选路径不匹配")
        else:
            video = dict(
                ids=[],
                users={},
                mark="",
                note="",
                ownership_known=True,
                media_type="MediaBrowser.Controller.Entities.Movies.Movie",
            )
        video.update(
            {k: info[k] for k in ("path", "size", "duration", "width", "height", "fps", "codec")}
        )
        video["probe"] = info
        conn.execute(
            "INSERT INTO videos(key,data) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET data=excluded.data",
            (key, json.dumps(video, ensure_ascii=False)),
        )


def enqueue(cli, db, videos, batch_dir, cancel, log):
    backup = Path(batch_dir) / f"catalogue-{uuid4().hex}.sqlite"
    snapshot_sqlite(db, backup)
    log(f"已备份映简目录库至 {backup.name}")
    queued = {
        "queue_paths": json.dumps(list(videos), ensure_ascii=False),
        "queue_options": json.dumps(OPTIONS),
    }
    with connect(db, write=True) as conn:
        before = _settings(conn)
        if json.loads(before.get("queue_paths", "[]")):
            raise ValueError("映简已有待处理队列，请先处理或使用独立的目录库")
        _populate(conn, videos)
        if cancel():
            raise InterruptedError("已停止建队")
        conn.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", queued.items())
    try:
        reply = cli_call(cli, db, "plan", "--queue", "--replace")
    finally:
        # Only restore these two settings if they are still exactly ours.
        with connect(db, write=True) as conn:
            if _settings(conn) != queued:
                raise RuntimeError("映简队列被其他程序修改，已保留现场，请检查目录库")
            conn.execute("DELETE FROM settings WHERE key IN ('queue_paths','queue_options')")
            conn.executemany("INSERT INTO settings(key,value) VALUES(?,?)", before.items())
    return reply, str(backup)
