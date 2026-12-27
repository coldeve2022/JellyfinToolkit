"""Durable cursors: the batch owns its definition, row IDs and completed effects."""
from __future__ import annotations

from pathlib import Path
import time

from automation import intake_workflow as recipes

READS = {"scan", "direct", "filecheck", "inventory", "verify", "post_inventory"}
PER_ITEM = {"apply", "verify", "generate", "rollback"}
ORIGINS = {
    "apply": {"paired"}, "compress": {"planned"}, "verify": {"verify"},
    "generate": {"subtitles"}, "post_inventory": {"done"},
    "rollback": {"ready", "planned", "verify", "subtitles", "cleanup", "checked", "done", "attention"},
}


def validate_pending(batch):
    p = batch.get("pending")
    if batch["phase"] != "paused":
        if p is not None:
            raise ValueError("批次阶段与待办记录不符。")
        return
    invalid = ValueError("中断记录不完整，请核对批次和备份。")
    if not isinstance(p, dict) or not isinstance(p.get("action"), str):
        raise invalid
    action = p["action"]
    if action not in READS | PER_ITEM | {"compress"}:
        raise invalid
    if (action in ORIGINS and (not isinstance(p.get("origin"), str) or p["origin"] not in ORIGINS[action])):
        raise invalid
    if any(type(p.get(k)) is not int for k in ("total", "done")) or not 0 <= p["done"] <= p["total"]:
        raise invalid
    if action in PER_ITEM | {"post_inventory"}:
        if type(p.get("failed")) is not int or not 0 <= p["failed"] <= p["done"]:
            raise invalid
        if len(pending_rows(batch)) != p["total"] - p["done"]:
            raise invalid
    if action in {"filecheck", "inventory", "direct", "scan"}:
        recipe = batch.get("workflow")
        if (recipe and recipes.start_mode(recipe) != action) or bool(batch["direct"]) != (action == "direct"):
            raise invalid
    if action == "post_inventory" and (not batch.get("direct") or not batch.get("workflow")):
        raise invalid


def pending_rows(batch):
    pending = batch.get("pending") or {}
    return [row for row in batch["rows"] if row.get("_todo") == pending.get("action") and row.get("_todo")]


def resumable(batch):
    pending = batch.get("pending") or {}
    action = pending.get("action")
    if batch["phase"] != "paused":
        return False
    if action == "compress":
        return batch.get("backend") == "local" and not pending.get("blocked") and (
            batch.get("inflight", "") in ("", "compress"))
    return action in READS | PER_ITEM and not batch.get("inflight")


def begin(batch, store, action, indices, *, origin):
    # Only the compact counts live in metadata. A row and its cursor transition
    # are written in a single transaction, including when the process is killed.
    pending = dict(action=action, origin=origin, total=len(indices), done=0, failed=0)
    for i in indices:
        batch["rows"][i]["_todo"] = action
    batch.update(phase="paused", pending=pending)
    store.save(batch)
    return pending


def finish(batch, store, phase):
    batch.pop("pending", None)
    batch["phase"] = phase
    store.save(batch)


def database_stamp(cfg):
    from automation import _intake_db
    try:
        path = Path(_intake_db.database(cfg))
        result = []
        for file in (path, Path(str(path) + "-wal")):
            try:
                info = file.stat()
                result.append([info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino])
            except FileNotFoundError:
                result.append(None)
        return result
    except (OSError, ValueError, RuntimeError):
        return None


class ScanCursor:
    """Checkpoint read-only discovery in small groups, including on a polite stop."""

    def __init__(self, batch, store, cfg, mode):
        self.batch, self.store = batch, store
        self.pending = batch["pending"]
        self.cached = {r["src"]: r for r in batch["rows"]}
        if mode == "scan":
            stamp = database_stamp(cfg)
            if not stamp or stamp != self.pending.get("database_stamp"):
                self.cached.clear()
            self.pending["database_stamp"] = stamp
        self.pos = 0
        self.last = time.monotonic()
        self.changes = []

    def record(self, row, total):
        rows = self.batch["rows"]
        i = self.pos
        row.setdefault("stage", "candidate")
        if i < len(rows):
            rows[i] = row
        else:
            rows.append(row)
        self.pos += 1
        self.changes.append(i)
        self.pending.update(total=total, done=self.pos)
        if len(self.changes) >= 32 or time.monotonic() - self.last >= 0.45:
            self.flush()

    def flush(self):
        if self.changes:
            self.store.save(self.batch, self.changes)
            self.changes.clear()
            self.last = time.monotonic()


def local_inventory(pipe):
    """Attach observations to the original rows so the compression undo survives."""
    from automation import intake_checks
    batch = pipe.batch
    active = [i for i, r in enumerate(batch["rows"])
              if r.get("compression", {}).get("state") in {"verified", "skipped"}]
    if not active or not batch.get("workflow") or not recipes.includes(batch, "subtitles"):
        finish(batch, pipe.store, "done")
        return
    if not batch.get("pending"):
        begin(batch, pipe.store, "post_inventory", active, origin="done")
    pending = batch["pending"]
    indices = {Path(batch["rows"][i]["dst"]): i for i in active}
    paths = [str(p) for p, i in indices.items() if batch["rows"][i].get("_todo")]
    if paths:
        def save(result, _total):
            i = indices[Path(result["src"])]
            row = batch["rows"][i]
            comp = row.get("compression", {})
            expected = (comp.get("output_identity") if comp.get("state") == "verified"
                        else comp.get("input_identity") or row.get("review_stamp"))
            if not expected or expected[:4] != result.get("review_stamp"):
                raise ValueError("压缩后文件已变化，已停止转交。请先核对成片。")
            row.update(stage=result["stage"], subtitle=result["subtitle"], reason=result["reason"],
                       inventory_stamp=result.get("review_stamp"), inventory_size=result["src_size"],
                       check_id=result["id"])
            if result.get("error"):
                row["error"] = result["error"]
                pending["failed"] += 1
            row.pop("_todo", None)
            pending["done"] += 1
            pipe.store.save(batch, [i])

        intake_checks.scan(pipe.cfg, paths, subtitles=True, cancel=pipe.cancel, log=pipe.log,
                           notify=pipe.notify, on_item=save)
        pipe._check()
    if pending_rows(batch):
        raise ValueError("仍有压缩目标缺失或已变化，请核对文件后继续。")
    pipe.problems.extend(row["error"] for row in batch["rows"] if row.get("error"))
    finish(batch, pipe.store, "inventory")


def check_resume(batch, ids):
    if not resumable(batch):
        raise ValueError("上次写入结果尚未确认，请核对日志和备份。")
    p = batch["pending"]
    action = p["action"]
    if action in PER_ITEM:
        rows = pending_rows(batch)
        expected = {r["id"] for r in rows}
        if p["total"] != p["done"] + len(expected) or len(rows) != len(expected):
            raise ValueError("剩余清单不完整，请保留原件。")
        if action in {"apply", "generate", "rollback"} and (len(ids) != len(rows) or set(ids) != expected):
            raise ValueError("请重新审阅剩余清单。")
        if action == "apply" and any(not r["selected"] or not r["eligible"] or r.get("library_undo")
                                     or r["stage"] != "candidate" for r in rows):
            raise ValueError("入库清单与已核对范围不符。")
    return action
