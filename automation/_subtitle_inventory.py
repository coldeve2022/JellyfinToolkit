"""Filename matching and cue evidence for verified intake media. No Qt or writes."""
from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import math
import os
from pathlib import Path
import re
import stat

from automation.plans import file_identity
from utils import subtitle_clean
from utils.media_types import DEFAULT_VIDEO_EXTENSIONS, normalize_exts
from utils.video_preflight import local_input
from ._subtitle_formats import parse_subtitle
from ._subtitle_language import detect_language, name_hints

MAX_BYTES = 16 * 1024 * 1024
_TYPES = {"srt", "ass", "ssa", "vtt", "sub", "lrc"}
_SEP = re.compile(r"[._\-\s\[【(（]")
_TEMP = re.compile(r"(?:^|\.)(?:part|partial|tmp|temp|bak(?:_\w+)?|original|bt\.xltd)(?:\.|$)", re.I)


class Stale(ValueError):
    """File identity or ownership no longer matches a reviewed snapshot."""


def checkpoint(cancel):
    if cancel():
        raise InterruptedError("已取消字幕操作")


def local_path(path):
    """Reject remote names and directory redirects before opening any file."""
    path = Path(path)
    if (not path.is_absolute() or str(path).startswith(("//", "\\\\")) or ".." in path.parts
            or (os.name == "nt" and not local_input(path.anchor))
            or any(part.casefold() in {".vsm-work", "$recycle.bin", "media-backups", "quarantine"}
                   for part in path.parts)):
        raise Stale("仅允许本地绝对路径，排除备份、临时目录和远程路径")
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise Stale("路径包含链接或重解析点，请核对原始文件")
    return path


def stamp(info):
    return [info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino]


def checked_video(cfg, row, cancel, *, full=False):
    checkpoint(cancel)
    proof = row.get("verification") or {}
    if (row.get("kind") not in ("matched", "unmatched")
            or not isinstance(proof, dict) or proof.get("ok") is not True
            or proof.get("tag") is not True or proof.get("dbsize") is not True):
        raise Stale("成片、标签和库内大小尚未核验")
    video = local_path(row.get("dst") or "")
    extensions = normalize_exts(cfg.video_extensions or DEFAULT_VIDEO_EXTENSIONS)
    if (Path(proof.get("path") or "") != video or video.suffix.casefold() not in extensions
            or _TEMP.search(video.name) or video.name.startswith(".toolkit-")):
        raise Stale("成片路径与校验记录不一致或不是最终视频")
    recorded = proof.get("identity")
    actual = video.stat()
    if (not stat.S_ISREG(actual.st_mode) or not actual.st_size or actual.st_size != proof.get("size")
            or not isinstance(recorded, list) or len(recorded) != 5 or recorded[:4] != stamp(actual)
            or not isinstance(recorded[-1], str) or not re.fullmatch("[0-9a-f]{64}", recorded[-1])
            or (full and file_identity(video, cancel) != recorded)):
        raise Stale("成片已变化，请重新校验")
    seconds = proof.get("dur")
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
        raise Stale("成片时长无效，请重新校验")
    return video, max(1, round(seconds * 1000))


