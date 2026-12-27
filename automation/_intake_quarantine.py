"""Only exact, reviewed, attributable duplicates may enter recoverable quarantine."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from automation._intake_yj import ordinary
from automation.plans import file_identity
from utils.file_ops import safe_replace
from utils.video_preflight import download_in_progress, local_input

_CLEARANCE = {"skipped_existing", "skipped_template", "skipped_no_audio", "verified", "approved"}


def _proof(row, batch, cancel):
    comp, verify, undo = row["compression"], row["verification"], row["library_undo"]
    if (
        row.get("stage") != "verified"
        or verify.get("ok") is not True
        or row.get("subtitle", {}).get("state") not in _CLEARANCE
        or comp.get("state") != "verified"
        or verify.get("tag") is not True
        or verify.get("dbsize") is not True
        or not verify.get("dur", 0) > 0
    ):
        raise ValueError("成片、压缩或字幕尚未通过")
    dst = ordinary(row["dst"])
    stamp = file_identity(dst, cancel)
    if (
        not stamp
        or verify["size"] != stamp[0]
        or verify["identity"] != stamp
        or Path(verify["path"]) != dst
        or Path(comp["path"]) != dst
        or comp["output_identity"] != stamp
        or comp["input_identity"] != undo["output_identity"]
        or undo["source_sha256"] != row["source_identity"][-1]
        or comp["input_identity"][-1] != undo["source_sha256"]
        or stamp[-1] == undo["source_sha256"]
    ):
        raise ValueError("本批入库、压缩与校验记录不一致")
    journal = batch / "library-operations.db"
    if (
        Path(undo["journal"]) != journal
        or Path(undo["db_backup"]) != batch / "library-before.db"
        or Path(row["src"]) == dst
        or row["kind"] != "matched"
    ):
        raise ValueError("不是本批原位替换记录")
    (op,) = [o for o in undo["operations"] if o.get("kind") == "intake_video"]
    if (
        Path(op["source"]) != Path(row["src"])
        or Path(op["target"]) != dst
        or op["state"] != "succeeded"
        or op["source_hash"] != undo["source_sha256"]
    ):
        raise ValueError("未找到精确对应的替换记录")
    with closing(sqlite3.connect(ordinary(journal).as_uri() + "?mode=ro", uri=True)) as conn:
        row = conn.execute("SELECT payload FROM operations WHERE id=?", (op["id"],)).fetchone()
        if not row or json.loads(row[0]) != op:
            raise ValueError("无法核对本批入库操作日志")
    return stamp


def cleanup_plan(cfg, rows, batch_dir, *, cancel, log):
    batch = Path(batch_dir)
    protected = {Path(row["dst"]) for row in rows}
    entries = []
    for row in rows:
        if cancel():
            raise InterruptedError("已停止核对清理范围")
        if row.get("kind") != "matched" or row.get("compression", {}).get("state") != "verified":
            continue
        dst = Path(row["dst"])
        candidates = [("source", Path(row["src"]), "同批入库后保留的新片源副本")]
        backup = row["compression"].get("backup_path")
        if isinstance(backup, str) and backup:
            p = Path(backup)
            if p.parent == dst.parent / ".vsm-work" and p.suffix.lower() == ".original":
                candidates.append(("original", p, "映简明确记录的压缩前备份"))
        for kind, p, reason in candidates:
            entry = dict(
                path=str(p),
                size=0,
                safe=False,
                reason="无法核实清理依据",
                kind=kind,
                row_id=row["id"],
                witness=str(dst),
                batch=str(batch),
            )
            try:
                if p in protected or batch in p.parents:
                    raise ValueError("保留成片和内部撤回资料")
                if kind == "source" and row.get("source_registered") is not False:
                    raise ValueError("新片源已登记或尚未核对其库内登记状态，请保留")
                witness = _proof(row, batch, cancel)
                if download_in_progress(ordinary(p)):
                    raise ValueError("下载标记仍在，保留源文件")
                identity = file_identity(ordinary(p), cancel)
                if (
                    not identity
                    or identity[-1] != row["source_identity"][-1]
                    or (kind == "source" and identity != row["source_identity"])
                    or (kind == "original" and identity != row["compression"]["input_identity"])
                ):
                    raise ValueError("源副本身份不符")
                entry.update(
                    size=identity[0],
                    safe=True,
                    reason=reason,
                    identity=identity,
                    output_identity=witness,
                )
            except InterruptedError:
                raise
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
                entry["reason"] = str(exc)
            entries.append(entry)
    log(f"核对 {len(entries)} 项，可移入隔离区 {sum(e['safe'] for e in entries)} 项")
    return entries


def cleanup(cfg, rows, entries, batch_dir, *, cancel, log, before_move=None, after_move=None):
    from config import DATA_DIR

    stats = dict(
        deleted_files=0, freed_bytes=0, quarantined_bytes=0, errors=[], skipped=[], operation_ids=[]
    )
    current = cleanup_plan(cfg, rows, batch_dir, cancel=cancel, log=log)
    approved = {e["path"]: e for e in current if e["safe"]}
    root = Path(DATA_DIR) / "quarantine"
    stopping = False

    def should_stop():
        nonlocal stopping
        stopping = stopping or cancel()
        return stopping

    def during_validation():
        # safe_replace checks should_stop immediately after a successful
        # validator. Latch Stop, but finish the two identity checks honestly:
        # an exception here means failed publication, not a clean cancellation.
        should_stop()
        return False

    for entry in entries:
        if should_stop():
            stats["skipped"].append("操作已停止，剩余原件保留")
            break
        if not isinstance(entry, dict) or approved.pop(entry.get("path", ""), None) != entry:
            stats["skipped"].append("清理依据失效、重复或未通过核对，原件保留")
            continue
        source = Path(entry["path"])

        def verify(_stage):
            return (
                not download_in_progress(source)
                and file_identity(ordinary(entry["witness"]), during_validation) == entry["output_identity"]
                and file_identity(ordinary(source), during_validation) == entry["identity"],
                "源文件或成片已改变",
            )

        if before_move:
            before_move()
        try:
            if not local_input(root.parent):
                raise ValueError("隔离区父目录不安全")
            root.mkdir(exist_ok=True)
            if not local_input(root):
                raise ValueError("隔离区不能使用链接")
            result = safe_replace(
                ordinary(source),
                root / uuid4().hex / source.name,
                move_source=True,
                kind="quarantine",
                expected_source_hash=entry["identity"][-1],
                allow_overwrite=False,
                validator=verify,
                should_stop=should_stop,
            )
        except (ValueError, OSError, sqlite3.Error) as exc:
            if before_move:
                raise
            stats["errors"].append(f"{source.name}：{exc}")
            continue
        if after_move:
            after_move(entry, result)
        if result["state"] == "cancelled":
            stats["skipped"].append("操作已停止，剩余原件保留")
            break
        if not result["ok"]:
            stats["errors"].append(f"{source.name}：{result['error']}")
            continue
        stats["deleted_files"] += 1
        stats["quarantined_bytes"] += entry["size"]
        stats["operation_ids"].append(result["operation_id"])
        log(f"{source.name} 已移入隔离区，可在任务中心恢复")
    return stats
