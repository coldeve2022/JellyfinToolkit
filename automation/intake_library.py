"""Native intake. Only reviewed local EF items can cross the write boundary."""

from collections import Counter, defaultdict
import hashlib
import math
import os
from pathlib import Path
import re
import sqlite3
from xml.etree import ElementTree as ET

from automation import _intake_db as db
from automation.plans import file_identity, write_json_atomic
from utils import file_ops, library_source
from utils.library import detect_cd, is_junk_attachment_path
from utils.media_types import normalize_exts
from utils.merge import probe_part
from utils.tools import resolve_tool
from utils.video_preflight import download_in_progress, local_input

_ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error)
_TEMP = (
    ".vsm-work",
    ".trickplay",
    ".part",
    ".bt.xltd",
    ".qkdownloading",
    ".tmp",
    ".aria2",
    ".downloading",
    ".bak_",
    "$recycle.bin",
    "system volume information",
    "_merged_originals",
    "media-backups",
    "社 區 最 新",
    "台湾uu",
    "996gg",
)
_PREFIX = re.compile(r"^(?:www\.98t\.la@|98t@|4k688\.com@|489155\.com@|avfan10\.com@)+", re.I)
_CODE = re.compile(r"(?<![A-Z0-9])([A-Z]{2,8})[-_ .]?(\d{2,5})(?!\d)")


def _code(path):
    name = (
        _PREFIX.sub("", Path(path).stem)
        .upper()
        .replace("[LTX]", " ")
        .replace("（有水印）", " ")
        .replace("(水印)", " ")
    )
    codes = {
        f"{family}-{int(number)}"
        for family, number in _CODE.findall(name)
        if family not in {"PPV", "FC", "HEVC", "AVC", "HDR"}
    }
    return next(iter(codes)) if len(codes) == 1 and "FC2" not in name else ""


def _check(cancel):
    if cancel():
        raise InterruptedError("已停止")


def _regular(p):
    if ".." in p.parts or not local_input(p) or not p.is_file() or p.stat().st_nlink != 1:
        raise ValueError(f"文件缺失、非本地、链接或多重硬链接，未授权操作：{p}")


def _unsafe(cfg, p):
    low = str(p).casefold()
    return ".." in p.parts or any(
        s and s.casefold() in low for s in (*_TEMP, *cfg.exclude_path_keywords)
    )


def _video(cfg, p):
    if (
        _unsafe(cfg, p)
        or is_junk_attachment_path(str(p))
        or p.suffix.lower() not in normalize_exts(cfg.video_extensions)
    ):
        raise ValueError("临时文件、附属媒体或路径已排除")
    if detect_cd(p.stem)[1] or re.search(r"(?i)(^|[-_. ])(?:part|disc|disk)\s*\d+", p.stem):
        raise ValueError("分卷请使用合并或版本管理")
    _regular(p)
    if download_in_progress(p):
        raise ValueError("下载尚未完成，请在下载结束后重新配对")


def _files(cfg, inputs, cancel, log):
    found = {}
    for raw in inputs:
        _check(cancel)
        root = Path(raw).absolute()
        if _unsafe(cfg, root) or not local_input(root) or not root.is_dir():
            found[root] = None
            continue
        for folder, dirs, files in os.walk(root, onerror=lambda e: log(f"跳过不可读目录：{e}")):
            _check(cancel)
            dirs[:] = sorted(
                name
                for name in dirs
                if not _unsafe(cfg, Path(folder) / name) and local_input(Path(folder) / name)
            )
            for name in sorted(files):
                p = Path(folder) / name
                if p.suffix.lower() in normalize_exts(cfg.video_extensions) and not _unsafe(cfg, p):
                    found[p] = None
    return list(found)


def _probe(cfg, p):
    tool = resolve_tool("ffprobe", configured_path=cfg.merge_ffmpeg_path)
    if not tool:
        raise ValueError("需要 ffprobe 才可核验成片")
    info = probe_part(tool, str(p), local_only=True)
    if (
        not info.ok
        or not info.video_codec
        or min(info.width, info.height) <= 0
        or not math.isfinite(info.duration)
        or info.duration <= 0
    ):
        raise ValueError(f"无法确认有效视频流：{info.error or p}")
    return info


