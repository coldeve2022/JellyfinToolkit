"""One recoverable intake batch per selection. Nothing runs just by opening it."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import uuid

from utils.file_ops import path_key
from utils.task_progress import BatchProgress

PHASES = {
    "paired": "核对清单", "ready": "待压缩", "planned": "确认压缩", "monitor": "重连映简",
    "verify": "复查成片", "subtitles": "字幕复核", "cleanup": "核对清理",
    "done": "已收尾", "attention": "需核对", "rolled_back": "已撤回",
    "filecheck": "文件校验", "inventory": "字幕盘点", "checked": "校验结果",
}
CHECKS = {"filecheck", "inventory"}
STARTS = CHECKS | {"scan", "direct"}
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
    "filecheck": "本地文件校验", "inventory": "本地字幕盘点", "route": "调整入库步骤",
    "handoff": "复查缺字幕文件",
    "scan": "扫描与配对", "direct": "检查压缩输入", "choose": "核对候选",
    "apply": "原位入库与打标", "prepare": "准备压缩计划", "compress": "执行压缩",
    "reconnect": "重连映简", "verify": "校验成片与盘点字幕", "generate": "生成待审字幕",
    "approve": "确认字幕", "preview": "核对清理范围", "clean": "移入隔离区",
    "finish": "保留备份并收尾", "rollback": "撤回入库变更", "load": "读取入库批次",
}
WRITES = {"apply", "prepare", "compress", "reconnect", "generate", "approve", "rollback", "clean"}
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
            for key, date, phase, title, direct, backend, inflight in db.execute(
                    "SELECT id,updated,json_extract(meta,'$.phase'),json_extract(meta,'$.title'),"
                    "json_extract(meta,'$.direct'),json_extract(meta,'$.backend'),"
                    "json_extract(meta,'$.inflight') "
                    "FROM batches ORDER BY updated DESC,rowid DESC"):
                if not valid_id(key) or phase not in PHASES:
                    continue
                if phase == "planned" and backend == "yingjian" and key == owner:
                    phase = "monitor"
                if stage:
                    stages = set()
                    if phase == "monitor":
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
                result.append((key, date, phase, title))
            return result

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
            batch["rows"] = [json.loads(r[0]) for r in db.execute(
                "SELECT data FROM entries WHERE batch=? ORDER BY position", (key,))]
            if len(batch["rows"]) != batch["count"]:
                raise ValueError("批次清单不完整，未继续操作。")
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
    from utils.file_scan import iter_media_files
    rows = []
    for name in iter_media_files(inputs, cfg.video_extensions, cfg.exclude_path_keywords, cancel, log):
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
                route="full"):
        from automation import intake_library as lib
        self.action = action
        if not valid_id(batch_id):
            raise ValueError("无效批次。")
        self.folder = self.store.root / batch_id
        if route not in ROUTES:
            raise ValueError("请选择已有的入库流程。")
        if action in CHECKS:
            from automation.intake_checks import scan
            rows = scan(self.cfg, inputs, subtitles=action == "inventory", cancel=self.cancel,
                        log=self.log, notify=self.notify)
            self._check()
            if not rows:
                raise ValueError("没有可检查的本地视频。请核对下载状态、路径和排除规则。")
            self.batch = dict(id=batch_id, title=Path(inputs[0]).name or "本地文件",
                              created=stamp(), phase=action, rows=rows, direct=False,
                              context=context(self.cfg, True), inputs=list(inputs))
            self.store.save(self.batch)
            self.problems.extend(r["error"] for r in rows if r.get("error"))
            return
        if action in ("scan", "direct"):
            direct = action == "direct"
            rows = (_direct(inputs, self.cfg, self.cancel, self.log) if direct else
                    lib.scan(self.cfg, inputs, cancel=self.cancel, log=self.log, progress=self.progress))
            self._check()
            if not rows:
                raise ValueError("没有可识别的完整视频。请核对文件格式、大小、下载状态和排除规则。")
            if len({r["id"] for r in rows}) != len(rows):
                raise ValueError("输入存在重复记录，请核对后再试。")
            for row in rows:
                row.update(stage="candidate")
            self.batch = dict(id=batch_id, title=Path(inputs[0]).name or "本地文件",
                              created=stamp(), phase="paired", rows=rows, direct=direct,
                              context=context(self.cfg, direct), backend=backend, inputs=list(inputs),
                              route="full" if direct else route)
            self.store.save(self.batch)
            self.log("只读扫描完成。可处理 %d / %d 项。" % (sum(r["eligible"] for r in rows), len(rows)))
            return

        b = self.batch = self.store.load(batch_id)
        if action == "load":
            if b.get("inflight"):
                self.log("上次操作未正常结束。请核对现场和备份，未自动重跑。")
            return
        if b["rev"] != revision:
            raise ValueError("批次已变化，请重新审阅清单。")
        if action == "handoff" and b["phase"] == "inventory":
            return self._handoff(ids)
        if b["phase"] in CHECKS:
            raise ValueError("本地检查记录只供查看。请新建独立的处理批次。")
        if b["context"] != context(self.cfg, b["direct"]) and action != "reconnect":
            raise ValueError("媒体库来源、观看用户或分析范围已改变，请恢复原设置或重新扫描。")
        phase = b["phase"]
        plan_name = b.get("route", "full")
        if plan_name not in ROUTES:
            raise ValueError("批次的步骤记录无效。")
        _, compress, inventory = ROUTES[plan_name]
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
        if action not in allowed[phase] or (b["direct"] and action in {"verify", "apply", "clean"}):
            raise ValueError("当前步骤已变化，请重新核对。")
        if plan_name == "pair" and action not in {"choose", "route"}:
            raise ValueError("只做配对的批次请先调整入库步骤。")
        if not compress and action in {"prepare", "compress"}:
            raise ValueError("此流程保留原画质。")
        if not inventory and action in {"generate", "approve", "clean", "preview"}:
            raise ValueError("此流程保留备份，不执行字幕和隔离操作。")
        if b.get("inflight") and action != "reconnect":
            raise ValueError("上一步意外中断，请先核对磁盘和操作日志，不自动重试。")
        self._check()
        rows = b["rows"]
        chosen = [i for i, r in enumerate(rows) if r["id"] in ids]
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
            validate_selection(b, ids)
            self.folder.mkdir(parents=True, exist_ok=True)
            for row in rows:
                row.update(selected=row["id"] in ids, stage="candidate" if row["id"] in ids else "ignored")
            b["phase"] = "attention"
            self.store.save(b)
            try:
                self._each(chosen, self._apply)
            finally:
                if not b.get("inflight"):
                    if any(r["stage"] == "applied" for r in rows):
                        b["phase"] = "ready" if compress else "verify"
                    self.store.save(b, [])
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
            plan = engine.prepare(self.cfg, targets, self.folder, direct=b["direct"], cancel=self.cancel, log=self.log)
            if plan.get("state") not in ("planned", "skipped"):
                raise ValueError(plan.get("reason") or "未取得有效计划")
            b.update(backend=backend, plan=plan, tool_context=tool_context(self.cfg, backend))
            if plan["state"] == "skipped":
                for row in targets:
                    row["compression"] = dict(state="skipped", reason=plan.get("reason", "无适合的候选"))
                b["phase"] = "done" if b["direct"] else "verify"
            else:
                b["phase"] = "planned"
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
            b.update(phase="verify", cleanup_entries=[])
            self.store.save(b, [])
            self._each(targets, self._verify)
            valid = [rows[i] for i in targets if rows[i]["stage"] == "verified"]
            if valid and inventory:
                from automation import intake_subtitles as subs
                self._check()
                found = subs.inspect(self.cfg, valid, cancel=self.cancel, log=self.log, progress=lambda _: None)
                self._check()
                for row in valid:
                    row["subtitle"] = found[row["id"]]
                b["phase"] = "subtitles"
            elif valid:
                b["phase"] = "checked"
            self.store.save(b)
        elif action in ("generate", "approve"):
            if not chosen or len(chosen) != len(ids) or (action == "approve" and len(chosen) != 1):
                raise ValueError("请核对字幕清单，每次仅确认一条字幕。")
            self._each(chosen, self._subtitle)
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
            self._checkpoint()
            self.changed = True
            result = comp.cleanup(self.cfg, targets, [e for e in b["cleanup_entries"] if e.get("safe")], self.folder,
                                  cancel=self.cancel, log=self.log)
            if result.get("errors") or result.get("skipped"):
                self.problems.append("有项目未隔离，请查看记录。")
            b.update(phase="done", cleanup_result=result, inflight="")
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
            b["phase"] = "attention" if self.problems else "rolled_back"
            self.store.save(b, [])
        elif action == "finish":
            b["phase"] = "done"
            self.store.save(b, [])

    def _handoff(self, ids):
        """Re-probe selected missing files, including embedded tracks, before queueing."""
        from automation.intake_checks import scan
        wanted = set(ids)
        original = {r["id"]: r for r in self.batch["rows"] if r["id"] in wanted
                    and r["stage"] == "checked" and r.get("subtitle", {}).get("state") == "missing"}
        if not original or len(original) != len(ids):
            raise ValueError("请重新选择已确认缺字幕的视频。")
        current = scan(self.cfg, [r["src"] for r in original.values()], subtitles=True,
                       cancel=self.cancel, log=self.log, notify=self.notify)
        self._check()
        if ({r["id"] for r in current} != wanted or any(
                r["stage"] != "checked" or r["subtitle"]["state"] != "missing"
                or r["review_stamp"] != original[r["id"]]["review_stamp"] for r in current)):
            raise ValueError("视频或字幕已变化，请重新盘点后再转交。")
        self.handoff = [r["src"] for r in current]

    def _checkpoint(self, row=None):
        self.batch["inflight"] = self.action + (":" + row["id"] if row else "")
        self.store.save(self.batch, [])

    def _each(self, indices, function):
        if not indices:
            raise ValueError("请先选择可处理的项目。")
        progress = BatchProgress(len(indices), ACTIONS[self.action], self.notify)
        b = self.batch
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
                if self.action == "apply":
                    row["stage"] = "failed"
                row["error"] = str(exc) or type(exc).__name__
                self.problems.append(row["error"])
            b["inflight"] = ""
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
        else:
            b["phase"] = "attention"
        self._checkpoint()
        self.changed = True
        result = engine.run(self.cfg, rows, b["plan"], self.folder, direct=b["direct"],
                            reconnect=reconnect, cancel=self.cancel, log=self.log,
                            notify=self.notify, command=self.command)
        b["compression_result"] = {k: v for k, v in result.items() if k != "items"}
        state = result.get("state")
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
            ok = state == "completed" and not self.problems
            if not ok:
                self.problems.append(result.get("reason") or "压缩没有全部完成，请核对保留的备份。")
            b.update(inflight="", phase=("done" if b["direct"] else "verify") if ok else "attention")
        self.store.save(b)
        if external and monitor_owner() == b["id"]:
            marker.unlink()
