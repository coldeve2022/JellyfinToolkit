"""Reviewed optional YingJian batches. A detached monitor never cancels a remote job."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import quote

from automation import _intake_yj as yj
from automation.plans import file_identity, write_json_atomic
from utils import jellyfin_api as api
from ._intake_quarantine import cleanup, cleanup_plan

__all__ = ["check_tools", "prepare", "run", "cleanup_plan", "cleanup", "CompressionStatusError"]

_TERMINAL = {"completed", "completed_with_errors", "failed", "cancelled", "blocked", "interrupted"}
_ACTIVE = {"running", "paused", "queued", "starting", "pausing", "cancelling", "planned"}


class CompressionStatusError(RuntimeError):
    """The saved remote batch may still be active. Reconnect, never retry start."""


def check_tools(cfg, *, initialize=False, cancel, log):
    try:
        if cancel():
            raise InterruptedError("检查已取消")
        _, _, version = yj.inspect(cfg, initialize)
        message = f"映简 {version}，目录库结构与完整性检查通过，未测试实际编码"
        log(message)
        return dict(ok=True, message=message)
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
        return dict(ok=False, message=str(exc))


def _paths(rows, direct):
    paths = [str(r.get("dst") or (r.get("src") if direct else "") or "") for r in rows]
    if not paths or not all(paths) or len({Path(p) for p in paths}) != len(paths):
        raise ValueError("压缩目标为空或路径重复")
    return paths


def _check_batch(batch, plan):
    if not isinstance(batch, dict) or not batch or batch.get("id") != plan["id"]:
        raise ValueError("映简批次编号不符")
    if (
        batch.get("options") != plan["options"]
        or batch["options"].get("replace") is not True
        or batch["options"].get("keep_backup") is not True
    ):
        raise ValueError("映简替换或备份设置不符")
    items = batch.get("items")
    if (
        not isinstance(items, list)
        or not items
        or any(not isinstance(i, dict) for i in items)
        or sorted(i.get("path") or "" for i in items) != sorted(plan["paths"])
        or batch.get("total") != len(items)
    ):
        raise ValueError("映简任务清单与所选文件不一致")
    if batch.get("state") not in _ACTIVE | _TERMINAL:
        raise ValueError("不支持的映简批次状态")
    if batch["state"] == "planned":
        for i in items:
            size, mtime, dev, ino, _ = plan["identities"][i["path"]]
            if (
                i.get("fingerprint") != [dev, ino, size, mtime]
                or i.get("old_size") != size
                or i.get("state") != "pending"
            ):
                raise ValueError("映简计划文件指纹不匹配")
    return batch


def _status(cli, db, plan):
    result = yj.cli_call(cli, db, "status", plan["id"])
    return _check_batch(result.get("batch"), plan)


def prepare(cfg, rows, batch_dir, *, direct, cancel, log, before_enqueue=None):
    from utils.video_preflight import download_in_progress
    paths = _paths(rows, direct)
    if cancel():
        raise InterruptedError("已停止建队")
    cli, db, version = yj.inspect(cfg)
    videos, identities = {}, {}
    for row, name in zip(rows, paths):
        path = yj.ordinary(name)
        if (
            path.suffix.lower() not in {".mp4", ".mkv", ".mov", ".m4v", ".ts", ".webm"}
            or any(
                part.casefold() in {".vsm-work", "quarantine", "media-backups"}
                for part in path.parts
            )
            or re.search(
                r"\.(part|tmp|download|downloading|qkdownloading|crdownload|xltd|aria2)\.",
                path.name,
                re.I,
            )
            or download_in_progress(path)
        ):
            raise ValueError(f"不能压缩临时、隔离或不支持的文件：{path.name}")
        stamp = file_identity(path, cancel)
        if not stamp or not stamp[0]:
            raise ValueError("压缩目标不可用")
        if direct:
            if (row.get("source_identity") and row["source_identity"] != stamp) or (
                row.get("review_stamp") and row["review_stamp"] != stamp[:4]
            ):
                raise ValueError("独立压缩输入已变化，请重新选择")
        elif (
            not row.get("item_id")
            or not row.get("db_path")
            or not row.get("source_identity")
            or row["source_identity"][-1] != stamp[-1]
            or row.get("library_undo", {}).get("output_identity") != stamp
        ):
            raise ValueError("压缩输入与库内同步内容不符，请先复核同步记录")
        videos[name] = yj.probe(cfg, name)
        identities[name] = stamp
    if cancel():
        raise InterruptedError("已停止建队")
    if before_enqueue:
        before_enqueue()
    reply, snapshot = yj.enqueue(cli, db, videos, batch_dir, cancel, log)
    skipped = reply.get("skipped_completed") or []
    if (
        not isinstance(skipped, list)
        or any(p not in paths for p in skipped)
        or len(set(skipped)) != len(skipped)
    ):
        raise ValueError("映简跳过清单不匹配")
    batch = reply.get("batch") or {}
    pending = [p for p in paths if p not in skipped]
    plan = dict(
        id=batch.get("id", ""),
        state="planned",
        paths=pending,
        skipped=skipped,
        identities=identities,
        options=batch.get("options") or {},
        version=version,
        direct=bool(direct),
        cli=str(cli),
        catalogue=str(db),
        snapshot=snapshot,
        reason=f"计划压缩 {len(pending)} 项，跳过 {len(skipped)} 项，原位替换并保留映简备份",
    )
    if not batch and not pending:
        return dict(plan, state="skipped", reason="映简已处理全部选中文件", items=_skipped(plan))
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", plan["id"]):
        raise ValueError(str(reply.get("reason") or "映简没有返回有效计划")[:180])
    if (
        _check_batch(batch, plan)["state"] != "planned"
        or _status(cli, db, plan)["state"] != "planned"
    ):
        raise ValueError("映简计划已变更，请重新核对")
    write_json_atomic(Path(batch_dir) / f"yj-{plan['id']}.json", plan)
    return plan


def _online(cfg, rows, cancel):
    """Read only. Public /System/Info alone does not identify an authenticated library."""
    from automation import _intake_db as local
    from utils.library_source import map_media_path

    db = local.database(cfg)
    with local.connect(db) as con:
        for row in rows:
            current, _, _ = local.read(con, row)
            mapped = map_media_path(row["db_path"], cfg.library_path_mappings)
            if (
                not current["tag"]
                or current["size"] != row["source_identity"][0]
                or not mapped
                or Path(mapped) != Path(row["dst"])
                or Path(row["database"]) != db
                or row["database_id"] != [db.stat().st_dev, db.stat().st_ino]
            ):
                raise ValueError("本地库条目与同步记录不一致")
    key = cfg.jellyfin_api_key
    if not key or not cfg.jellyfin_server:
        raise ValueError("请先配置 Jellyfin 服务器与 API Key")
    base = api._base(cfg.jellyfin_server)
    probe = api.server_probe(base, key)
    if not (probe.ok and probe.authenticated and probe.kind == "jellyfin"):
        raise ValueError("未通过 Jellyfin 身份验证，不能启动压缩")
    uid = api._get_user_id(base, key)
    if not uid:
        raise ValueError("无法读取 Jellyfin 用户，请核对授权")
    for row in rows:
        if cancel():
            raise InterruptedError("压缩前检查已停止")
        url = f"{base}/Users/{quote(str(uid), safe='')}/Items/{quote(str(row['item_id']), safe='')}?Fields=Path"
        code, item = api._req("GET", url, key, timeout=10)
        if (
            code != 200
            or not isinstance(item, dict)
            or item.get("Path") != row["db_path"]
            or str(item.get("Id", "")).replace("-", "").lower()
            != str(row["item_id"]).replace("-", "").lower()
        ):
            raise ValueError("服务器未回读到与本地库一致的条目，请核对媒体库和权限")


def _skipped(plan):
    return [dict(path=p, state="skipped", reason="映简已处理") for p in plan["skipped"]]


def _progress(batch, plan):
    items = batch["items"]
    cur = batch.get("current") or {}
    index = next((n for n, i in enumerate(items, 1) if i["path"] == cur.get("path")), None)
    success = sum(i.get("state") == "verified" for i in items)
    skipped = len(plan["skipped"]) + sum(i.get("state") == "skipped" for i in items)
    failed = sum(i.get("state") == "failed" for i in items)
    done = success + skipped + failed
    total = len(plan["identities"])
    return dict(
        phase="映简压缩",
        detail=str(cur.get("message") or (Path(cur["path"]).name if index else ""))[:240],
        current=index,
        completed=done,
        total=total,
        success=success,
        failed=failed,
        skipped=skipped,
        progress=int(100 * done / total),
        paused=batch["state"] == "paused",
        eta_deadline=None,
        samples=0,
    )


def _finish(batch, plan, cancel):
    state = batch["state"]
    items = _skipped(plan)
    for i in batch["items"]:
        path = i["path"]
        reason = str(i.get("reason") or i.get("error") or i.get("message") or "")[:240]
        item = dict(
            path=path,
            state=i.get("state", "failed"),
            reason=reason,
            input_identity=plan["identities"][path],
            old_size=i.get("old_size"),
            new_size=i.get("new_size"),
            backup_path=i.get("backup_path") or "",
        )
        if item["state"] == "verified":
            try:
                stamp = file_identity(yj.ordinary(path), cancel)
                if (
                    not stamp
                    or stamp[0] <= 0
                    or stamp[0] != item["new_size"]
                    or stamp[-1] == item["input_identity"][-1]
                    or item["old_size"] != item["input_identity"][0]
                ):
                    raise ValueError("映简返回的结果与实际成片不一致")
                item["output_identity"] = stamp
            except InterruptedError:
                raise
            except (ValueError, OSError) as exc:
                item.update(state="failed", reason=str(exc))
        if state == "completed" and item["state"] not in {"verified", "skipped"}:
            state = "failed"
        items.append(item)
    if state in {"completed_with_errors", "blocked"}:
        state = "failed"
    good = sum(i["state"] == "verified" for i in items)
    skipped = sum(i["state"] == "skipped" for i in items)
    return dict(
        state=state,
        items=items,
        remote_state=batch["state"],
        may_be_running=False,
        monitoring_stopped=False,
        reason=f"映简已验证 {good} 项，跳过 {skipped} 项，未完成 {len(items) - good - skipped} 项",
    )


def run(cfg, rows, plan, batch_dir, *, direct, reconnect, cancel, log, notify, command):
    bid = plan["id"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", bid):
        raise ValueError("缺少映简批次编号")
    cli, db = yj.tools(cfg)
    record = yj.ordinary(Path(batch_dir) / f"yj-{bid}.json")
    if (
        json.loads(record.read_text(encoding="utf-8")) != plan
        or str(cli) != plan["cli"]
        or str(db) != plan["catalogue"]
        or bool(direct) != plan["direct"]
        or sorted(_paths(rows, direct)) != sorted(plan["identities"])
    ):
        raise ValueError("压缩计划、配置或本批路径发生变化")
    marker = record.with_suffix(".start")

    def stopped(remote):
        return dict(
            state="interrupted",
            remote_state=remote,
            items=[],
            monitoring_stopped=True,
            may_be_running=True,
            reason="已停止监看，映简可能仍在运行，请重新连接原批次",
        )

    if cancel():
        return stopped("unknown")
    try:
        batch = _status(cli, db, plan)
    except (ValueError, RuntimeError) as exc:
        raise CompressionStatusError(f"映简状态未知，请重连原批次。{exc}") from exc
    if batch["state"] == "planned":
        if marker.exists():
            raise CompressionStatusError("此前已发起启动，状态仍为计划中，请核对映简并重连")
        if reconnect:
            return dict(
                state="planned",
                remote_state="planned",
                reason="映简尚未启动，请明确确认执行",
                may_be_running=False,
                monitoring_stopped=False,
                items=[],
            )
        if not direct:
            _online(cfg, rows, cancel)
        for path, stamp in plan["identities"].items():
            if file_identity(yj.ordinary(path), cancel) != stamp:
                raise ValueError("计划生成后输入文件已变化，请重新核对")
        batch = _status(cli, db, plan)
        if batch["state"] == "planned":
            if cancel():
                return dict(
                    state="cancelled", reason="启动前已停止", items=[], may_be_running=False
                )
            # Persist intent before sending start. A lost ack must never cause a second start.
            marker.touch(exist_ok=False)
            try:
                yj.cli_call(cli, db, "start", bid, "--confirm-replace")
                batch = _status(cli, db, plan)
            except (RuntimeError, ValueError) as exc:
                raise CompressionStatusError(f"启动结果未知，请重连原批次。{exc}") from exc
    while True:
        state = batch["state"]
        if cancel():
            return stopped(state)
        notify(_progress(batch, plan))
        if state in _TERMINAL:
            try:
                return _finish(batch, plan, cancel)
            except InterruptedError:
                return stopped(state)
        op = command()
        try:
            if (
                op == "cancel"
                or (op == "pause" and state == "running")
                or (op == "resume" and state == "paused")
            ):
                yj.cli_call(cli, db, op, bid, *(["--confirm-replace"] if op == "resume" else []))
                log(f"映简已收到 {op} 请求，正在核实状态")
            elif op:
                log("当前状态不允许此操作，未发送指令")
            else:
                for _ in range(10):
                    if cancel():
                        return stopped(state)
                    time.sleep(0.15)
            batch = _status(cli, db, plan)
            if batch["state"] == "planned":
                raise ValueError("未确认已启动")
        except (RuntimeError, ValueError) as exc:
            raise CompressionStatusError(f"映简可能仍在运行，请重连原批次。{exc}") from exc