def _quality(p, size, info):
    if info.duration < 300:
        raise ValueError("时长不足 300 秒")
    width = 512 * 1024
    samples = []
    with p.open("rb") as f:
        for pct in (0.02, 0.18, 0.36, 0.55, 0.74, 0.93):
            f.seek(max(0, min(int(size * pct), size - width)))
            b = f.read(width)
            samples.append(1 - b.count(0) / len(b) if b else 0)
    if min(samples) <= 0.02:
        raise ValueError("六点抽样非零字节比例不足，疑似占位或下载未完成")
    return round(min(samples), 4)


def _nfos(cfg, p, cancel):
    result = {}
    for f in dict.fromkeys((p.with_suffix(".nfo"), p.with_name("movie.nfo"))):
        if not os.path.lexists(f):
            continue
        _regular(f)
        if f.name.lower() == "movie.nfo" and any(
            x != p and x.suffix.lower() in normalize_exts(cfg.video_extensions)
            for x in p.parent.iterdir()
        ):
            raise ValueError("目录有多个视频，共用 movie.nfo 的归属不明确")
        if f.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("NFO 文件过大，请手工检查")
        identity = file_identity(f, cancel)
        text = f.read_bytes().decode("utf-8")
        if "<!DOCTYPE" in text.upper():
            raise ValueError("不支持包含 DTD 的 NFO")
        try:
            root = ET.fromstring(text)
        except ET.ParseError as e:
            raise ValueError(f"NFO 解析失败：{e}") from e
        if root.tag not in {"movie", "episodedetails", "musicvideo"} or not text.rstrip().endswith(
            f"</{root.tag}>"
        ):
            raise ValueError("NFO 根节点不支持安全注入")
        missing = [
            key
            for key in ("tag", "genre")
            if not any((x.text or "").strip() == db.TAG for x in root.findall(key))
        ]
        new = None
        if missing:
            pos = text.rindex(f"</{root.tag}>")
            added = "".join(f"  <{k}>{db.TAG}</{k}>\n" for k in missing)
            new = (text[:pos] + added + text[pos:]).replace("\r\n", "\n")
        result[str(f)] = (identity, new)
    return result


def _snapshot(nfos):
    return {path: values[0] for path, values in nfos.items()}


def _index(cfg, path, con, cancel, roots=None):
    by_code = defaultdict(list)
    by_path = defaultdict(list)
    # An out-of-scope item may still own the download. Never offer it for
    # replacement or return its metadata, but retain the source during cleanup.
    registered = set()
    for (raw,) in con.execute("SELECT Path FROM BaseItems WHERE Path IS NOT NULL"):
        _check(cancel)
        mapped = library_source.map_media_path(raw, cfg.library_path_mappings)
        if mapped:
            registered.add(Path(mapped))
    for item in db.catalog(con, path, cfg, cancel, roots):
        p = Path(item["path"])
        by_path[p].append(item)
        code = _code(p)
        if code:
            by_code[code].append(item)
    return by_code, by_path, registered


