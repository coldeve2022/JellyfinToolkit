"""Cross-library playback migration. Pure SQLite implementation with no Qt dependency."""

from __future__ import annotations

import sqlite3
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Callable, Optional


def latest_backup(directory):
    """Select the newest timestamped backup, excluding SQLite companion files."""
    return max(
        (
            path
            for path in Path(directory).glob("jellyfin.db.backup_*")
            if path.is_file() and not path.name.lower().endswith(("-wal", "-shm", "-journal"))
        ),
        default=None,
    )


def transfer_userdata(
    old_db: str | Path,
    current_db: str | Path,
    log: Optional[Callable[[str], None]] = None,
    progress: Optional[Callable[[int], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
) -> dict:
    """从旧库备份转移 .ts 视频的播放记录到新库对应的 .mp4 记录。

    流程：
    1. 从旧库读取所有 .ts 的 BaseItems 记录与全部 UserData（多用户）
    2. 在新库中按路径 .ts → .mp4 查找对应记录
    3. 只向明确匹配的空记录写入旧播放记录，保留目标库的自定义字段

    Args:
        old_db: 旧库备份路径
        current_db: 当前 jellyfin.db 路径
        log: 日志回调（可选）
        progress: 进度回调 0-100（可选）
        should_stop: 停止检查回调，返回 True 时中断（可选）

    Returns:
        dict: {"matched": 配对数, "transferred": 转移记录数, "not_found": 未找到数,
               "error": 异常信息（可选）}

    Raises:
        FileNotFoundError: 任一数据库文件不存在
    """

    def _log(msg: str) -> None:
        if log:
            log(msg)

    old_db = Path(old_db)
    current_db = Path(current_db)
    if not old_db.exists():
        raise FileNotFoundError(f"旧库不存在: {old_db}")
    if not current_db.exists():
        raise FileNotFoundError(f"新库不存在: {current_db}")

    stats = {
        "matched": 0,
        "transferred": 0,
        "not_found": 0,
        "preserved": 0,
        "ambiguous": 0,
        "invalid_users": 0,
        "cancelled": False,
    }

    fields = [
        "ItemId",
        "UserId",
        "CustomDataKey",
        "AudioStreamIndex",
        "IsFavorite",
        "LastPlayedDate",
        "Likes",
        "PlayCount",
        "PlaybackPositionTicks",
        "Played",
        "Rating",
        "SubtitleStreamIndex",
        "RetentionDate",
    ]

    def columns(conn, table):
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}

    def require_schema(conn):
        if not {"Id", "Path"} <= columns(conn, "BaseItems") or not {
            "ItemId",
            "UserId",
            "CustomDataKey",
        } <= columns(conn, "UserData"):
            raise sqlite3.DatabaseError(
                "当前数据库结构不支持安全播放记录迁移（需 BaseItems/UserData 身份字段），已拒绝写入"
            )

    def meaningful(ud):
        return any(ud[i] not in (None, "", 0, False) for i in (4, 5, 6, 7, 8, 9, 10))

    def rank(ud):
        return (str(ud[5] or ""), int(ud[9] or 0), int(ud[7] or 0), int(ud[8] or 0))

    # Never let sqlite create a new file after an input disappears.
    conn_old = sqlite3.connect(old_db.resolve().as_uri() + "?mode=ro", uri=True)
    c_old = conn_old.cursor()
    try:
        conn_old.execute("BEGIN")
        require_schema(conn_old)
        c_old.execute("SELECT Id, Path FROM BaseItems WHERE Path LIKE '%.ts'")
        old_items = c_old.fetchall()
        _log(f"📋 从旧库读取到 {len(old_items)} 条 .ts 记录")

        old_columns = columns(conn_old, "UserData")
        item_ids = {item_id for item_id, _path in old_items}
        c_old.execute(
            "SELECT "
            + ",".join(f if f in old_columns else f"NULL AS {f}" for f in fields)
            + " FROM UserData"
        )
        old_userdata: dict = defaultdict(list)
        for row in c_old:
            if should_stop and should_stop():
                stats["cancelled"] = True
                _log("已停止读取旧库，未写入目标库")
                return stats
            if row[0] in item_ids:
                old_userdata[row[0]].append(row)
    finally:
        conn_old.close()

    def rows_with_progress():
        last = 0
        for i, item in enumerate(old_items, 1):
            yield item
            # The last 100% is reserved for a successful commit, including
            # when the last path was missing or had ambiguous matches.
            pct = i * 100 // len(old_items)
            if progress and last < pct < 100:
                progress(pct)
                last = pct

    conn_new = sqlite3.connect(current_db.resolve().as_uri() + "?mode=rw", uri=True)
    c_new = conn_new.cursor()
    try:
        require_schema(conn_new)
        new_columns = columns(conn_new, "UserData")
        has_key = "PresentationUniqueKey" in columns(conn_new, "BaseItems")
        conn_new.execute("BEGIN IMMEDIATE")
        for old_id, old_path in rows_with_progress():
            if should_stop and should_stop():
                conn_new.rollback()
                stats.update(cancelled=True, transferred=0)
                _log("已停止，当前迁移事务已回滚")
                return stats
            if not old_path or not str(old_path).lower().endswith(".ts"):
                continue

            new_path = str(old_path)[:-3] + ".mp4"
            c_new.execute(
                "SELECT Id,"
                + ("PresentationUniqueKey" if has_key else "NULL")
                + " FROM BaseItems WHERE Path = ? COLLATE NOCASE LIMIT 2",
                (new_path,),
            )
            matches = c_new.fetchall()
            if not matches:
                stats["not_found"] += 1
                _log(f"  ⚠️ 未找到: {Path(new_path).name}")
                continue

            if len(matches) > 1:
                stats["ambiguous"] += 1
                _log(f"  ⚠️ 多个目标条目，已跳过: {Path(new_path).name}")
                continue
            row = matches[0]
            stats["matched"] += 1
            new_id = row[0]
            new_key = row[1] or (
                uuid.UUID(bytes_le=new_id).hex
                if isinstance(new_id, bytes) and len(new_id) == 16
                else str(new_id).lower()
            )

            if old_id in old_userdata:
                users = {}
                for ud in old_userdata[old_id]:
                    # NULL never compares equal with = in SQLite. Migrating it
                    # would create another ownerless row on every retry.
                    if ud[1] in (None, "", b"") or (isinstance(ud[1], str) and not ud[1].strip()):
                        stats["invalid_users"] += 1
                        continue
                    if ud[1] not in users or rank(ud) > rank(users[ud[1]]):
                        users[ud[1]] = ud
                for ud in users.values():
                    user_id = ud[1]
                    existing = c_new.execute(
                        "SELECT "
                        + ",".join(f if f in new_columns else f"NULL AS {f}" for f in fields)
                        + " FROM UserData WHERE ItemId=? AND UserId=?",
                        (new_id, user_id),
                    ).fetchall()
                    if len(existing) > 1 or any(meaningful(current) for current in existing):
                        stats["preserved"] += 1
                        continue
                    actual_key = next((current[2] for current in existing if current[2]), new_key)
                    values = (new_id, user_id, actual_key, *ud[3:])
                    writable = [
                        (f, value)
                        for f, value in zip(fields, values)
                        if f in new_columns and f in old_columns
                    ]
                    if existing:
                        # Keep the row identity and fields not owned by this migration.
                        c_new.execute(
                            "UPDATE UserData SET "
                            + ",".join(f"{f}=?" for f, _ in writable[2:])
                            + " WHERE ItemId=? AND UserId=?",
                            (*[value for _, value in writable[2:]], new_id, user_id),
                        )
                    else:
                        c_new.execute(
                            "INSERT INTO UserData ("
                            + ",".join(f for f, _ in writable)
                            + ") VALUES ("
                            + ",".join("?" for _ in writable)
                            + ")",
                            tuple(value for _, value in writable),
                        )
                    stats["transferred"] += 1

        if should_stop and should_stop():
            conn_new.rollback()
            stats.update(cancelled=True, transferred=0)
            _log("已停止，当前迁移事务已回滚")
            return stats
        conn_new.commit()
    except Exception:
        conn_new.rollback()
        raise
    finally:
        conn_new.close()

    if progress:
        progress(100)
    _log("─" * 50)
    if stats["invalid_users"]:
        stats["fail"] = stats["invalid_users"]
        stats["message"] = f"缺少用户标识，已跳过 {stats['invalid_users']} 条记录。"
        _log(stats["message"])
    _log(
        f"迁移结果：配对: {stats['matched']} | 转移播放记录: {stats['transferred']} "
        f"| 未匹配: {stats['not_found']} | 匹配冲突: {stats['ambiguous']} "
        f"| 保留已有记录: {stats['preserved']}"
    )
    return stats
