"""Native intake subtitle stage. Inspection never launches an engine or writes files.

Generation and human approval are separate operations. A validated CLI result
is still only a private candidate until the reviewed file and video are rechecked.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import os
from pathlib import Path
import re
import tempfile
import uuid

from utils.file_ops import OperationJournal, install_new_file, safe_replace
from utils.library import is_junk_attachment_path
from ._subtitle_inventory import (
    DirectoryIndex, Stale, checked_video, checkpoint, evidence, local_path, read_track,
)


_NOTES = {
    "language_mismatch": "未确认是中文",
    "language_conflict": "文件名和正文语种不符",
    "opening_only": "字幕仅覆盖开头",
    "large_gap": "中间有较长空档",
    "long_cue": "存在超长字幕",
    "repeated_cues": "多条字幕重复",
    "repetition_loop": "疑似循环复读",
    "past_duration": "时间轴超出视频",
    "overlap": "时间轴重叠",
    "partial_track": "可能为局部字幕",
    "ambiguous_encoding": "编码存在歧义",
    "empty_file": "空文件",
    "bad_encoding": "无法解码",
    "out_of_order": "时间轴逆序",
    "no_cues": "没有可解析的字幕",
}


def _reason(facts):
    notes = [_NOTES[flag] for flag in facts["flags"] if flag in _NOTES]
    return "、".join(notes[:4]) or "请核对语种、时间轴和实际对白"


def _state(state, reason, **fields):
    return {"state": state, "reason": reason, "can_review": False, "path": "",
            "preview": "", "cue_count": 0, "coverage": None, "flags": [], **fields}


def _track(video, path, duration):
    raw, identity = read_track(path)
    facts = evidence(raw, path.suffix, duration, path.stem[len(video.stem):])
    if path.parent not in {video.parent, video.parent / "Subs", video.parent / "subs"}:
        facts["flags"].append("external_directory")
    return dict(path=str(path), subtitle_identity=identity, **facts)


def _inspect_one(cfg, row, index, cancel):
    video, duration = checked_video(cfg, row, cancel)
    if is_junk_attachment_path(str(video)) or "theme_video" in video.stem.casefold():
        return _state("skipped_template", "附属或模板视频，不生成字幕")
    audio = row["verification"].get("audio")
    if audio is False:
        return _state("skipped_no_audio", "成片已确认没有音轨")
    if audio is not True:
        return _state("review", "音轨状态未知，请先核对成片", flags=["unknown_audio"])
    tracks = []
    for path in index.sidecars(video):
        checkpoint(cancel)
        try:
            tracks.append(_track(video, path, duration))
        except InterruptedError:
            raise
        except (OSError, Stale):
            return _state("review", "已有字幕不可读或路径不安全，已保留原件",
                          flags=["unsafe_subtitle"])
    if not tracks:
        return _state("missing", "未找到外挂字幕，可生成待审候选")
    selected = max(tracks, key=lambda t: (t["valid"], t["language"] == "zh", not t["flags"]))
    fields = dict(selected, track_count=len(tracks), media_identity=row["verification"]["identity"])
    if selected["valid"] and not selected["flags"]:
        return _state("skipped_existing", "已有可解析的中文字幕，保留原件", **fields)
    return _state("review", "已有字幕，保留原件。" + _reason(selected),
                  can_review=selected["valid"], **fields)


def inspect(cfg, rows, *, cancel, log, progress, index=None):
    """Classify verified rows only, indexing each directory once per call."""
    rows = list(rows)
    if index is None:
        index = DirectoryIndex(cfg, cancel)
    results = {}
    for number, row in enumerate(rows, 1):
        checkpoint(cancel)
        try:
            result = _inspect_one(cfg, row, index, cancel)
            previous = row.get("subtitle") or {}
            # A read-only rescan must not lose the undo ID or silently convert a
            # pending manual decision into permission to run a second inference.
            if previous.get("operation_id") and previous.get("state") != "approved":
                # An installed subtitle is still our undo responsibility after
                # a failed recheck. Never adopt another track or auto-approve it.
                result = dict(previous, state="stale", can_review=False,
                              reason="本批安装的字幕需核对，已保留原撤回记录")
            elif previous.get("state") == "approved":
                if (previous.get("media_identity") == row["verification"]["identity"]
                        and previous.get("path") == result.get("path")
                        and previous.get("subtitle_identity") == result.get("subtitle_identity")):
                    result = dict(previous)
                else:
                    result = dict(previous, state="stale", can_review=False,
                                  reason="获批字幕或视频已变化，请核对后再处理")
            elif previous.get("candidate") and previous.get("state") == "review":
                if (result["state"] == "missing"
                        and previous.get("media_identity") == row["verification"]["identity"]):
                    result = dict(previous)
                else:
                    result = dict(previous, state="stale", can_review=False,
                                  reason="待审期间字幕或视频已变化，请重新核对")
        except InterruptedError:
            raise
        except (ValueError, OSError, TypeError) as exc:
            result = dict(row.get("subtitle") or {}, state="stale", can_review=False,
                          reason=str(exc) if isinstance(exc, Stale) else "成片或字幕目录无法核对")
        results[row["id"]] = result
        progress(number * 100 // len(rows))
    log(f"已盘点 {len(rows)} 条，缺字幕 {sum(s['state'] == 'missing' for s in results.values())} 条")
    return results


def _work_dir(row, batch_dir):
    # Never interpret a batch row identifier as a filesystem path.
    key = hashlib.sha256(str(row["id"]).encode("utf-8")).hexdigest()[:24]
    return local_path(Path(batch_dir) / "subtitle_candidates" / key)


def _save_candidate(folder, raw):
    path = folder / (uuid.uuid4().hex + ".srt")
    with tempfile.NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
        except OSError:
            file.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        install_new_file(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return path


def _missing_now(cfg, row, cancel):
    video, duration = checked_video(cfg, row, cancel)
    if _inspect_one(cfg, row, DirectoryIndex(cfg, cancel), cancel)["state"] != "missing":
        raise Stale("视频或字幕状态已变化，不能新增或覆盖字幕")
    return video, duration


def generate_item(cfg, row, batch_dir, *, cancel, log):
    """Generate into an isolated workdir; no publication or automatic approval."""
    checkpoint(cancel)
    prior = row.get("subtitle") or {}
    if prior.get("operation_id") or prior.get("candidate") or prior.get("state") == "approved":
        return dict(prior)
    try:
        current = _inspect_one(cfg, row, DirectoryIndex(cfg, cancel), cancel)
        if current["state"] != "missing":
            return current
        video, duration = checked_video(cfg, row, cancel, full=True)
        folder = _work_dir(row, batch_dir)
        folder.mkdir(parents=True, exist_ok=True)
        local_path(folder)
        # Lazy import keeps read-only inventory and review independent of Qt.
        from workers.intake_subtitles import recognize
        raw, code, task = recognize(cfg, video, folder, cancel=cancel, log=log)
        checkpoint(cancel)
        _missing_now(cfg, row, cancel)
        facts = evidence(raw, ".srt", duration)
        if not facts["valid"]:
            return _state("failed", "候选字幕未通过结构或时长检查。" + _reason(facts), **facts)
        checkpoint(cancel)
        path = _save_candidate(folder, raw)
        saved, identity = read_track(path)
        if saved != raw:
            raise Stale("候选字幕落盘后校验失败")
        log(f"候选字幕已隔离保存，共 {facts['cue_count']} 条，尚未安装")
        return _state("review", "待人工确认，尚未安装。" + _reason(facts), **facts,
                      can_review=True, candidate=True, path=str(path), task=task, returncode=code,
                      subtitle_identity=identity, media_identity=row["verification"]["identity"])
    except InterruptedError:
        raise
    except Stale as exc:
        return _state("stale", str(exc))
    except (OSError, ValueError, RuntimeError) as exc:
        return _state("failed", str(exc)[:240])


def _candidate_path(row, batch_dir, name):
    path = Path(name)
    if path.parent != _work_dir(row, batch_dir) or not re.fullmatch(r"[a-f0-9]{32}\.srt", path.name):
        raise Stale("候选路径不属于本批次和本条目")
    return local_path(path)


def review_item(cfg, row, batch_dir, *, cancel, log):
    """Call only after a human explicitly accepts the previewed track."""
    checkpoint(cancel)
    prior = row.get("subtitle") or {}
    if prior.get("operation_id") or prior.get("state") != "review" or prior.get("can_review") is not True:
        return dict(prior or _state("failed", "没有可批准的字幕"))
    try:
        video, duration = checked_video(cfg, row, cancel, full=True)
        if prior.get("media_identity") != row["verification"]["identity"]:
            raise Stale("待审成片不是当前视频版本")
        if not prior.get("candidate"):
            current = _inspect_one(cfg, row, DirectoryIndex(cfg, cancel), cancel)
            if (not current["can_review"] or current["path"] != prior.get("path")
                    or current["subtitle_identity"] != prior.get("subtitle_identity")):
                raise Stale("已有字幕已变化，请重新盘点")
            return dict(current, state="approved", reason="已人工确认，未修改已有字幕",
                        can_review=False)

        candidate = _candidate_path(row, batch_dir, prior.get("path", ""))
        raw, identity = read_track(candidate)
        if identity != prior.get("subtitle_identity") or not evidence(raw, ".srt", duration)["valid"]:
            raise Stale("候选字幕已变化或失效，请重新核对")
        _missing_now(cfg, row, cancel)
        target = video.with_suffix(".srt")
        # Keep the installation snapshot independent of subsequent library
        # checks. Only rollback may use this snapshot, never a new approval.
        proof = deepcopy(row["verification"])

        def validate(_stage):
            _missing_now(cfg, row, cancel)
            return True

        operation = safe_replace(
            candidate, target, kind="intake_subtitle", allow_overwrite=False,
            expected_source_hash=identity[-1], should_stop=cancel, validator=validate,
        )
        if not operation["ok"]:
            checkpoint(cancel)
            return dict(prior, state="failed", reason=operation["error"], can_review=False)
        installed = dict(prior, state="approved", can_review=False, reason="已人工核对并安装同名字幕",
                         operation_id=operation["operation_id"], candidate_path=str(candidate),
                         candidate_identity=identity, path=str(target),
                         install_verification=proof, media_identity=list(proof["identity"]))
        try:
            saved, installed["subtitle_identity"] = read_track(target)
            if saved != raw:
                raise Stale("安装后字幕发生变化")
        except (OSError, Stale):
            return dict(installed, state="stale", reason="安装后字幕无法复核，保留操作记录")
        log("已安装本批新增字幕，操作已登记，可手动撤回")
        return installed
    except InterruptedError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        return dict(prior, state="stale", reason=str(exc)[:240], can_review=False)


def rollback_item(cfg, row, batch_dir, *, cancel, log):
    """Restore only this row's newly installed track and keep its candidate."""
    checkpoint(cancel)
    prior = row.get("subtitle") or {}
    op_id = prior.get("operation_id")
    if not op_id:
        return dict(prior or _state("missing", "没有本批新增字幕"), ok=True, rolled_back=False)
    try:
        # Older batches only recorded the active verification. Never fall back
        # to a newer proof if the recorded installation snapshot is invalid.
        proof = prior.get("install_verification", row.get("verification"))
        video, _ = checked_video(cfg, dict(row, verification=proof), cancel, full=True)
        target = video.with_suffix(".srt")
        candidate = _candidate_path(row, batch_dir, prior.get("candidate_path", ""))
        journal = OperationJournal()
        op = journal.get(op_id)
        if (not op or op.get("kind") != "intake_subtitle" or op.get("target_existed") is not False
                or op.get("move_source") or Path(op["source"]) != candidate
                or Path(op["target"]) != target or prior.get("path") != str(target)
                or prior.get("media_identity") != proof["identity"]):
            raise Stale("字幕操作与本批记录不符，拒绝撤回")
        _, candidate_id = read_track(candidate)
        if candidate_id != prior.get("candidate_identity") or candidate_id[-1] != op["source_hash"]:
            raise Stale("候选版本已变化，拒绝撤回")
        if op["state"] != "rolled_back":
            _, installed_id = read_track(target)
            if installed_id != prior.get("subtitle_identity") or installed_id[-1] != op["source_hash"]:
                raise Stale("安装后的字幕已修改，保留当前文件")
            result = journal.restore(op_id, should_stop=cancel)
            if not result["ok"]:
                raise Stale(result["error"])
        log("已撤回本批新增字幕，保留待审候选")
        return dict(prior, ok=True, state="review", reason="已撤回，候选可重新核对",
                    can_review=True, path=str(candidate), subtitle_identity=candidate_id,
                    operation_id=None, rolled_back=True)
    except InterruptedError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return dict(prior, ok=False, state="stale", reason=str(exc)[:240], can_review=False)