def _assess(cfg, path, con, index, p, cancel, choice=None):
    code = _code(p)
    row = dict(
        id=hashlib.sha256(os.path.normcase(str(p)).encode()).hexdigest()[:24],
        src=str(p),
        dst=str(p),
        code=code,
        kind="blocked",
        item_id="",
        eligible=False,
        selected=False,
        candidates=[],
        reason="",
        src_size=0,
        old_size=0,
        src_duration=0,
        old_duration=0,
        src_codec="",
        old_codec="",
    )
    try:
        _check(cancel)
        _video(cfg, p)
        row["src_size"] = p.stat().st_size
        if not code:
            raise ValueError("未识别唯一编号，请手动核对")
        if row["src_size"] < cfg.min_video_size_mb * 1024 * 1024:
            raise ValueError("文件小于设置的正片体积下限")
        if con is None:
            raise ValueError(str(path))
        row["database"] = str(path)
        row["database_id"] = [path.stat().st_dev, path.stat().st_ino]
        row["source_identity"] = file_identity(p, cancel)
        probe = _probe(cfg, p)
        row.update(src_duration=probe.duration, src_codec=probe.video_codec)
        _quality(p, row["src_size"], probe)
        by_code, by_path, registered = index
        row["source_registered"] = p in registered
        candidates = sorted(
            (r for r in by_code[code] if Path(r["path"]) != p),
            key=lambda r: (r["path"], r["item_id"]),
        )
        row["candidates"] = candidates
        if len(candidates) > 1 and choice is None:
            return dict(row, kind="suspected", reason="同编号多个候选，请明确选择旧条目")
        if choice is not None and (type(choice) is not int or not 0 <= choice < len(candidates)):
            raise ValueError("候选列表已变化，请重新扫描")
        if not candidates and not by_path[p]:
            return dict(
                row, kind="unmatched", reason="无旧版且新片尚未入库，请在 Jellyfin 扫描后重试"
            )
        item = candidates[choice if choice is not None else 0] if candidates else by_path[p][0]
        target = Path(item["path"])
        row.update(dst=str(target), db_path=item["db_path"], item_id=item["item_id"], choice=choice)
        if len(by_path[target]) != 1:
            raise ValueError("目标路径对应多个条目，请先排除重复记录或路径映射")
        _video(cfg, target)
        row["db_state"] = db.read(con, row)[0]
        if item["size"] != target.stat().st_size:
            raise ValueError("目标文件与库内 Size 不符，请先重扫")
        if candidates:
            if os.path.samefile(p, target):
                raise ValueError("源文件和旧条目为同一文件")
            row["old_size"] = target.stat().st_size
            if abs(row["old_size"] - row["src_size"]) < 1024:
                return dict(row, kind="same", reason="与现有文件体积相差不足 1 KiB，已跳过")
            if p.suffix.casefold() != target.suffix.casefold():
                return dict(row, kind="suspected", reason="容器扩展名不同，请交版本管理处理")
            row["target_identity"] = file_identity(target, cancel)
            old = _probe(cfg, target)
            row.update(old_duration=old.duration, old_codec=old.video_codec)
            diff = abs(probe.duration - old.duration)
            if old.video_codec.lower() in {"hevc", "h265"} and diff <= 1:
                return dict(row, kind="suspected", reason="旧版已是 HEVC 且时长一致，疑似重复")
            if diff > max(probe.duration, old.duration) * 0.5:
                return dict(row, kind="suspected", reason="时长相差超过 50%，请核对版本")
        else:
            row["target_identity"] = row["source_identity"]
        nfos = _nfos(cfg, target, cancel)
        row["nfos"] = _snapshot(nfos)
        if not candidates and row["db_state"]["tag"] and not any(v[1] for v in nfos.values()):
            return dict(row, kind="same", reason="原路径已有双标签，无需重复操作")
        return dict(
            row,
            kind="matched" if candidates else "unmatched",
            eligible=True,
            selected=not (candidates and row["source_registered"]),
            reason="源片另有库记录，请手动确认替换；不隔离源片"
            if candidates and row["source_registered"]
            else "保留旧条目原路径、ID 与用户数据"
            if candidates
            else "已入库新片，仅补标签和类型",
        )
    except InterruptedError:
        raise
    except _ERRORS as e:
        return dict(row, reason=str(e))


def scan(cfg, inputs, *, cancel, log, progress, cached=None, on_item=None):
    paths = _files(cfg, [inputs] if isinstance(inputs, (str, Path)) else inputs, cancel, log)
    rows = []
    try:
        path = db.database(cfg)
        with db.connect(path) as con:
            index = _index(cfg, path, con, cancel)
            for i, p in enumerate(paths):
                _check(cancel)
                prior = (cached or {}).get(str(p))
                # Reuse only if both the watched paths and the library are unchanged.
                # apply_item always re-reads the complete evidence before any write.
                item = prior if prior and _unchanged(prior, path) else _assess(cfg, path, con, index, p, cancel)
                rows.append(item)
                if on_item:
                    on_item(item, len(paths))
                progress(int((i + 1) * 100 / len(paths)))
    except InterruptedError:
        raise
    except _ERRORS as e:
        if rows:
            raise
        log(str(e))
        rows = [_assess(cfg, e, None, None, p, cancel) for p in paths]
    codes = Counter(r["code"] for r in rows)
    digests = Counter(r["source_identity"][-1] for r in rows if r.get("source_identity"))
    for row in rows:
        if row.get("source_identity") and (
            codes[row["code"]] > 1 or digests[row["source_identity"][-1]] > 1
        ):
            row.update(
                kind="suspected",
                reason="多个输入编号或内容重复，请单独审阅",
                eligible=False,
                selected=False,
                candidates=[],
            )
    progress(100)
    return rows


