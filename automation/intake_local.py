"""Reviewed CPU compression of final local files only.

The original stays installed until stream checks, decoding, the savings gate
and file identities all agree. Each replacement has its own reversible journal
entry, independent of the library database and of external compression tools.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time
from uuid import uuid4

from automation import _intake_local_media as media
from automation.plans import file_identity, write_json_atomic
from utils.file_ops import OperationJournal, safe_replace
from utils.library import is_junk_attachment_path
from utils.task_progress import BatchProgress
from utils.video_preflight import local_input

_TEMP = re.compile(r"\.(?:part|partial|bt\.xltd|tmp|aria2|crdownload|qkdownloading|original|bak)(?:\.|$)", re.I)
_FAILURES = (OSError, ValueError, RuntimeError, sqlite3.Error, TypeError, KeyError)


def _ordinary(path):
    if (".." in path.parts or not local_input(path) or not path.is_file()
            or path.stat().st_nlink != 1):
        raise ValueError("目标不是独立的本地普通文件，拒绝处理链接或远程路径")
    return path


def _folder(batch_dir, key, *, create=False):
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key):
        raise ValueError("压缩计划编号无效")
    batch = Path(batch_dir)
    if create and not batch.exists() and local_input(batch.parent):
        batch.mkdir()
    if ".." in batch.parts or not local_input(batch) or not batch.is_dir():
        raise ValueError("批次目录不存在或包含链接")
    folder = batch / f"local-{key}"
    if create:
        folder.mkdir()
    if not local_input(folder) or not folder.is_dir():
        raise ValueError("本地压缩记录目录无效")
    for name in ("media-backups", "operations.sqlite", "operations.sqlite-journal",
                 "operations.sqlite-shm", "operations.sqlite-wal", "result.json"):
        child = folder / name
        if os.path.lexists(child) and not local_input(child):
            raise ValueError("压缩记录目录包含链接或不可用路径")
    return folder


def _paths(rows):
    paths = [r.get("dst") for r in rows]
    if (not paths or not all(isinstance(p, str) and p for p in paths)
            or len(set(map(Path, paths))) != len(paths)
            or len({r.get("id") for r in rows}) != len(paths)):
        raise ValueError("压缩清单为空、标识重复或存在重复目标")
    return paths


def _check(stopped):
    if stopped():
        raise InterruptedError("本地压缩已停止")


def _current(cfg, row, direct, stopped):
    _check(stopped)
    path = _ordinary(Path(row["dst"]))
    if (any(p.casefold() in {".vsm-work", "quarantine", "media-backups", "_merged_originals"}
            or p.casefold().startswith(".toolkit-") or _TEMP.search(p) for p in path.parts)
            or any(os.path.lexists(str(path) + ext) for ext in (".aria2", ".part", ".xltd"))
            or is_junk_attachment_path(str(path))
            or any(k and k.casefold() in str(path).casefold() for k in cfg.exclude_path_keywords)):
        raise ValueError("临时文件、附属视频或受保护路径，未执行压缩")
    identity = file_identity(path, stopped)
    if not identity or not identity[0]:
        raise ValueError("文件为空或不存在")
    if direct:
        if (row.get("kind") != "direct" or Path(row["src"]) != path
                or row.get("review_stamp") != identity[:4]):
            raise ValueError("独立压缩目标与选择时的版本不一致")
    elif (row.get("kind") not in ("matched", "unmatched") or row.get("stage") != "applied"
          or (row.get("library_undo") or {}).get("output_identity") != identity):
        raise ValueError("当前视频与本批入库后的版本不一致，请先核对入库记录")
    return identity


def prepare(cfg, rows, batch_dir, *, direct, cancel, log):
    """Persist exactly the reviewed target list, including explicit reasons for skips."""
    rows = list(rows)
    paths = _paths(rows)
    binaries = media.binaries(cfg)
    items = []
    for row in rows:
        identity = _current(cfg, row, direct, cancel)
        target = Path(row["dst"])
        item = dict(row_id=row["id"], path=str(target), input_identity=identity,
                    input_size=identity[0], saved_bytes=0)
        try:
            if target.suffix.lower() not in {".mp4", ".mkv"}:
                raise media.Unsuitable("仅处理 MP4 或 MKV")
            info = media.probe(binaries, target, cancel)
            item.update(state="planned", reason="CPU 压缩，节省至少 10% 且校验通过才替换", probe=info)
        except media.Unsuitable as exc:
            item.update(state="skipped", reason=str(exc), output_identity=identity, output_size=identity[0])
        log(f"{target.name} · {item['reason']}")
        items.append(item)
    _check(cancel)
    count = sum(item["state"] == "planned" for item in items)
    key = uuid4().hex
    folder = _folder(batch_dir, key, create=True)
    note = (f"本地 CPU 压缩 {count} 项，跳过 {len(rows)-count} 项。H.264 CRF 20，"
            "实际节省至少 10% 且解码校验通过才替换，原件另存备份。"
            if count else "没有适合本地压缩的文件。" + items[0]["reason"])
    plan = dict(id=key, backend="local", state="planned" if count else "skipped",
                direct=bool(direct), paths=paths, tools=binaries, options=dict(media.PROFILE),
                reason=note, items=items)
    write_json_atomic(folder / "plan.json", plan)
    return plan


class _Control:
    """A pause drains the current item. Stop interrupts the current subprocess."""

    def __init__(self, cancel, command, log):
        self.cancel = cancel
        self.command = command
        self.log = log
        self.paused = self.stopped = False

    def poll(self):
        if self.stopped or self.cancel():
            self.stopped = True
            return True
        request = self.command()
        if request == "cancel":
            self.stopped = True
        elif request == "pause" and not self.paused:
            self.paused = True
            self.log("当前文件处理结束后暂停")
        elif request == "resume":
            self.paused = False
        return self.stopped

    def ready(self, progress):
        _check(self.poll)
        if self.paused:
            progress.paused()
            while self.paused:
                _check(self.poll)
                if self.paused:
                    time.sleep(.08)


def _compress_one(cfg, row, item, plan, folder, journal, control, progress):
    target = Path(item["path"])
    stopped = control.poll
    before = _current(cfg, row, plan["direct"], stopped)
    if before != item["input_identity"]:
        raise ValueError("视频在计划后发生变化，请重新核对")
    if item["state"] == "skipped":
        return item.copy()
    if shutil.disk_usage(folder).free < before[0] * 2 or shutil.disk_usage(target.parent).free < before[0]:
        raise OSError("备份或暂存空间不足，保留原片")
    timeout = max(30, int(cfg.ffmpeg_timeout))
    tools = plan["tools"]
    with tempfile.TemporaryDirectory(prefix="encode-", dir=folder) as stage:
        output = Path(stage) / ("encoded" + target.suffix.lower())
        progress.stage("CPU 压缩")
        frames = media.encode(tools, target, output, timeout, stopped)
        _ordinary(output)
        new_size = output.stat().st_size
        if not new_size:
            raise ValueError("FFmpeg 未写入有效产物")
        if new_size * 100 > before[0] * (100 - media.PROFILE["min_save"]):
            if _current(cfg, row, plan["direct"], stopped) != before:
                raise ValueError("压缩期间视频发生变化")
            return dict(item, state="skipped", reason="实际节省不足 10%，保留原片",
                        trial_size=new_size, output_size=before[0], output_identity=before)

        progress.stage("核验轨道与全片解码")
        candidate = file_identity(output, stopped)
        stream_info = media.validate(tools, item["probe"], output, frames, timeout, stopped)
        progress.stage("核对源版本，备份并原位安装")
        if _current(cfg, row, plan["direct"], stopped) != before:
            raise ValueError("压缩期间视频发生变化，未替换原片")
        _check(stopped)
        installed = safe_replace(
            output, target, journal=journal, kind="intake_local_compress",
            session_id=plan["id"], should_stop=stopped, allow_overwrite=True,
            expected_source_hash=candidate[-1], expected_target_hash=before[-1],
        )
        # Publication has a result even if Stop arrived during the final
        # filesystem operation. Preserve it for the caller's reverse-order undo.
        op_id = installed.get("operation_id")
        try:
            if not installed.get("ok"):
                if installed.get("state") == "cancelled":
                    raise InterruptedError("压缩已取消")
                raise ValueError(installed.get("error") or "新文件未安装")
            output_id = file_identity(_ordinary(target))
            backup = _ordinary(Path(installed["backup_path"]))
            backup_id = file_identity(backup)
            if (not output_id or output_id[-1] != candidate[-1]
                    or not backup_id or backup_id[-1] != before[-1]):
                raise ValueError("安装后成片或原件备份不符合计划")
        except (OSError, ValueError) as exc:
            if op_id and installed.get("state") != "cancelled":
                current = file_identity(target)
                if current and current[-1] == candidate[-1]:
                    restored = journal.restore(op_id)
                    if not restored.get("ok"):
                        return dict(item, state="failed", operation_id=op_id,
                                    backup_path=installed.get("backup_path", ""),
                                    reason=f"需人工恢复：{exc}；{restored.get('error', '')}")
            raise
        saved = before[0] - output_id[0]
        return dict(item, state="verified", reason=f"全片解码通过，实测节省 {saved/before[0]:.1%}，已保留原件",
                    output_identity=output_id, output_size=output_id[0], saved_bytes=saved,
                    frames=frames, output_probe=stream_info, backup_path=str(backup),
                    backup_identity=backup_id, operation_id=op_id, plan_id=plan["id"])


def run(cfg, rows, plan, batch_dir, *, direct, reconnect, cancel, log, notify, command):
    rows = list(rows)
    folder = _folder(batch_dir, plan.get("id"))
    original = json.loads(_ordinary(folder / "plan.json").read_text(encoding="utf8"))
    if (plan != original or plan.get("backend") != "local" or plan.get("direct") is not direct
            or plan.get("options") != media.PROFILE or plan["paths"] != _paths(rows)
            or [r["id"] for r in rows] != [it["row_id"] for it in plan["items"]]):
        raise ValueError("本地计划与当前选择不一致，未执行压缩")
    result_path = folder / "result.json"
    if reconnect:
        # A local subprocess is owned by the application and cannot be
        # reattached safely. Read only completed evidence, never start again.
        if not result_path.is_file():
            return dict(state="failed", reason="本地执行没有结束记录，请核对操作日志和备份", items=[])
        result = json.loads(_ordinary(result_path).read_text(encoding="utf8"))
        if result.get("id") != plan["id"] or [i["path"] for i in result["items"]] != plan["paths"]:
            raise ValueError("本地执行记录不完整")
        for item in result["items"]:
            if item["state"] == "verified" and file_identity(_ordinary(Path(item["path"])), cancel) != item["output_identity"]:
                raise ValueError("已压缩文件发生变化，请核对备份")
        return result
    if media.binaries(cfg) != plan["tools"]:
        raise ValueError("本地工具位置已改变，请重新准备计划")
    try:
        with (folder / "claimed").open("x", encoding="ascii") as marker:
            marker.write(plan["id"])
    except FileExistsError as exc:
        raise ValueError("本计划已执行或正在处理，不会重复写入") from exc
    journal = OperationJournal(folder / "operations.sqlite")
    control = _Control(cancel, command, log)
    progress = BatchProgress(len(rows), "本地压缩", notify)
    items = []
    for row, item in zip(rows, plan["items"]):
        try:
            control.ready(progress)
            progress.start(Path(item["path"]).name, phase="检查原片")
            result = _compress_one(cfg, row, item, plan, folder, journal, control, progress)
        except InterruptedError:
            control.stopped = True
            break
        except _FAILURES as exc:
            result = dict(item, state="failed", reason=str(exc)[:300] or "本地压缩失败")
        items.append(result)
        write_json_atomic(folder / f"item-{len(items)}.json", result)
        progress.finish(result["state"] == "verified", skipped=result["state"] == "skipped")
        log(f"{Path(item['path']).name} · {result['reason']}")
    if control.stopped:
        for item in plan["items"][len(items):]:
            items.append(dict(item, state="failed", cancelled=True, reason="已取消，未完成压缩"))
    failures = sum(item["state"] == "failed" for item in items)
    completed = sum(item["state"] == "verified" for item in items)
    state = "cancelled" if control.stopped else "failed" if failures else "completed"
    reason = f"压缩通过 {completed} 项，保留原片 {len(items)-completed-failures} 项，未完成 {failures} 项"
    result = dict(id=plan["id"], state=state, reason=reason, items=items)
    write_json_atomic(result_path, result)
    return result


def rollback_item(cfg, row, batch_dir, *, cancel, log):
    """Only reverse this specific verified transaction, preserving recovered output."""
    item = row.get("compression") or {}
    try:
        _check(cancel)
        folder = _folder(batch_dir, item["plan_id"])
        plan = json.loads(_ordinary(folder / "plan.json").read_text(encoding="utf8"))
        path = _ordinary(Path(row["dst"]))
        index = plan["paths"].index(str(path))
        saved = json.loads(_ordinary(folder / f"item-{index + 1}.json").read_text(encoding="utf8"))
        if (plan["id"] != item["plan_id"] or item["state"] != "verified" or row["id"] != item["row_id"]
                or any(item.get(k) != saved[k] for k in saved)):
            raise ValueError("压缩记录与本批次不一致")
        before = item["input_identity"]
        if plan["direct"]:
            if row.get("review_stamp") != before[:4]:
                raise ValueError("选择记录与压缩前身份不符")
        elif (row.get("library_undo") or {}).get("output_identity") != before:
            raise ValueError("入库后原片与压缩前身份不符")
        journal = OperationJournal(_ordinary(folder / "operations.sqlite"))
        entry = journal.get(item["operation_id"])
        backup = folder / "media-backups" / item["operation_id"] / path.name
        if (not entry or entry.get("kind") != "intake_local_compress"
                or entry.get("session_id") != plan["id"] or entry.get("target") != str(path)
                or entry.get("target_hash") != before[-1]
                or entry.get("source_hash") != item["output_identity"][-1]
                or entry.get("backup_path") != str(backup) or entry.get("move_source")
                or file_identity(_ordinary(backup), cancel) != item["backup_identity"]):
            raise ValueError("原片备份或操作日志与压缩记录不符")
        if entry["state"] != "rolled_back":
            if file_identity(path, cancel) != item["output_identity"]:
                raise ValueError("压缩后视频已改变，拒绝覆盖")
            result = journal.restore(entry["id"], should_stop=cancel)
            if not result.get("ok"):
                raise ValueError(result.get("error") or "恢复失败")
        restored = file_identity(path)
        if not restored or restored[-1] != before[-1]:
            raise ValueError("还原后的内容与压缩前哈希不符")
        log(f"{path.name} · 已恢复压缩前内容并核对哈希")
        return dict(ok=True, state="rolled_back", reason="已恢复原片", output_identity=restored)
    except InterruptedError:
        raise
    except _FAILURES as exc:
        return dict(ok=False, state="failed", reason=str(exc))
