"""Guarded Jellyfin EF access for intake. Never create a DB, tag ID or item."""

from contextlib import contextmanager, closing
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess

from utils import library_source
from utils.library import SCHEMA_JELLYFIN_EF, _guid_str
from utils.library_scope import discover_db_scopes, path_in_scope
from utils.video_preflight import local_input

TAG = "LTX破解"
_COLUMNS = {
    "BaseItems": "Id Path Size Type Tags Genres DateModified",
    "UserData": "ItemId",
    "MediaStreamInfos": "ItemId",
    "ItemValues": "ItemValueId Type Value",
    "ItemValuesMap": "ItemId ItemValueId",
}


def database(cfg):
    path = Path(cfg.jellyfin_db_path)
    if (
        cfg.library_source == "api"
        or cfg.server_type == "emby"
        or not local_input(path)
        or not path.is_file()
    ):
        raise ValueError("新片写入仅支持明确指定的本地 Jellyfin EF 数据库，API 和其他来源只读")
    try:
        kind, info = library_source.resolve(cfg)
    except library_source.SourceUnavailable as exc:
        raise ValueError("无法识别本地 Jellyfin EF 数据库，未授权写入") from exc
    if kind != "db" or info.get("schema") != SCHEMA_JELLYFIN_EF or path.stat().st_nlink != 1:
        raise ValueError("非受支持的本地 Jellyfin EF 数据库")
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(path) + suffix)
        if os.path.lexists(side) and (not local_input(side) or side.stat().st_nlink != 1):
            raise ValueError("数据库日志路径不安全")
    return path