def _unchanged(row, database):
    if not row.get("eligible") or row.get("database") != str(database):
        return False
    try:
        for name, field in (("src", "source_identity"), ("dst", "target_identity")):
            if name == "dst" and row["src"] == row["dst"]:
                continue
            p = Path(row[name])
            _regular(p)
            s = p.stat()
            if download_in_progress(p) or row[field][:4] != [s.st_size, s.st_mtime_ns, s.st_dev, s.st_ino]:
                return False
        return True
    except (OSError, KeyError, TypeError, ValueError):
        return False


def choose_candidate(cfg, row, index, *, cancel, log):
    if row.get("library_undo") or not 0 <= index < len(row["candidates"]):
        raise ValueError("不能更改该候选")
    path = db.database(cfg)
    with db.connect(path) as con:
        fresh = _assess(
            cfg, path, con, _index(cfg, path, con, cancel), Path(row["src"]), cancel, index
        )
    if any(
        fresh.get(k) != row.get(k)
        for k in ("database", "database_id", "source_identity", "candidates", "id")
    ):
        raise ValueError("候选或输入已变化，请重新扫描")
    log(fresh["reason"])
    return {**row, **fresh}


def _bound(cfg, row, cancel):
    _check(cancel)
    path = db.database(cfg)
    if (
        str(path) != row["database"]
        or [path.stat().st_dev, path.stat().st_ino] != row["database_id"]
    ):
        raise ValueError("数据库身份与扫描时不一致")
    return path


def _target(cfg, path, con, row, cancel, roots=None):
    _, scoped, registered = _index(cfg, path, con, cancel, roots)
    items = scoped[Path(row["dst"])]
    if (
        len(items) != 1
        or items[0]["item_id"] != row["item_id"]
        or items[0]["db_path"] != row["db_path"]
    ):
        raise ValueError("Item ID、路径、映射或库范围已发生变化")
    _video(cfg, Path(row["dst"]))
    return Path(row["src"]) in registered


def _batch(batch_dir):
    batch = Path(batch_dir)
    if not batch.exists() and local_input(batch.parent):
        batch.mkdir()
    if ".." in batch.parts or not local_input(batch) or not batch.is_dir():
        raise ValueError("批次目录不可用或包含链接")
    for name in ("media-backups", "library-operations.db", "library-before.db"):
        p = batch / name
        if os.path.lexists(p) and not local_input(p):
            raise ValueError("备份路径包含链接")
    return batch


def _record(result, journal, operations):
    entry = journal.get(result["operation_id"]) if result.get("operation_id") else None
    if entry and (
        result["ok"]
        or (
            entry["state"] in {"staged", "failed", "committed", "partial"}
            and file_ops.file_hash(entry["target"]) == entry["source_hash"]
        )
    ):
        operations.append(entry)
    if not result["ok"] or not entry:
        raise RuntimeError(result.get("error") or "文件落位或操作日志核对失败")


def _reverse(journal, operations):
    problems = []
    for entry in reversed(operations):
        result = journal.restore(entry["id"])
        if not result["ok"]:
            problems.append(result["error"])
    if problems:
        raise RuntimeError(
            f"文件回退不完整，请保留备份并查阅 {journal.path}：" + "、".join(problems)
        )


