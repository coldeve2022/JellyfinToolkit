"""Reviewed CPU compression of final local files only.

The original stays installed until stream checks, decoding, the savings gate
and file identities all agree. Each replacement has its own reversible journal
entry, independent of the library database and of external compression tools.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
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
from utils.profile_lock import ProfileLock
from utils.task_progress import BatchProgress
from utils.video_preflight import download_in_progress, local_input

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
                 "operations.sqlite-shm", "operations.sqlite-wal", "result.json", "claimed", ".profile.lock"):
        child = folder / name
        if os.path.lexists(child):
            if name == "media-backups":
                if not local_input(child) or not child.is_dir():
                    raise ValueError("压缩备份目录包含链接或不可用路径")
            else:
                _ordinary(child)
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


def _target(cfg, row):
    path = _ordinary(Path(row["dst"]))
    if (any(p.casefold() in {".vsm-work", "quarantine", "media-backups", "_merged_originals"}
            or p.casefold().startswith(".toolkit-") or _TEMP.search(p) for p in path.parts)
            or download_in_progress(path)
            or is_junk_attachment_path(str(path))
            or any(k and k.casefold() in str(path).casefold() for k in cfg.exclude_path_keywords)):
        raise ValueError("临时文件、附属视频或受保护路径，未执行压缩")
    return path


def _authorize(row, direct, path, identity):
    if not identity or len(identity) != 5 or not identity[0]:
        raise ValueError("文件为空或不存在")
    if direct:
        if (row.get("kind") != "direct" or Path(row["src"]) != path
                or row.get("review_stamp") != identity[:4]):
            raise ValueError("独立压缩目标与选择时的版本不一致")
    elif (row.get("kind") not in ("matched", "unmatched") or row.get("stage") != "applied"
          or (row.get("library_undo") or {}).get("output_identity") != identity):
        raise ValueError("当前视频与本批入库后的版本不一致，请先核对入库记录")


def _current(cfg, row, direct, stopped):
    _check(stopped)
    path = _target(cfg, row)
    identity = file_identity(path, stopped)
    _authorize(row, direct, path, identity)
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
        staged = None

        def validate(path):
            nonlocal staged
            staged = path
            info = _target(cfg, row).stat()
            return [info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino] == before[:4]

        def before_commit():
            # Once the stage has been renamed, finish recording this item.
            # A post-commit cancellation would otherwise restore an identical
            # copy with a different inode and lose the approved source identity.
            return (staged is None or staged.exists()) and stopped()

        installed = safe_replace(
            output, target, journal=journal, kind="intake_local_compress",
            session_id=plan["id"], should_stop=before_commit, allow_overwrite=True, validator=validate,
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


def _read(path):
    data = json.loads(_ordinary(path).read_text(encoding="utf8"))
    if not isinstance(data, dict):
        raise ValueError("本地压缩记录格式异常")
    return data


def _session(folder, plan, resume, before_start):
    """The durable claim binds this version of the plan to a specific journal.

    ProfileLock handles liveness separately. Its OS lock is released even after
    unclean exit, while the claim permanently rules out a second fresh start.
    """
    marker, db = folder / "claimed", folder / "operations.sqlite"
    if resume:
        if not marker.is_file() or not db.is_file() or not db.stat().st_size:
            raise ValueError("缺少原压缩执行记录，不能确认上次写入状态")
    elif any(p.name not in ("plan.json", ".profile.lock") for p in folder.iterdir()):
        raise ValueError("本计划已执行或包含其他记录，不能重复启动")
    if not resume:
        if before_start:
            before_start()
        journal = OperationJournal(db)
    info = _ordinary(db).stat()
    proof = dict(version=1, plan=plan["id"], digest=file_identity(_ordinary(folder / "plan.json"))[-1],
                 journal=[info.st_dev, info.st_ino])
    if resume:
        try:
            same = _read(marker) == proof
        except ValueError:
            same = False  # An older one-shot claim cannot prove safe restart.
        if not same:
            raise ValueError("原压缩计划或操作日志已变化，拒绝继续")
        # OperationJournal normally creates an absent table. Never let recovery
        # turn a damaged or truncated journal into an apparently empty one.
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            if (conn.execute("PRAGMA quick_check").fetchone() != ("ok",)
                    or not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                        "AND name='operations'").fetchone()):
                raise ValueError("压缩操作日志不完整，不能确认上次写入状态")
        if before_start:
            before_start()
        return OperationJournal(db)
    write_json_atomic(marker, proof)
    return journal


def _operation(folder, plan, item, entry, cancel):
    path = Path(item["path"])
    op_id = item.get("operation_id")
    if not isinstance(op_id, str) or not re.fullmatch("[a-f0-9]{32}", op_id):
        raise ValueError("压缩操作编号无效")
    if any(not isinstance(item.get(k), list) or len(item[k]) != 5
           for k in ("input_identity", "output_identity", "backup_identity")):
        raise ValueError("缺少压缩前后或原片备份的完整记录")
    backup = folder / "media-backups" / op_id / path.name
    if (not entry or entry.get("id") != op_id or entry.get("kind") != "intake_local_compress"
            or entry.get("session_id") != plan["id"] or item.get("plan_id") != plan["id"]
            or entry.get("target") != str(path) or entry.get("target_existed") is not True
            or entry.get("target_hash") != item["input_identity"][-1]
            or entry.get("source_hash") != item["output_identity"][-1]
            or entry.get("backup_path") != str(backup) or item.get("backup_path") != str(backup)
            or entry.get("move_source") or item["backup_identity"][-1] != entry["target_hash"]
            or file_identity(_ordinary(backup), cancel) != item["backup_identity"]):
        raise ValueError("原片备份或操作日志与压缩记录不符")


def _recover(cfg, rows, plan, folder, journal, control, progress):
    """Verify the entire selection *before* encoding any further video.

    Only a durable receipt plus a successful transaction proves publication.
    In particular, a staged file or a successful encoder exit is not a receipt.
    """
    progress.stage("核对上次记录、成片与原件备份")
    entries = {}
    paths = set(plan["paths"])
    for entry in journal.all():
        _check(control.poll)
        path = entry.get("target")
        if (entry.get("kind") != "intake_local_compress" or entry.get("session_id") != plan["id"]
                or path not in paths):
            raise ValueError("本批操作日志包含无法归属的写入")
        if entry["state"] == "cancelled":
            continue  # safe_replace stopped before publishing; source is checked below.
        if entry["state"] != "succeeded" or path in entries:
            raise ValueError("存在中断、撤回或重复的写入记录，请核对操作日志")
        entries[path] = entry
    receipts = {}
    last = folder / "result.json"
    report = _read(last) if os.path.lexists(last) else None
    if report is not None and (report.get("id") != plan["id"] or report.get("blocked")
                               or [r.get("path") for r in report.get("items", ())] != plan["paths"]):
        raise ValueError("上次执行结果异常，请先核对原片、备份和操作日志")
    for i, (row, planned) in enumerate(zip(rows, plan["items"])):
        control.ready(progress)
        progress.stage(f"复核原件与备份 · 第 {i+1}/{len(rows)} 项")
        path = _target(cfg, row)
        before = planned["input_identity"]
        _authorize(row, plan["direct"], path, before)
        name = folder / f"item-{i+1}.json"
        item = _read(name) if os.path.lexists(name) else {}
        for previous in (row.get("compression") or {}, report["items"][i] if report else {}):
            if (previous.get("operation_id") or previous.get("state") in ("verified", "skipped")) and previous != item:
                raise ValueError("批次中的压缩结果与本地记录不一致")
        if item and (any(item.get(k) != planned[k] for k in ("path", "row_id", "input_identity"))
                     or item.get("state") not in ("verified", "skipped", "failed")):
            raise ValueError("已保存的压缩项目与原计划不一致")
        entry = entries.get(str(path))
        if item.get("state") == "verified":
            if planned["state"] != "planned" or not entry:
                raise ValueError("缺少已替换文件的操作日志")
            _operation(folder, plan, item, entry, control.poll)
            expected = item["output_identity"]
            receipts[i] = item
        else:
            if entry or item.get("operation_id"):
                raise ValueError("写入记录缺少对应的完成凭据，请人工核对，不能重做")
            if item.get("state") == "skipped":
                if item.get("output_identity") != before:
                    raise ValueError("跳过记录中的原件身份异常")
                receipts[i] = item
            expected = before
        if file_identity(path, control.poll) != expected:
            raise ValueError(f"{path.name} 已变化，不能继续本计划")
    return receipts


def run(cfg, rows, plan, batch_dir, *, direct, reconnect, cancel, log, notify, command,
        resume=False, on_item=None, before_start=None):
    rows = list(rows)
    folder = _folder(batch_dir, plan.get("id"))
    original = _read(folder / "plan.json")
    if (plan != original or plan.get("backend") != "local" or plan.get("direct") is not direct
            or plan.get("options") != media.PROFILE or plan["paths"] != _paths(rows)
            or [r["id"] for r in rows] != [it["row_id"] for it in plan["items"]]):
        raise ValueError("本地计划与当前选择不一致，未执行压缩")
    result_path = folder / "result.json"
    if reconnect and resume:
        raise ValueError("只读回查和继续执行不能同时使用")
    if reconnect:
        # A local subprocess is owned by the application and cannot be
        # reattached safely. Read only completed evidence, never start again.
        if not result_path.is_file():
            return dict(state="failed", reason="本地执行没有结束记录，请核对操作日志和备份", items=[])
        result = _read(result_path)
        if result.get("id") != plan["id"] or [i["path"] for i in result["items"]] != plan["paths"]:
            raise ValueError("本地执行记录不完整")
        for i, item in enumerate(result["items"], 1):
            if item["state"] not in ("verified", "skipped"):
                continue
            if (item != _read(folder / f"item-{i}.json")
                    or file_identity(_ordinary(Path(item["path"])), cancel) != item["output_identity"]):
                raise ValueError("已处理文件或记录发生变化，请核对备份")
            if item["state"] == "verified":
                db = _ordinary(folder / "operations.sqlite")
                with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                    match = conn.execute("SELECT payload FROM operations WHERE id=? AND state='succeeded'",
                                         (item["operation_id"],)).fetchone()
                _operation(folder, plan, item, json.loads(match[0]) if match else None, cancel)
        return result
    if media.binaries(cfg) != plan["tools"]:
        raise ValueError("本地工具位置已改变，请重新准备计划")
    with ProfileLock(folder):
        journal = _session(folder, plan, resume, before_start)
        return _execute(cfg, rows, plan, folder, journal, resume, cancel, log, notify, command, on_item)


def _execute(cfg, rows, plan, folder, journal, resume, cancel, log, notify, command, on_item):
    control = _Control(cancel, command, log)
    progress = BatchProgress(len(rows), "本地压缩", notify)
    cached = _recover(cfg, rows, plan, folder, journal, control, progress) if resume else {}
    items = [cached.get(i) for i in range(len(rows))]
    blocked = False
    for i, result in cached.items():
        progress.start(Path(result["path"]).name, phase="沿用已核对的处理结果")
        if on_item:
            on_item(deepcopy(result))
        progress.finish(result["state"] == "verified", skipped=result["state"] == "skipped", cached=True)
    if cached:
        log(f"已重新核对 {len(cached)} 项，继续剩余 {len(rows)-len(cached)} 项，不重复压缩")
    for i, (row, item) in enumerate(zip(rows, plan["items"])):
        if i in cached:
            continue
        try:
            control.ready(progress)
            progress.start(Path(item["path"]).name, phase="检查原片")
            result = _compress_one(cfg, row, item, plan, folder, journal, control, progress)
        except InterruptedError:
            control.stopped = True
            break
        except _FAILURES as exc:
            result = dict(item, state="failed", reason=str(exc)[:300] or "本地压缩失败")
        if result["state"] == "failed":
            try:
                blocked = (bool(result.get("operation_id"))
                           or any(e["target"] == item["path"] and e["state"] != "cancelled"
                                  for e in journal.all())
                           or _current(cfg, row, plan["direct"], control.poll) != item["input_identity"])
            except InterruptedError:
                control.stopped = True
                break
            except _FAILURES:
                blocked = True
        items[i] = result
        write_json_atomic(folder / f"item-{i+1}.json", result)
        if on_item:
            on_item(deepcopy(result))
        progress.finish(result["state"] == "verified", skipped=result["state"] == "skipped")
        log(f"{Path(item['path']).name} · {result['reason']}")
        if blocked:
            break
    for i, item in enumerate(plan["items"]):
        if items[i] is None:
            items[i] = dict(item, state="failed", cancelled=control.stopped,
                            reason="已取消，未完成压缩" if control.stopped else "前项需人工核对，未执行")
    failures = sum(item["state"] == "failed" for item in items)
    completed = sum(item["state"] == "verified" for item in items)
    state = "cancelled" if control.stopped else "failed" if failures else "completed"
    reason = f"压缩通过 {completed} 项，保留原片 {len(items)-completed-failures} 项，未完成 {failures} 项"
    if blocked:
        reason += "。存在原件或写入异常，请核对日志和备份"
    result = dict(id=plan["id"], state=state, reason=reason, items=items, blocked=blocked,
                  resumable=not blocked and state != "completed")
    write_json_atomic(folder / "result.json", result)
    return result


def rollback_item(cfg, row, batch_dir, *, cancel, log):
    """Only reverse this specific verified transaction, preserving recovered output."""
    item = row.get("compression") or {}
    try:
        _check(cancel)
        folder = _folder(batch_dir, item["plan_id"])
        with ProfileLock(folder):
            return _restore(row, item, folder, cancel, log)
    except InterruptedError:
        raise
    except _FAILURES as exc:
        return dict(ok=False, state="failed", reason=str(exc))


def _restore(row, item, folder, cancel, log):
    plan = _read(folder / "plan.json")
    path = _ordinary(Path(row["dst"]))
    index = plan["paths"].index(str(path))
    saved = _read(folder / f"item-{index + 1}.json")
    if (plan["id"] != item["plan_id"] or item["state"] != "verified" or row["id"] != item["row_id"]
            or item.get("path") != str(path)
            or plan["items"][index]["input_identity"] != item.get("input_identity")
            or saved.get("operation_id") != item.get("operation_id")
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
    _operation(folder, plan, item, entry, cancel)
    if entry["state"] not in ("succeeded", "rolled_back", "partial"):
        raise ValueError("操作日志未确认安装，请人工核对")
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