class DirectoryIndex:
    """Intake's stricter index for the shared find_subtitles traversal.

    Match the longest *actual* video stem first, including neighbouring videos
    outside this batch. Never attach film.2.zh.srt to film.mp4 when film.2 exists.
    """

    def __init__(self, cfg, cancel):
        self.cancel = cancel
        self.video_exts = normalize_exts(cfg.video_extensions or DEFAULT_VIDEO_EXTENSIONS)
        self.output_dir = cfg.whisper_output_dir or None
        self.folders = {}
        self.stems = set()

    def scan(self, folder):
        folder = Path(folder)
        if folder not in self.folders:
            local_path(folder)
            videos, names = Counter(), defaultdict(list)
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        checkpoint(self.cancel)
                        p = Path(entry.path)
                        if _TEMP.search(p.name) or p.name.startswith(".toolkit-"):
                            continue
                        ext = p.suffix.casefold()
                        stem = p.stem.casefold()
                        if ext in self.video_exts:
                            videos[stem] += 1
                        elif ext.lstrip(".") in _TYPES:
                            names[stem].append(p)
                            for sep in _SEP.finditer(stem):
                                names[stem[:sep.start()]].append(p)
            except FileNotFoundError:
                if folder.exists():
                    raise
            self.folders[folder] = videos, names
        return self.folders[folder]

    def matches(self, folder, stem, formats):
        _, names = self.scan(folder)
        stem = stem.casefold()
        for path in names.get(stem, ()):
            token = path.stem.casefold()
            keys = [token[:part.start()] for part in _SEP.finditer(token)]
            best = next((k for k in [token, *reversed(keys)] if k in self.stems), None)
            if best == stem and path.suffix.casefold().lstrip(".") in formats:
                yield path

    def sidecars(self, video):
        self.stems, _ = self.scan(video.parent)
        if self.stems[video.stem.casefold()] != 1:
            raise Stale("同目录有重名视频，无法唯一归属字幕")
        return subtitle_clean.find_subtitles(video, _TYPES, self.output_dir, index=self)


def read_track(path):
    local_path(path)
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > MAX_BYTES):
        raise Stale("字幕不是单一普通文件或超出大小限制")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        if stamp(os.fstat(source.fileno())) != stamp(before):
            raise Stale("打开字幕时内容已更新")
        raw = source.read(before.st_size + 1)
        if stamp(os.fstat(source.fileno())) != stamp(before):
            raise Stale("读取字幕时内容已更新")
    if len(raw) != before.st_size or stamp(path.lstat()) != stamp(before):
        raise Stale("字幕内容已更新")
    return raw, [*stamp(before), hashlib.sha256(raw).hexdigest()]


def evidence(raw, suffix, duration, decoration=""):
    parsed = parse_subtitle(raw, suffix)
    cues = parsed.cues
    declared, labels = name_hints(decoration)
    language, issues = detect_language((c.text for c in cues), declared) if cues else ("und", ())
    flags = [*parsed.errors, *parsed.warnings, *labels, *issues]
    first = min((c.start_ms for c in cues), default=None)
    last = max((c.end_ms for c in cues), default=None)
    coverage = last / duration if last is not None else None
    end = first or 0
    active = gap = 0
    texts = Counter()
    for cue in sorted(cues, key=lambda c: c.start_ms):
        gap = max(gap, cue.start_ms - end)
        active += max(0, cue.end_ms - max(end, cue.start_ms))
        end = max(end, cue.end_ms)
        text = re.sub(r"[\W_]+", "", cue.text.casefold())
        texts[text] += 1
        if not text:
            flags.append("no_dialogue")
        if re.search(r"(.{1,16}?)\1{3,}", text):
            flags.append("repetition_loop")
        if cue.end_ms - cue.start_ms > 20_000:
            flags.append("long_cue")
    if len(cues) >= 2 and (len(texts) == 1 or max(texts.values()) >= max(3, len(cues) / 2)):
        flags.append("repeated_cues")
    if last and last > duration:
        flags.append("past_duration")
    if last and last * 4 <= duration:
        flags.append("opening_only")
    if gap * 2 >= duration:
        flags.append("large_gap")
    if language != "zh":
        flags.append("language_mismatch")
    # A short or sparse track is not proof of failure. It merely warrants a look.
    valid = bool(cues) and not parsed.errors and "past_duration" not in flags
    preview = "\n".join(
        f"{c.start_ms / 1000:.2f}–{c.end_ms / 1000:.2f}s  {' '.join(c.text.split())[:64]}"
        for c in cues[:3]
    )
    return dict(valid=valid, encoding=parsed.encoding, language=language, cue_count=len(cues),
                duration_ms=duration, first_ms=first, last_ms=last, active_ms=active,
                largest_gap_ms=gap if len(cues) > 1 else None, coverage=coverage,
                flags=list(dict.fromkeys(flags)), preview=preview[:256])