def apply_item(cfg, row, batch_dir, *, cancel, log):
    if (
        not row.get("eligible")
        or row.get("library_undo")
        or row["kind"] not in {"matched", "unmatched"}
    ):
        raise ValueError("条目未经有效审阅或已同步")
    path = _bound(cfg, row, cancel)
    db.stopped()
    batch = _batch(batch_dir)
    backup = batch / "library-before.db"
    if not backup.exists():
        log("创建本批数据库一致性快照")
        file_ops.snapshot_sqlite(path, backup)
    _regular(backup)
    backup_hash = file_identity(backup, cancel)[-1]
    with db.connect(backup) as saved:
        if db.read(saved, row)[0] != row["db_state"]:
            raise ValueError("备份与扫描快照不一致，请创建新批次")
    journal = file_ops.OperationJournal(batch / "library-operations.db")
    operations = []
    # Scope discovery opens a read connection of its own. Resolve it before
    # taking the exclusive lock, then read candidate rows inside that lock.
    roots = db.scope_roots(path, cfg, cancel)
    try:
        with db.connect(path, write=True) as con:
            fresh = _assess(
                cfg,
                path,
                con,
                _index(cfg, path, con, cancel, roots),
                Path(row["src"]),
                cancel,
                row.get("choice"),
            )
            if not fresh["eligible"] or any(
                row.get(k) != v for k, v in fresh.items() if k not in {"selected", "reason"}
            ):
                raise ValueError("源、目标、候选或数据库条目已变化，请重新扫描。" + fresh["reason"])
            target = Path(row["dst"])
            nfos = _nfos(cfg, target, cancel)
            if _snapshot(nfos) != row["nfos"]:
                raise ValueError("NFO 已变化")
            if row["kind"] == "matched":
                _record(
                    file_ops.safe_replace(
                        row["src"],
                        target,
                        journal=journal,
                        should_stop=cancel,
                        kind="intake_video",
                        expected_source_hash=row["source_identity"][-1],
                        expected_target_hash=row["target_identity"][-1],
                    ),
                    journal,
                    operations,
                )
            for f, (identity, new) in nfos.items():
                if new is not None:
                    _record(
                        file_ops.safe_write_text(
                            f,
                            new,
                            journal=journal,
                            should_stop=cancel,
                            expected_target_hash=identity[-1],
                        ),
                        journal,
                        operations,
                    )
            _check(cancel)
            after = db.update(con, row)
            final = file_identity(target, cancel)
            if final[-1] != row["source_identity"][-1]:
                raise ValueError("落位后视频与源哈希不符")
            updated = _nfos(cfg, target, cancel)
            if updated.keys() != nfos.keys() or any(v[1] for v in updated.values()):
                raise ValueError("落位后 NFO 标签核对失败")
            undo = dict(
                before=row["db_state"],
                after=after,
                db_backup=str(backup),
                db_backup_sha256=backup_hash,
                operations=operations,
                journal=str(journal.path),
                source_sha256=final[-1],
                output_identity=final,
                nfos=_snapshot(updated),
            )
            committed = dict(row, library_undo=undo)
            _check(cancel)
            write_json_atomic(batch / f"library-{fresh['id']}.json", committed)
    except Exception:
        _reverse(journal, operations)
        raise
    return committed


def verify_item(cfg, row, *, cancel, log):
    p = Path(row["dst"])
    result = dict(
        ok=False,
        reason="",
        path=str(p),
        size=0,
        dur=0,
        zero=0,
        tag=False,
        dbsize=False,
        audio=False,
    )
    try:
        path = _bound(cfg, row, cancel)
        undo = row.get("library_undo")
        if not undo:
            raise ValueError("缺少同步证据")
        with db.connect(path) as con:
            registered = _target(cfg, path, con, row, cancel)
            result["source_registered"] = registered
            if registered and row.get("source_registered") is False:
                raise ValueError("下载源片已新增库记录，请保留源片并核对后续操作")
            state = db.read(con, row)[0]
            identity = file_identity(p, cancel)
            size = identity[0]
            result.update(
                identity=identity,
                size=size,
                tag=state["tag"],
                dbsize=size > 0 and state["size"] == size,
            )
            compression = row.get("compression") or {}
            if compression.get("state") == "verified":
                if compression.get("input_identity") != undo[
                    "output_identity"
                ] or identity != compression.get("output_identity"):
                    raise ValueError("压缩前后成片身份与本批记录不一致")
            elif identity != undo["output_identity"]:
                raise ValueError("同步后成片已改变，缺少有效压缩交接")
            info = _probe(cfg, p)
            result.update(
                dur=info.duration,
                vcodec=info.video_codec,
                res=f"{info.width}x{info.height}",
                audio=bool(info.audio_codec),
            )
            result["zero"] = _quality(p, size, info)
            if state["UserData"] != undo["before"]["UserData"]:
                raise ValueError("UserData 发生变化，请人工核对")
            if not result["tag"]:
                raise ValueError("数据库缺少标签、类型或对应映射")
            if not result["dbsize"]:
                raise ValueError("库内 Size 与成片大小不一致，请等待 Jellyfin 刷新后重验")
            current = _nfos(cfg, p, cancel)
            if not set(undo["nfos"]) <= current.keys() or any(v[1] for v in current.values()):
                raise ValueError("NFO 缺失或标签不完整")
            result.update(ok=True, reason="成片、Item ID、路径、UserData、标签和大小已核对")
    except InterruptedError:
        raise
    except _ERRORS as exc:
        result["reason"] = str(exc)
    return result