def stopped():
    windows = os.name == "nt"
    cmd = (
        [str(Path(os.environ["SystemRoot"]) / "System32/tasklist.exe"), "/fo", "csv", "/nh"]
        if windows
        else ["ps", "-A", "-o", "comm="]
    )
    try:
        data = subprocess.run(
            cmd,
            capture_output=True,
            check=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
        if not data.strip():
            raise ValueError("进程列表为空")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise RuntimeError("不能确认 Jellyfin 已停服，未授权写入") from exc
    for line in data.decode(errors="replace").splitlines():
        name = Path(line.split('","')[0].strip('" ')).name.casefold()
        if name in {"jellyfin", "jellyfin.server", "jellyfin.exe", "jellyfin.server.exe"}:
            raise RuntimeError("检测到 Jellyfin 正在运行，请先停止服务并关闭进程，再同步或回滚")


@contextmanager
def connect(path, write=False):
    if write:
        stopped()
    uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as con, con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        try:
            con.execute("BEGIN EXCLUSIVE" if write else "BEGIN")
        except sqlite3.OperationalError as e:
            raise RuntimeError("数据库正在使用中，需先停止 Jellyfin 服务") from e
        for table, columns in _COLUMNS.items():
            actual = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
            if not set(columns.split()).issubset(actual):
                raise ValueError(f"数据库结构不兼容，{table} 缺少必要字段")
        values(con)
        yield con


def values(con):
    keys = []
    for kind in (2, 4):
        rows = con.execute(
            "SELECT ItemValueId FROM ItemValues WHERE Value=? AND Type=?", (TAG, kind)
        ).fetchall()
        if len(rows) != 1 or not rows[0][0]:
            raise ValueError(f"库内未唯一找到“{TAG}”标签和类型，请先在 Jellyfin 配置两者")
        keys.append(rows[0][0])
    if keys[0] == keys[1]:
        raise ValueError("标签和类型映射冲突")
    return keys


def scope_roots(path, cfg, cancel):
    roots = list(cfg.library_scope_paths)
    ids = set(cfg.library_scope_ids)
    if ids:
        scopes = discover_db_scopes(path, cfg.jellyfin_data_dir, should_stop=cancel)
        for scope in scopes:
            if scope["id"] in ids and scope["paths"]:
                roots.extend(scope["paths"])
                ids.remove(scope["id"])
        if ids:
            raise ValueError("所选媒体库范围不可用，请重新选择")
    return roots


def catalog(con, path, cfg, cancel, roots=None):
    if roots is None:
        roots = scope_roots(path, cfg, cancel)
    fields = {r[1] for r in con.execute('PRAGMA table_info("BaseItems")')}
    conditions = ["Path IS NOT NULL"]
    for name in ("IsDeleted", "IsVirtualItem", "IsFolder"):
        if name in fields:
            conditions.append(f"COALESCE({name},0)=0")
    if "MediaType" in fields:
        conditions.append("MediaType='Video'")
    for name in ("ExtraType", "PrimaryVersionId"):
        if name in fields:
            conditions.append(f"({name} IS NULL OR {name}='')")
    for item in con.execute(
        "SELECT Id,Path,Size,Type FROM BaseItems WHERE " + " AND ".join(conditions)
    ):
        if cancel():
            raise InterruptedError("已停止")
        raw = item["Path"]
        if str(item["Type"]).split(".")[-1].casefold() not in {
            "movie",
            "video",
            "episode",
            "musicvideo",
        }:
            continue
        if roots and not any(path_in_scope(raw, root) for root in roots):
            continue
        mapped = library_source.map_media_path(raw, cfg.library_path_mappings)
        if mapped and item["Id"]:
            yield dict(path=mapped, db_path=raw, item_id=_guid_str(item["Id"]), size=item["Size"])


def _digest(rows):
    return hashlib.sha256(repr(sorted(repr(tuple(r)) for r in rows)).encode()).hexdigest()


def read(con, row):
    hits = con.execute("SELECT * FROM BaseItems WHERE Path=?", (row["db_path"],)).fetchall()
    if len(hits) != 1 or _guid_str(hits[0]["Id"]) != row["item_id"]:
        raise ValueError("Item ID 或库内原路径已变化、缺失或不唯一")
    base = hits[0]
    identity = base["Id"]
    data = {
        t: con.execute(f'SELECT * FROM "{t}" WHERE ItemId=?', (identity,)).fetchall()
        for t in ("UserData", "MediaStreamInfos", "ItemValuesMap")
    }
    flags = [TAG in (base[k] or "").split("|") for k in ("Tags", "Genres")]
    associations = {r["ItemValueId"] for r in data["ItemValuesMap"]}
    ids = values(con)
    state = {
        "base": _digest(hits),
        "tag": all(flags) and set(ids) <= associations,
        "size": base["Size"],
        "labels": _digest([ids]),
        "users": len(data["UserData"]),
    }
    state.update({t: _digest(rows) for t, rows in data.items()})
    return state, base, data


def update(con, row):
    before, base, extra = read(con, row)
    if before != row["db_state"]:
        raise ValueError("数据库条目或 UserData 已变化，请重新扫描")
    identity = base["Id"]

    def add(text):
        return text if TAG in (text or "").split("|") else ((text + "|") if text else "") + TAG

    tags, genres = add(base["Tags"]), add(base["Genres"])
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    if row["kind"] == "matched":
        con.execute(
            "UPDATE BaseItems SET Tags=?,Genres=?,DateModified=?,Size=? WHERE Id=?",
            (tags, genres, now, row["src_size"], identity),
        )
        con.execute("DELETE FROM MediaStreamInfos WHERE ItemId=?", (identity,))
    else:
        con.execute(
            "UPDATE BaseItems SET Tags=?,Genres=?,DateModified=? WHERE Id=?",
            (tags, genres, now, identity),
        )
    associations = {r["ItemValueId"] for r in extra["ItemValuesMap"]}
    for key in values(con):
        if key not in associations:
            con.execute(
                "INSERT INTO ItemValuesMap(ItemId,ItemValueId) VALUES(?,?)", (identity, key)
            )
    after, _, _ = read(con, row)
    if (
        before["UserData"] != after["UserData"]
        or not after["tag"]
        or after["size"] != row["src_size"]
    ):
        raise ValueError("UserData、双标签映射或文件大小核对失败")
    return after


def check_restore(con, snapshot, row):
    undo = row["library_undo"]
    before, base, data = read(snapshot, row)
    current, _, _ = read(con, row)
    if before != undo["before"]:
        raise ValueError("备份中条目与扫描记录不符，请核对批次和数据库备份")
    if current["UserData"] != before["UserData"]:
        raise ValueError("用户播放、评分或收藏记录已变化，请先在 Jellyfin 核对 UserData")
    if current != undo["after"]:
        names = {
            "size": "Size",
            "base": "条目字段（含修改日期）",
            "MediaStreamInfos": "媒体流",
            "labels": "标签定义",
            "ItemValuesMap": "标签关联",
            "tag": "标签",
        }
        changed = "、".join(
            label for field, label in names.items() if current[field] != undo["after"].get(field)
        )
        raise ValueError(
            f"同步后{changed}有变动，无法区分自动重扫和后续编辑。"
            "请保留原片和数据库备份，逐项核对后手动恢复，勿整库覆盖"
        )
    return before, base, data, current


def restore(con, snapshot, row):
    before, base, data, current = check_restore(con, snapshot, row)
    identity = base["Id"]
    con.execute(
        "UPDATE BaseItems SET Size=?,Tags=?,Genres=?,DateModified=? WHERE Id=?",
        (base["Size"], base["Tags"], base["Genres"], base["DateModified"], identity),
    )
    for table in ("ItemValuesMap", "MediaStreamInfos"):
        if current[table] == before[table]:
            continue
        con.execute(f'DELETE FROM "{table}" WHERE ItemId=?', (identity,))
        if data[table]:
            placeholders = ",".join("?" for _ in data[table][0])
            con.executemany(f'INSERT INTO "{table}" VALUES({placeholders})', data[table])
    if read(con, row)[0] != before:
        raise ValueError("回滚数据库后逐项比对失败")
