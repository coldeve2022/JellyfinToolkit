"""One recoverable intake batch per selection. Nothing runs just by opening it."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid

from automation import intake_workflow as recipes, intake_resume as cursor
from utils.file_ops import path_key
from utils.task_progress import BatchProgress

PHASES = {
    "paused": "待续办",
    "paired": "核对清单", "ready": "待压缩", "planned": "确认压缩", "monitor": "重连映简",
    "verify": "复查成片", "subtitles": "字幕复核", "cleanup": "核对清理",
    "done": "已收尾", "attention": "需核对", "rolled_back": "已撤回",
    "filecheck": "文件校验", "inventory": "字幕盘点", "checked": "校验结果",
}
CHECKS = {"filecheck", "inventory"}
STARTS = CHECKS | {"scan", "direct", "workflow"}
# Each tuple is (display name, offer compression, inspect subtitles).
# Matching is always a read-only first step. A library write always keeps verification.
ROUTES = {
    "full": ("入库 → 压缩 → 校验 → 字幕", True, True),
    "original": ("入库 → 校验 → 字幕", False, True),
    "compact": ("入库 → 压缩 → 校验", True, False),
    "verify_only": ("入库 → 校验", False, False),
    "pair": ("只做配对，导出清单", False, False),
}
ACTIONS = {
    "release_monitor": "核对映简结束记录",
    "workflow": "按流程处理", "resume": "继续未完成步骤", "post_inventory": "压缩后盘点字幕",
    "filecheck": "本地文件校验", "inventory": "本地字幕盘点", "route": "调整入库步骤",
    "handoff": "复查缺字幕文件",
    "scan": "扫描与配对", "direct": "检查压缩输入", "choose": "核对候选",
    "apply": "原位入库与打标", "prepare": "准备压缩计划", "compress": "执行压缩",
    "reconnect": "重连映简", "verify": "校验成片与盘点字幕", "generate": "生成待审字幕",
    "approve": "确认字幕", "preview": "核对清理范围", "clean": "移入隔离区",
    "finish": "保留备份并收尾", "rollback": "撤回入库变更", "load": "读取入库批次",
}
WRITES = {"apply", "prepare", "compress", "reconnect", "generate", "approve", "rollback", "clean",
          "release_monitor"}
CLEARANCE = {"skipped_existing", "skipped_template", "skipped_no_audio", "approved", "verified"}
SUB_LABELS = {
    "skipped_existing": "保留已有字幕", "skipped_template": "模板片", "skipped_no_audio": "无音轨或静音",
    "missing": "缺字幕", "review": "需人工复核", "approved": "已确认", "verified": "已核验",
    "failed": "生成失败", "stale": "文件已变化", "only_other": "仅其他语言",
}
KINDS = dict(filecheck="文件校验", inventory="字幕盘点",
             matched="替换旧版", unmatched="新片打标", same="同尺寸跳过", suspected="疑似重复",
             blocked="暂不可处理", direct="单独压缩")


def _dump(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def request_key(inputs, recipe):
    """Match explicit drops only, without enumerating folders on the GUI thread."""
    paths = sorted(set(os.path.normcase(os.path.normpath(str(p))) for p in inputs))
    return hashlib.sha256(_dump([paths, recipes.validate(recipe)]).encode()).hexdigest()


def context(cfg, direct=False):
    # Persist neither raw connection details nor secrets. Theme and tool
    # corrections must not discard a valid reviewed selection.
    fields = () if direct else ("library_source", "server_type", "jellyfin_db_path",
        "jellyfin_data_dir", "jellyfin_user_id", "library_path_mappings", "library_scope_ids",
        "library_scope_paths", "library_scope_source", "library_scope_confirmed", "exclude_path_keywords")
    return hashlib.sha256(_dump([getattr(cfg, k) for k in fields]).encode()).hexdigest()


def tool_context(cfg, backend):
    tools = [cfg.yj_cli, cfg.yj_catalogue, cfg.jellyfin_server] if backend == "yingjian" else [cfg.merge_ffmpeg_path]
    return hashlib.sha256(_dump(tools).encode()).hexdigest()


def stamp():
    return datetime.now().isoformat(timespec="seconds")


def valid_id(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value) is not None


def batch_root():
    from config import DATA_DIR
    return DATA_DIR / "intake"


def monitor_owner():
    try:
        return (batch_root() / "monitor").read_text(encoding="ascii").strip() or "unknown"
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        return "unknown"


def finished_monitor(batch):
    if not batch or batch.get("backend") != "yingjian" or batch.get("inflight"):
        return False
    receipt = batch.get("compression_result") or {}
    return bool(batch.get("remote_terminal") and batch["remote_terminal"] == (batch.get("plan") or {}).get("id")
                and receipt.get("may_be_running") is False
                and receipt.get("state") in {"completed", "failed", "cancelled", "interrupted", "blocked"}
                and batch["phase"] not in {"paired", "ready", "planned", "monitor"}
                and monitor_owner() == batch["id"])


class Store:
    """A checkpoint changes only the affected rows, in the same transaction as the cursor."""

    def __init__(self):
        self.root = batch_root()
        self.path = self.root / "batches.sqlite"

    @contextmanager
    def _open(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=4)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, rev INTEGER, updated TEXT, meta TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS entries(batch TEXT, position INTEGER, data TEXT,"
                       " PRIMARY KEY(batch,position))")
            yield db

    def recent(self, stage=""):
        if not self.path.exists():
            return []
        owner = monitor_owner()
        with self._open() as db:
            result = []
            for key, date, phase, title, direct, backend, inflight, pending, name, partial in db.execute(
                    "SELECT id,updated,json_extract(meta,'$.phase'),json_extract(meta,'$.title'),"
                    "json_extract(meta,'$.direct'),json_extract(meta,'$.backend'),"
                    "json_extract(meta,'$.inflight'),json_extract(meta,'$.pending.action'),"
                    "json_extract(meta,'$.workflow.name'),json_extract(meta,'$.cleanup_pending') "
                    "FROM batches WHERE json_valid(meta) ORDER BY updated DESC,rowid DESC"):
                if not valid_id(key) or phase not in PHASES:
                    continue
                if phase == "planned" and backend == "yingjian" and key == owner:
                    phase = "monitor"
                if stage:
                    stages = set()
                    if inflight or partial:
                        stages.add("paused")
                    if phase == "paused":
                        stages.add("paused")
                        stages.add({"scan": "apply", "direct": "compress", "filecheck": "verify",
                                    "post_inventory": "subtitles", "inventory": "subtitles",
                                    "generate": "subtitles"}.get(pending, pending))
                    elif phase == "monitor":
                        stages.add("compress")
                    elif not inflight:
                        if phase == "paired" and not direct:
                            stages.add("apply")
                        if (phase == "paired" and direct) or phase in ("ready", "planned"):
                            stages.add("compress")
                        if (phase in ("ready", "verify", "checked", "cleanup", "subtitles") or
                                (not direct and phase == "planned" and backend == "local")):
                            stages.add("verify")
                        if phase == "subtitles":
                            stages.add("subtitles")
                        if phase in ("verify", "checked", "subtitles", "cleanup", "attention"):
                            stages.add("finish")
                    if stage not in stages:
                        continue
                result.append((key, date, phase, f"{name} · {title}" if name else title))
            return result

    def unfinished(self, inputs, recipe):
        if not self.path.is_file():
            return None
        with self._open() as db:
            row = db.execute(
                "SELECT id FROM batches WHERE json_valid(meta) "
                "AND json_extract(meta,'$.request_key')=? AND ("
                "json_extract(meta,'$.phase') IN ('paused','monitor') "
                "OR json_extract(meta,'$.cleanup_pending')=1 "
                "OR coalesce(json_extract(meta,'$.inflight'),'') != '') "
                "ORDER BY updated DESC,rowid DESC LIMIT 1",
                (request_key(inputs, recipe),),
            ).fetchone()
            return row[0] if row and valid_id(row[0]) else None

    def load(self, key):
        if not valid_id(key) or not self.path.exists():
            raise ValueError("找不到此资料库中的批次。")
        with self._open() as db:
            db.execute("BEGIN")
            info = db.execute("SELECT meta FROM batches WHERE id=?", (key,)).fetchone()
            if not info:
                raise ValueError("没有对应的入库记录。")
            batch = json.loads(info[0])
            if batch.get("id") != key or batch.get("phase") not in PHASES:
                raise ValueError("批次记录不完整，请保留现场并检查备份。")
            if "workflow" in batch:
                recipe = recipes.validate(batch["workflow"])
                if (batch.get("request_key") != request_key(batch["inputs"], recipe)
                        or batch["route"] != recipes.route_for(recipe)
                        or batch["backend"] != recipe["backend"]
                        or batch["direct"] != (recipes.start_mode(recipe) == "direct")):
                    raise ValueError("批次与保存的步骤不符，请核对原记录。")
            batch["rows"] = [json.loads(r[0]) for r in db.execute(
                "SELECT data FROM entries WHERE batch=? ORDER BY position", (key,))]
            if len(batch["rows"]) != batch["count"]:
                raise ValueError("批次清单不完整，未继续操作。")
            cursor.validate_pending(batch)
            if batch.get("phase") == "paired" and "selection" in batch:
                wanted = set(batch["selection"])
                for row in batch["rows"]:
                    row["selected"] = row["eligible"] and row["id"] in wanted
            # A crash between reserving the writer and recording the cursor
            # must offer status-only reconnect, never a second launch.
            if batch["phase"] == "planned" and batch.get("backend") == "yingjian" and monitor_owner() == key:
                batch["phase"] = "monitor"
            return batch

    def save(self, batch, indices=None):
        key = batch["id"]
        if not valid_id(key):
            raise ValueError("无效的批次标识。")
        rows = batch["rows"]
        rev = batch.get("rev", 0)
        meta = {k: v for k, v in batch.items() if k != "rows"}
        meta.update(rev=rev + 1, updated=stamp(), count=len(rows))
        with self._open() as db:
            values = (meta["rev"], meta["updated"], _dump(meta), key)
            if rev:
                result = db.execute("UPDATE batches SET rev=?,updated=?,meta=? WHERE id=? AND rev=?",
                                    (*values, rev))
                if not result.rowcount:
                    raise RuntimeError("批次已有更新，请重新打开。")
            else:
                db.execute("INSERT INTO batches(rev,updated,meta,id) VALUES(?,?,?,?)", values)
            if rev and len(rows) < batch.get("count", 0):
                db.execute("DELETE FROM entries WHERE batch=? AND position>=?", (key, len(rows)))
            changed = range(len(rows)) if indices is None else indices
            db.executemany("INSERT OR REPLACE INTO entries VALUES (?,?,?)",
                           ((key, i, _dump(rows[i])) for i in changed))
        batch.update(meta)


def summary(batch):
    rows = batch["rows"]
    if batch["phase"] in CHECKS:
        states = [r.get("subtitle", {}).get("state") for r in rows]
        return {"文件": len(rows), "文件通过": sum(r["stage"] == "checked" for r in rows),
                "异常": sum(r["stage"] == "bad" for r in rows), "缺字幕": states.count("missing"),
                "字幕复核": states.count("review")}
    return {
        "文件": len(rows), "已入库": sum(bool(r.get("library_undo")) and r.get("stage") != "rolled_back" for r in rows),
        "压缩通过": sum(r.get("compression", {}).get("state") == "verified" for r in rows),
        "压缩跳过": sum(r.get("compression", {}).get("state") == "skipped" for r in rows),
        "成片通过": sum(r.get("stage") == "verified" for r in rows),
        "待复核": sum(r.get("subtitle", {}).get("state") in ("review", "failed", "missing", "stale") for r in rows),
        "异常": sum(bool(r.get("error")) for r in rows),
    }


def describe(row):
    if row.get("error"):
        return row["error"]
    sub = row.get("subtitle", {})
    if sub:
        return sub.get("reason") or SUB_LABELS.get(sub.get("state"), "待核对")
    comp = row.get("compression", {})
    if comp:
        return comp.get("reason") or ("压缩已核验" if comp.get("state") == "verified" else "保留原片")
    return row.get("reason", "")


def report(batch):
    """Path-free summary for sharing. Full paths remain in the private workspace."""
    title = (PHASES[batch["phase"]] if batch["phase"] in CHECKS else
             "单独压缩" if batch["direct"] else "新片入库 · " + ROUTES[batch.get("route", "full")][0])
    lines = ["# " + title + " · " + batch["id"][:8],
             "", batch["updated"] + " · " + PHASES[batch["phase"]], "",
             "　".join(f"{k} {v}" for k, v in summary(batch).items()), "",
             "| 序号 | 操作 | 成片阶段 | 压缩 | 字幕 |", "|---:|---|---|---|---|"]
    for i, row in enumerate(batch["rows"], 1):
        state = row.get("compression", {}).get("state")
        sub = row.get("subtitle", {}).get("state")
        lines.append(f"| {i} | {KINDS.get(row['kind'], '待核对')} | {stage_label(row)} | "
                     f"{compression_label(state)} | {SUB_LABELS.get(sub, '—')} |")
    if "cleanup_result" in batch:
        stats = batch["cleanup_result"]
        lines.extend(["", f"已隔离 {stats['deleted_files']} 项，仍保留可恢复副本。"])
    saved = sum(max(0, (c.get("input_size") or c.get("old_size") or 0)
                    - (c.get("output_size") or c.get("new_size") or 0))
                for c in (r.get("compression", {}) for r in batch["rows"])
                if c.get("state") == "verified" and not c.get("rolled_back"))
    if saved:
        lines.append(f"成片体积合计减少 {saved / 1048576:.1f} MiB，备份占用空间另计。")
    if batch["phase"] in CHECKS:
        lines.extend(["", "仅检查本地文件，库内记录与播放数据另行核对。"])
    elif batch["phase"] == "done":
        lines.extend(["", "已收尾仅表示用户结束本批次。未校验、已跳过和需要复核的条目不算作通过。"])
    return "\n".join(lines) + "\n"


def stage_label(row):
    return {"candidate": "待核对", "ignored": "保留不动", "applied": "已入库", "direct": "已选", "checked": "文件通过",
            "verified": "通过", "bad": "未通过", "failed": "失败", "rolled_back": "已撤回",
            "processing": "需检查现场"}.get(row.get("stage"), "未执行")


def compression_label(state):
    return {"verified": "已核验", "failed": "失败", "skipped": "保留原片",
            "cancelled": "已取消", "not_requested": "未压缩"}.get(state, "—")


def _direct(inputs, cfg, cancel, log):
    from automation.intake_checks import _files
    rows = []
    for name in _files(cfg, inputs, cancel, log):
        file = Path(name).absolute()
        if (file.suffix.lower() not in (".mp4", ".mkv") or file.is_symlink()
                or any(re.search(r"\.(part|bt\.xltd|qkdownloading|vsm-work|trickplay|tmp|aria2)(?:\.|$)",p,re.I)
                       for p in file.parts)):
            continue
        info = file.stat()
        if not info.st_size:
            continue
        rows.append(dict(id=uuid.uuid4().hex, kind="direct", code="", src=str(file), dst=str(file),
                         src_size=info.st_size, review_stamp=[info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino],
                         eligible=True, selected=True, reason="只压缩本地文件，原片保留备份"))
    return rows


def clearance(batch):
    if not recipes.includes(batch, "cleanup"):
        return []
    if batch["phase"] in CHECKS or batch.get("direct") or not ROUTES[batch.get("route", "full")][2]:
        return []
    return [row for row in batch["rows"] if row.get("stage") == "verified"
            and row.get("verification", {}).get("ok") is True
            and row.get("compression", {}).get("state") == "verified"
            and row.get("subtitle", {}).get("state") in CLEARANCE]


def validate_selection(batch, ids):
    chosen = [r for r in batch["rows"] if r["id"] in ids]
    if not chosen or len(chosen) != len(ids) or not all(r["eligible"] for r in chosen):
        raise ValueError("请重新核对勾选项。")
    if len({path_key(r["dst"]) for r in chosen}) != len(chosen):
        raise ValueError("多个新片指向同一原件，一次只能保留一个候选。")
    for row in chosen:
        if row["kind"] == "direct":
            info = Path(row["src"]).stat()
            if [info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino] != row["review_stamp"]:
                raise ValueError("输入已变动，请重新选择文件。")
    return chosen


class Pipeline:
    """One user command. Re-open the last durable revision before any write."""

    def __init__(self, cfg, *, cancel, log, notify, command):
        self.cfg, self.cancel, self.log = cfg, cancel, log
        self.notify, self.command = notify, command
        self.store = Store()
        self.batch = None
        self.changed = False
        self.problems = []
        self.handoff = []

    def progress(self, percent):
        self.notify(dict(phase=ACTIONS[self.action], detail="", progress=percent))

    def _check(self):
        if self.cancel():
            raise InterruptedError("已停止，已完成的项目有独立记录。")

    def execute(self, action, batch_id, *, revision=0, inputs=(), ids=(), backend="local", index=None,
                route="full", workflow=None):
        from automation import intake_library as lib
        self.action = action
        if not valid_id(batch_id):
            raise ValueError("无效批次。")
        self.folder = self.store.root / batch_id
        if route not in ROUTES:
            raise ValueError("请选择已有的入库流程。")
        if action in STARTS:
            if action == "workflow":
                workflow = recipes.validate(workflow)
                action = recipes.start_mode(workflow)
                route, backend = recipes.route_for(workflow), workflow["backend"]
            elif workflow is not None:
                raise ValueError("请通过流程入口载入模板。")
            if not inputs:
                raise ValueError("请先添加本地文件或目录。")
            direct = action == "direct"
            b = self.batch = dict(id=batch_id, title=Path(inputs[0]).name or "本地文件",
                                  created=stamp(), phase="paused", rows=[], direct=direct,
                                  context=context(self.cfg, direct or action in CHECKS), backend=backend,
                                  inputs=[str(p) for p in inputs], route=route,
                                  pending=dict(action=action, done=0, total=0))
            if workflow is not None:
                b["workflow"] = workflow
                b["request_key"] = request_key(b["inputs"], workflow)
            return self._scan(action)

        b = self.batch = self.store.load(batch_id)
        if action == "load":
            if b.get("inflight"):
                self.log("上次操作未正常结束。请核对现场和备份，未自动重跑。")
            return
        if b["rev"] != revision:
            raise ValueError("批次已变化，请重新审阅清单。")
        if action == "release_monitor":
            if not finished_monitor(b):
                raise ValueError("映简结束凭据与当前监看记录不一致，请核对原任务。")
            (self.store.root / "monitor").unlink()
            self.log("已核对映简结束回执，解除原批次监看。")
            return
        self.resuming = action == "resume"
        if self.resuming:
            action = self.action = cursor.check_resume(b, ids)
            if action in STARTS:
                if b["context"] != context(self.cfg, b["direct"] or action in CHECKS):
                    raise ValueError("扫描范围或用户已改变，请恢复原设置后续办。")
                return self._scan(action)
            if action == "post_inventory":
                return cursor.local_inventory(self)
            b["phase"] = b["pending"]["origin"]
            backend = b["backend"]
        if action == "handoff" and b["phase"] == "inventory":
            return self._handoff(ids)
        if b["phase"] in CHECKS:
            if b["direct"] and action == "rollback":
                b["phase"] = "done"
            else:
                raise ValueError("本地检查记录只供查看。请新建独立的处理批次。")
        if action in WRITES and action != "reconnect" and monitor_owner():
            raise ValueError("映简仍有任务待核对，请先重连原批次。")
        if b["context"] != context(self.cfg, b["direct"]) and action != "reconnect":
            raise ValueError("媒体库来源、观看用户或分析范围已改变，请恢复原设置或重新扫描。")
        phase = b["phase"]
        plan_name = b.get("route", "full")
        if plan_name not in ROUTES:
            raise ValueError("批次的步骤记录无效。")
        _, compress, inventory = ROUTES[plan_name]
        if b.get("workflow"):
            required = {"apply": "apply", "prepare": "compress", "compress": "compress",
                        "generate": "generate", "preview": "cleanup", "clean": "cleanup"}
            if (action == "route" or (action in required and not recipes.includes(b, required[action]))
                    or (action == "prepare" and backend != b["backend"])):
                raise ValueError("此操作与已保存的流程不符，请新建批次。")
        allowed = {
            "paired": {"prepare"} if b["direct"] else {"choose", "route", "apply"},
            "checked": {"verify", "rollback", "finish"},
            "ready": {"prepare", "verify", "rollback"},
            "planned": {"compress", "rollback", "verify", "finish"},
            "monitor": {"reconnect"},
            "verify": {"verify", "rollback", "finish"},
            "subtitles": {"verify", "approve", "generate", "preview", "rollback", "finish"},
            "cleanup": {"clean", "verify", "rollback", "finish"},
            "attention": {"rollback", "finish"},
            "done": {"rollback"},
            "rolled_back": set(),
        }
        if action not in allowed.get(phase, set()) or (b["direct"] and action in {"verify", "apply", "clean"}):
            raise ValueError("当前步骤已变化，请重新核对。")
        if plan_name == "pair" and action not in {"choose", "route"}:
            raise ValueError("只做配对的批次请先调整入库步骤。")
        if not compress and action in {"prepare", "compress"}:
            raise ValueError("此流程保留原画质。")
        if not inventory and action in {"generate", "approve", "clean", "preview"}:
            raise ValueError("此流程保留备份，不执行字幕和隔离操作。")
        if b.get("inflight") and action != "reconnect" and not (self.resuming and action == "compress"):
            raise ValueError("上一步意外中断，请先核对磁盘和操作日志，不自动重试。")
        self._check()
        rows = b["rows"]
        wanted = set(ids)
        chosen = [i for i, r in enumerate(rows) if r["id"] in wanted]
        if action == "route":
            b["route"] = route
            self.store.save(b, [])
        elif action == "choose":
            if len(chosen) != 1 or b["direct"]:
                raise ValueError("请选择一条有候选的记录。")
            i, = chosen
            rows[i] = lib.choose_candidate(self.cfg, rows[i], index, cancel=self.cancel, log=self.log)
            b["selection"] = [r["id"] for r in rows if r["selected"]]
            self.store.save(b, [i])
        elif action == "apply":
            if self.resuming:
                validate_selection(b, [r["id"] for r in rows if r.get("selected")])
            else:
                validate_selection(b, ids)
                self.folder.mkdir(parents=True, exist_ok=True)
                for row in rows:
                    row.update(selected=row["id"] in wanted, stage="candidate" if row["id"] in wanted else "ignored")
            self._each(chosen, self._apply)
            phase = ("ready" if compress else "verify") if any(r["stage"] == "applied" for r in rows) else "attention"
            cursor.finish(b, self.store, phase)
        elif action == "prepare":
            if b["direct"]:
                targets = validate_selection(b, ids)
                for row in rows:
                    row.update(selected=row["id"] in ids, stage="direct" if row["id"] in ids else "ignored")
            else:
                targets = [r for r in rows if r["stage"] == "applied"]
            if not targets:
                raise ValueError("本批没有可压缩的文件。")
            self.folder.mkdir(parents=True, exist_ok=True)
            engine = self._backend(backend)
            options = {"before_enqueue": self._checkpoint} if backend == "yingjian" else {}
            plan = engine.prepare(self.cfg, targets, self.folder, direct=b["direct"],
                                  cancel=self.cancel, log=self.log, **options)
            if plan.get("state") not in ("planned", "skipped"):
                raise ValueError(plan.get("reason") or "未取得有效计划")
            b.update(backend=backend, plan=plan, tool_context=tool_context(self.cfg, backend), inflight="")
            if plan["state"] == "skipped":
                for row in targets:
                    row["compression"] = dict(state="skipped", reason=plan.get("reason", "无适合的候选"))
                b["phase"] = "done" if b["direct"] else "verify"
            else:
                b["phase"] = "planned"
            if b["phase"] == "done" and b["direct"]:
                return cursor.local_inventory(self)
            self.store.save(b)
        elif action in ("compress", "reconnect"):
            self._compress(action == "reconnect")
        elif action == "verify":
            if phase == "planned" and b["backend"] == "yingjian":
                raise ValueError("请先在映简核对已创建的计划。")
            targets = [i for i, r in enumerate(rows) if r.get("library_undo") and r["stage"] not in
                       ("failed", "rolled_back") and r.get("compression", {}).get("state") in
                       (None, "verified", "skipped", "not_requested")]
            if not targets:
                raise ValueError("没有可校验的成片。请先核对出错项目。")
            b.update(phase="verify", cleanup_entries=[], cleanup_pending=False)
            if inventory:
                from automation._subtitle_inventory import DirectoryIndex
                self._subtitle_index = DirectoryIndex(self.cfg, self.cancel)
            self._each(targets, self._verify)
            valid = [rows[i] for i in targets if rows[i]["stage"] == "verified"]
            if valid and inventory:
                b["phase"] = "subtitles"
            elif valid:
                b["phase"] = "checked"
            cursor.finish(b, self.store, b["phase"] if b["phase"] != "paused" else "verify")
        elif action in ("generate", "approve"):
            if ((not chosen and not self.resuming) or len(chosen) != len(ids)
                    or (action == "approve" and len(chosen) != 1)):
                raise ValueError("请核对字幕清单，每次仅确认一条字幕。")
            self._each(chosen, self._subtitle)
            cursor.finish(b, self.store, "subtitles")
        elif action == "preview":
            from automation import intake_compression as comp
            targets = clearance(b)
            if not targets:
                raise ValueError("没有同时通过压缩、成片校验和字幕复核的条目。")
            entries = comp.cleanup_plan(self.cfg, targets, self.folder, cancel=self.cancel, log=self.log)
            b.update(phase="cleanup", cleanup_entries=entries)
            self.store.save(b, [])
        elif action == "clean":
            from automation import intake_compression as comp
            targets = clearance(b)
            if not targets or not any(e["safe"] for e in b["cleanup_entries"]):
                raise ValueError("没有经核对的清理目标。")
            self._revalidate(targets)
            self.changed = True
            entries = [e for e in b["cleanup_entries"] if e.get("safe")]
            stats = b.setdefault("cleanup_result", dict(deleted_files=0, freed_bytes=0, quarantined_bytes=0,
                                                        errors=[], skipped=[], operation_ids=[]))
            b["cleanup_pending"] = True
            self.store.save(b, [])

            def record(entry, outcome):
                if outcome["ok"]:
                    stats["operation_ids"].append(outcome["operation_id"])
                    stats["deleted_files"] += 1
                    stats["quarantined_bytes"] += entry["size"]
                    b["cleanup_entries"].remove(entry)
                elif outcome["state"] != "cancelled":
                    raise ValueError("隔离写入需要核对。请先查任务中心的文件恢复记录。" + outcome["error"])
                b["inflight"] = ""
                if not any(e["safe"] for e in b["cleanup_entries"]):
                    b.update(phase="done", cleanup_pending=False)
                self.store.save(b, [])

            result = comp.cleanup(self.cfg, targets, entries, self.folder, cancel=self.cancel, log=self.log,
                                  before_move=self._checkpoint, after_move=record)
            if self.cancel() and b["cleanup_pending"]:
                raise InterruptedError("隔离已停止，已保存完成记录。可核对剩余副本后继续。")
            if result["errors"] or result["skipped"]:
                self.problems.append("有项目未隔离，请查看记录。")
                stats.update(errors=result["errors"], skipped=result["skipped"])
            else:
                stats.update(errors=[], skipped=[])
            self.store.save(b, [])
        elif action == "rollback":
            if b.get("cleanup_result", {}).get("deleted_files"):
                from utils.file_ops import OperationJournal
                operations = b["cleanup_result"].get("operation_ids", [])
                journal = OperationJournal()
                if (len(operations) != b["cleanup_result"]["deleted_files"]
                        or not all((journal.get(k) or {}).get("state") == "rolled_back" for k in operations)):
                    raise ValueError("已有文件被隔离，请先从任务中心核对和恢复。")
            targets = [i for i, r in enumerate(rows) if r["stage"] != "rolled_back" and
                       (r.get("library_undo") or r.get("compression", {}).get("operation_id"))]
            self._each(targets[::-1], self._rollback)
            cursor.finish(b, self.store, "attention" if self.problems else "rolled_back")
        elif action == "finish":
            b["phase"] = "done"
            b.pop("cleanup_pending", None)
            self.store.save(b, [])

    def _scan(self, action):
        from automation import intake_checks, intake_library
        b = self.batch
        inputs = b["inputs"]
        state = cursor.ScanCursor(b, self.store, self.cfg, action)
        if not b.get("rev") and b.get("workflow"):
            self.store.save(b)
        try:
            if action in CHECKS:
                rows = intake_checks.scan(
                    self.cfg, inputs, subtitles=action == "inventory", cancel=self.cancel,
                    log=self.log, notify=self.notify, cached=state.cached, on_item=state.record)
            elif action == "scan":
                rows = intake_library.scan(
                    self.cfg, inputs, cancel=self.cancel, log=self.log, progress=self.progress,
                    cached=state.cached, on_item=state.record)
            else:
                rows = _direct(inputs, self.cfg, self.cancel, self.log)
            self._check()
        except InterruptedError:
            state.flush()
            if not b.get("rev"):
                self.store.save(b)
            raise
        if not rows:
            raise ValueError("没有可检查的完整视频。请核对路径、格式、下载状态及排除规则。")
        if len({r["id"] for r in rows}) != len(rows):
            raise ValueError("输入存在重复记录，请核对后再试。")
        for row in rows:
            row.setdefault("stage", "candidate")
        b["rows"] = rows
        cursor.finish(b, self.store, action if action in CHECKS else "paired")
        self.problems.extend(r["error"] for r in rows if r.get("error"))
        if action not in CHECKS:
            self.log("只读扫描完成。可处理 %d / %d 项。" % (sum(r["eligible"] for r in rows), len(rows)))

    def _handoff(self, ids):
        """Re-probe selected missing files, including embedded tracks, before queueing."""
        from automation.intake_checks import scan
        wanted = set(ids)
        original = {r.get("check_id", r["id"]): r for r in self.batch["rows"] if r["id"] in wanted
                    and r["stage"] == "checked" and r.get("subtitle", {}).get("state") == "missing"}
        if not original or len(original) != len(ids):
            raise ValueError("请重新选择已确认缺字幕的视频。")
        current = scan(self.cfg, [r["src"] for r in original.values()], subtitles=True,
                       cancel=self.cancel, log=self.log, notify=self.notify)
        self._check()
        if ({r["id"] for r in current} != set(original) or any(
                r["stage"] != "checked" or r["subtitle"]["state"] != "missing"
                or r["review_stamp"] != original[r["id"]].get(
                    "inventory_stamp", original[r["id"]]["review_stamp"]) for r in current)):
            raise ValueError("视频或字幕已变化，请重新盘点后再转交。")
        self.handoff = [r["src"] for r in current]

    def _checkpoint(self, row=None):
        self.batch["inflight"] = self.action + (":" + row["id"] if row else "")
        self.store.save(self.batch, [])

    def _each(self, indices, function):
        b = self.batch
        if self.resuming:
            pending = b["pending"]
            b["phase"] = "paused"
            indices = [i for i, r in enumerate(b["rows"]) if r.get("_todo") == self.action]
            if self.action == "rollback":
                indices.reverse()
            if pending["failed"]:
                self.problems.append(f"上次有 {pending['failed']} 项失败，请核对记录。")
        else:
            if not indices:
                raise ValueError("请先选择可处理的项目。")
            if self.action == "approve":
                # A cancelled human review returns to the candidate. A crash
                # during installation still leaves the individual write guard.
                pending = dict(total=1, done=0, failed=0)
            else:
                pending = cursor.begin(b, self.store, self.action, indices, origin=b["phase"])
        progress = BatchProgress(pending["total"], ACTIONS[self.action], self.notify)
        progress.success = pending["done"] - pending["failed"]
        progress.failed = pending["failed"]
        for i in indices:
            self._check()
            row = b["rows"][i]
            progress.start(Path(row["src"]).name)
            if self.action in WRITES:
                self._checkpoint(row)
            try:
                function(row)
                row.pop("error", None)
            except InterruptedError:
                b["inflight"] = ""
                self.store.save(b, [i])
                raise
            except Exception as exc:
                pending["failed"] += 1
                if self.action == "apply":
                    row["stage"] = "failed"
                row["error"] = str(exc) or type(exc).__name__
                self.problems.append(row["error"])
            b["inflight"] = ""
            row.pop("_todo", None)
            pending["done"] += 1
            self.store.save(b, [i])
            progress.finish(not row.get("error"))
            self.log(f"{Path(row['src']).name} · {describe(row)}")

    def _apply(self, row):
        from automation import intake_library as lib
        self.changed = True
        row.update(lib.apply_item(self.cfg, row, self.folder, cancel=self.cancel, log=self.log))
        if not row.get("library_undo"):
            raise ValueError("没有收到可还原的入库记录。")
        row.update(stage="applied", reason="已备份原件并核对条目与用户记录")

    def _verify(self, row):
        from automation import intake_library as lib
        sub = row.get("subtitle") or {}
        if sub.get("operation_id") and row.get("verification", {}).get("ok") is True:
            # Older batches predate the separate installation receipt.
            sub.setdefault("install_verification", dict(row["verification"]))
        # A failed or interrupted recheck supersedes the previous pass.
        row.update(stage="bad", verification={})
        result = lib.verify_item(self.cfg, row, cancel=self.cancel, log=self.log)
        row.update(verification=result, stage="verified" if result.get("ok") is True else "bad",
                   reason=result.get("reason") or "成片已核验")
        if row["stage"] != "verified":
            raise ValueError(result.get("reason") or "未通过成片校验")
        if ROUTES[self.batch.get("route", "full")][2]:
            from automation import intake_subtitles as subs
            # Persist the verification and its subtitle evidence together. A
            # restart can therefore continue with the next whole video.
            try:
                evidence = subs.inspect(self.cfg, [row], cancel=self.cancel, log=lambda _: None,
                                        progress=lambda _: None, index=self._subtitle_index)
                row["subtitle"] = evidence[row["id"]]
            except Exception:
                row.update(stage="bad", verification={})
                raise

    def _revalidate(self, rows):
        from automation import intake_library as lib, intake_subtitles as subs
        found = subs.inspect(self.cfg, rows, cancel=self.cancel, log=self.log, progress=lambda _: None)
        for row in rows:
            result = lib.verify_item(self.cfg, row, cancel=self.cancel, log=self.log)
            if (not result.get("ok") or result["identity"] != row["verification"]["identity"]
                    or found[row["id"]].get("state") not in CLEARANCE
                    or found[row["id"]].get("subtitle_identity") != row["subtitle"].get("subtitle_identity")):
                raise ValueError("成片、媒体库或字幕已改变，保留备份。请重新校验。")

    def _subtitle(self, row):
        from automation import intake_subtitles as subs
        previous = row.get("subtitle", {})
        if row["stage"] != "verified":
            raise ValueError("请先完成成片校验。")
        if self.action == "approve":
            if not previous.get("can_review"):
                raise ValueError("没有可确认的有效字幕。")
            self.changed = True
            func = subs.review_item
        else:
            if previous.get("state") not in ("missing", "failed"):
                raise ValueError("未确认缺失，不会覆盖已有字幕。")
            func = subs.generate_item
        result = func(self.cfg, row, self.folder, cancel=self.cancel, log=self.log)
        row["subtitle"] = result
        if result.get("state") in ("failed", "stale") or (
            self.action == "approve" and result.get("state") != "approved"
        ):
            raise ValueError(result.get("reason") or "字幕未通过复核")

    def _rollback(self, row):
        from automation import intake_library as lib, intake_subtitles as subs
        c = row.get("compression", {})
        if c.get("state") == "verified" and self.batch["backend"] == "yingjian":
            raise ValueError("请先使用映简的原片备份核对压缩恢复，再核对入库记录。")
        if row.get("library_undo"):
            lib.check_rollback(self.cfg, row, self.folder, cancel=self.cancel, log=self.log)
        self.changed = True
        if row.get("subtitle", {}).get("operation_id"):
            result = subs.rollback_item(self.cfg, row, self.folder, cancel=self.cancel, log=self.log)
            if not result.get("ok"):
                raise ValueError(result.get("reason") or "撤回字幕失败")
            row["subtitle"] = result
        if c.get("state") == "verified" and not c.get("rolled_back"):
            from automation import intake_local as local
            result = local.rollback_item(self.cfg, row, self.folder, cancel=self.cancel, log=self.log)
            if result and result.get("ok") is False:
                raise ValueError(result.get("reason") or "恢复压缩前文件失败")
            c["rolled_back"] = True
        if row.get("library_undo"):
            lib.rollback_item(self.cfg, row, self.folder, cancel=self.cancel, log=self.log)
        row.update(stage="rolled_back", reason="本次入库已撤回")

    @staticmethod
    def _backend(name):
        if name == "yingjian":
            from automation import intake_compression
            return intake_compression
        if name == "local":
            from automation import intake_local
            return intake_local
        raise ValueError("压缩方式无效")

    def _compress(self, reconnect):
        b = self.batch
        engine = self._backend(b["backend"])
        if b["tool_context"] != tool_context(self.cfg, b["backend"]):
            raise ValueError("压缩工具或服务地址已改变。请恢复生成计划时的设置。")
        rows = [r for r in b["rows"] if r["stage"] in ("applied", "direct")]
        external = b["backend"] == "yingjian"
        marker = self.store.root / "monitor"
        if external:
            if reconnect and monitor_owner() not in ("", b["id"]):
                raise ValueError("请先处理其他映简批次。")
            if not reconnect or not marker.exists():
                with marker.open("x", encoding="ascii") as stream:
                    stream.write(b["id"])
            b["phase"] = "monitor"
            self._checkpoint()
            self.changed = True

        def begin_local():
            # Tool and plan checks are read-only. Record the write guard only
            # once they pass, under the local plan's exclusive lock.
            b["phase"] = "paused"
            if not self.resuming:
                b["pending"] = dict(action="compress", origin="planned", done=0, total=len(rows))
            self._checkpoint()
            self.changed = True

        offsets = {path_key(row["dst"]): i for i, row in enumerate(b["rows"])
                   if row["stage"] in ("applied", "direct")}

        def checkpoint_item(item):
            i = offsets[path_key(item["path"])]
            row = b["rows"][i]
            previous = row.get("compression", {}).get("state")
            row["compression"] = dict(item)
            if item.get("state") in ("verified", "skipped"):
                row.pop("error", None)
                if previous not in ("verified", "skipped"):
                    b["pending"]["done"] += 1
            else:
                row["error"] = item.get("reason") or "此项尚未完成"
            self.store.save(b, [i])

        options = {} if external else dict(resume=self.resuming, on_item=checkpoint_item,
                                            before_start=begin_local)
        result = engine.run(self.cfg, rows, b["plan"], self.folder, direct=b["direct"],
                            reconnect=reconnect, cancel=self.cancel, log=self.log,
                            notify=self.notify, command=self.command, **options)
        b["compression_result"] = {k: v for k, v in result.items() if k != "items"}
        state = result.get("state")
        if not external and (result.get("resumable") or result.get("blocked")):
            b["pending"]["blocked"] = bool(result.get("blocked"))
            b["inflight"] = "compress" if result.get("blocked") else ""
            self.store.save(b)
            if self.cancel() or state in ("cancelled", "interrupted"):
                raise InterruptedError("压缩已停止，已保存逐项进度。")
            self.problems.append(result.get("reason") or "压缩未全部完成，请核对记录。")
            return
        if external and (result.get("may_be_running") or state in ("paused", "running")
                         or (state == "interrupted" and result.get("may_be_running") is not False)):
            self.store.save(b, [])
            raise InterruptedError("停止了本地监看。映简可能仍在运行，请重连核对。")
        if external and state == "planned":
            b.update(phase="planned", inflight="")
        else:
            by_path = {path_key(x["path"]): x for x in result.get("items", ()) if x.get("path")}
            for row in rows:
                row["compression"] = c = by_path.get(path_key(row["dst"]), {})
                if c.get("state") not in ("verified", "skipped"):
                    row["error"] = c.get("reason") or "没有收到已核验的压缩结果。"
                    row["stage"] = "failed"
                    self.problems.append(row["error"])
                else:
                    row.pop("error", None)
            ok = state == "completed" and not self.problems
            if not ok:
                self.problems.append(result.get("reason") or "压缩没有全部完成，请核对保留的备份。")
            b.update(inflight="", phase=("done" if b["direct"] else "verify") if ok else "attention")
        b.pop("pending", None)
        if external and state != "planned" and result.get("may_be_running") is False:
            b["remote_terminal"] = b["plan"]["id"]
        follow = (b["phase"] == "done" and b["direct"] and b.get("workflow")
                  and recipes.includes(b, "subtitles"))
        if follow:
            # If the process stops here the only remaining stage is read-only.
            cursor.begin(b, self.store, "post_inventory", [i for i in offsets.values()], origin="done")
        else:
            self.store.save(b)
        if external and monitor_owner() == b["id"]:
            marker.unlink()
        if follow:
            cursor.local_inventory(self)