def check_rollback(cfg, row, batch_dir, *, cancel, log):
    """Detect an unsafe library undo before changing subtitles or compressed files."""
    _rollback(cfg, row, batch_dir, cancel, preview=True)


def rollback_item(cfg, row, batch_dir, *, cancel, log):
    """Restore just this item's changed columns and files. Never swap a live DB."""
    _rollback(cfg, row, batch_dir, cancel, preview=False)


def _rollback(cfg, row, batch_dir, cancel, *, preview):
    path = _bound(cfg, row, cancel)
    undo = row["library_undo"]
    if not local_input(batch_dir):
        raise ValueError("本批备份目录不存在，无法恢复")
    batch = _batch(batch_dir)
    backup = batch / "library-before.db"
    journal_path = batch / "library-operations.db"
    for p in (backup, journal_path):
        _regular(p)
    if (
        str(journal_path) != undo["journal"]
        or str(backup) != undo["db_backup"]
        or file_identity(backup, cancel)[-1] != undo["db_backup_sha256"]
    ):
        raise ValueError("数据库备份或批次身份不符")
    journal = file_ops.OperationJournal(journal_path)
    operations = []
    roots = db.scope_roots(path, cfg, cancel)
    try:
        with db.connect(backup) as saved, db.connect(path, write=True) as con:
            _target(cfg, path, con, row, cancel, roots)
            target = Path(row["dst"])
            actual = file_identity(target, cancel)
            comp = row.get("compression") or {}
            compressed = preview and comp.get("state") == "verified" and not comp.get("rolled_back")
            if compressed:
                if (
                    comp.get("input_identity") != undo["output_identity"]
                    or comp.get("output_identity") != actual
                ):
                    raise ValueError("压缩前后文件身份不符，请先核对原片与压缩记录")
            elif actual[-1] != undo["source_sha256"]:
                raise ValueError("视频已变化，如已压缩请先还原同步后的新片")
            if _snapshot(_nfos(cfg, target, cancel)) != undo["nfos"]:
                raise ValueError("NFO 已变化，拒绝覆盖。请对照本批备份核对重扫或后续编辑")
            expected = {Path(f) for f, v in undo["nfos"].items() if row["nfos"].get(f) != v}
            if row["kind"] == "matched":
                expected.add(target)
            for op in undo["operations"]:
                dest = Path(op["target"])
                original = Path(op["backup_path"])
                _regular(original)
                if (
                    dest not in expected
                    or journal.get(op["id"]) != op
                    or op["state"] != "succeeded"
                    or original != batch / "media-backups" / op["id"] / dest.name
                    or file_identity(original, cancel)[-1] != op["target_hash"]
                    or (dest == target and undo["source_sha256"] != op["source_hash"])
                    or (dest != target and file_identity(dest, cancel)[-1] != op["source_hash"])
                ):
                    raise ValueError("操作日志、备份或当前文件已变化，拒绝覆盖")
                expected.remove(dest)
            if expected:
                raise ValueError("操作日志缺项，拒绝恢复")
            if preview:
                db.check_restore(con, saved, row)
                return
            db.restore(con, saved, row)
            # Journal the rollback too: a late SQLite commit failure must not
            # leave the restored files paired with the post-sync metadata.
            for op in reversed(undo["operations"]):
                _record(
                    file_ops.safe_replace(
                        op["backup_path"],
                        op["target"],
                        journal=journal,
                        should_stop=cancel,
                        kind="intake_rollback",
                        expected_source_hash=op["target_hash"],
                        expected_target_hash=op["source_hash"],
                    ),
                    journal,
                    operations,
                )
            _check(cancel)
    except Exception:
        _reverse(journal, operations)
        raise
