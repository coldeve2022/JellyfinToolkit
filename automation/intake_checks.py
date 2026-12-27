"""Read-only local file checks and subtitle inventory.

These records are observations, never library verification or write authority.
The six byte samples catch obvious placeholders, not arbitrary decode damage.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

from automation import intake_library, intake_subtitles
from automation._subtitle_inventory import DirectoryIndex, Stale, local_path, stamp
from utils import tools
from utils.engine_output import probe_output
from utils.file_scan import iter_media_files
from utils.task_progress import BatchProgress
from utils.video_preflight import download_in_progress, local_input

_TEMP = re.compile(r"\.(?:qkdownloading|downloading|partial|crdownload|download|original|backup|bak|!qb)(?:\.|$)", re.I)
_SAMPLES = (.02, .18, .36, .55, .74, .93)


def _check(cancel):
    if cancel():
        raise InterruptedError("已停止本地检查")


def _files(cfg, inputs, cancel, log):
    if isinstance(inputs, (str, Path)):
        inputs = [inputs]
    roots = []
    for raw in inputs:
        _check(cancel)
        path = Path(raw)
        if not intake_library._unsafe(cfg, path) and local_input(path):
            roots.append(path)
        else:
            log("跳过不可访问、非本地或受保护的输入")

    # Prune directory links using the same intake walker as pairing. Check
    # individual links before the shared media iterator resolves/deduplicates
    # filenames, so a link cannot hide the real file in a mixed selection.
    def regular():
        for path in intake_library._files(cfg, roots, cancel, log):
            _check(cancel)
            if (intake_library._unsafe(cfg, path) or not local_input(path)
                    or any(p.lower() in {"quarantine", "_tmp"} or p.lower().startswith(".toolkit-")
                           or _TEMP.search(p) for p in path.parts)):
                continue
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                if download_in_progress(path):
                    continue
                yield path
            except OSError as exc:
                log(f"无法读取 {path.name}，已跳过：{exc}")

    return [Path(p) for p in iter_media_files(
        regular(), cfg.video_extensions, cfg.exclude_path_keywords, cancel, log,
    )]


def _probe(tool, path, cancel):
    if not tool:
        raise ValueError("未找到可用的本地 ffprobe，请检查媒体工具设置")
    # Restrict both the protocol and the demuxer. In particular, a playlist
    # disguised as an MP4 must never cause retrieval of external resources.
    code, text = probe_output([
        tool, "-v", "error", "-protocol_whitelist", "file",
        "-format_whitelist", "mov,matroska,mpegts,mpeg,avi,asf,flv,rm",
        "-show_entries", "stream=codec_type,codec_name,width,height,duration:"
        "stream_disposition=attached_pic:stream_tags=language:format=duration",
        "-of", "json", "-i", str(path),
    ], 60, cancel)
    _check(cancel)
    if code:
        raise ValueError(f"ffprobe 读取失败（{code}）：{text.strip()[:160] or '未提供原因'}")
    try:
        info = json.loads(text)
        streams = info["streams"]
        if not isinstance(streams, list) or not all(isinstance(s, dict) and s.get("codec_type") for s in streams):
            raise ValueError
        video = next(s for s in streams if s["codec_type"] == "video"
                     and not (s.get("disposition") or {}).get("attached_pic"))
        width, height = int(video["width"]), int(video["height"])
        codec = video.get("codec_name")
        duration = float((info.get("format") or {}).get("duration") or video.get("duration"))
        audio = [s for s in streams if s["codec_type"] == "audio"]
        if (not math.isfinite(duration) or duration <= 0 or min(width, height) <= 0
                or any(not s.get("codec_name") or s["codec_name"] == "unknown" for s in (video, *audio))):
            raise ValueError
        embedded = [dict(codec=s.get("codec_name") or "unknown",
                         language=(s.get("tags") or {}).get("language") or "und")
                    for s in streams if s["codec_type"] == "subtitle"]
    except (AttributeError, KeyError, StopIteration, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("ffprobe 未确认有效音视频流、画幅或时长") from exc
    return dict(duration=duration, codec=codec, width=width, height=height,
                audio=bool(audio), audio_count=len(audio), embedded_tracks=embedded)


def _sample(path, expected, cancel):
    size = expected[0]
    if not size:
        raise ValueError("视频为空文件")
    # A fixed 512 KiB window on a short clip would read the same bytes six times.
    width = min(512 * 1024, max(1, size // 12))
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    samples = []
    with os.fdopen(os.open(path, flags), "rb") as f:
        if stamp(os.fstat(f.fileno())) != expected:
            raise Stale("视频在探测期间已变化")
        for point in _SAMPLES:
            _check(cancel)
            f.seek(min(int(point * size), size - width))
            data = f.read(width)
            if len(data) != width:
                raise Stale("视频抽样读取不完整")
            samples.append(1 - data.count(0) / width)
        if stamp(os.fstat(f.fileno())) != expected:
            raise Stale("视频在抽样期间已变化")
    if min(samples) <= .02:
        raise ValueError("六点抽样发现非零字节比例过低，可能是占位文件或未完成下载")
    return round(min(samples), 4)


class _LiveIndex(DirectoryIndex):
    """Reuse a folder listing only while its identity and timestamps agree.

    Probing a whole series may take minutes. A subtitle added or removed while
    probing later episodes must not silently produce a stale match.
    """

    def __init__(self, cfg, cancel):
        super().__init__(cfg, cancel)
        self.snapshots = {}

    @staticmethod
    def _snapshot(folder):
        local_path(folder)
        try:
            return stamp(folder.lstat())
        except FileNotFoundError:
            return None

    def scan(self, folder):
        folder = Path(folder)
        before = self._snapshot(folder)
        if folder in self.folders and self.snapshots.get(folder) == before:
            return self.folders[folder]
        self.folders.pop(folder, None)
        result = super().scan(folder)
        if before != self._snapshot(folder):
            self.folders.pop(folder, None)
            raise Stale("盘点期间目录有变动，请重新检查")
        self.snapshots[folder] = before
        return result


def _inventory(index, path, facts, cancel):
    tracks = []
    for sub in index.sidecars(path):
        _check(cancel)
        try:
            tracks.append(intake_subtitles._track(path, sub, max(1, round(facts["duration"] * 1000))))
        except InterruptedError:
            raise
        except (OSError, Stale) as exc:
            tracks.append(dict(path=str(sub), valid=False, flags=["unsafe_subtitle"],
                               error=str(exc), preview="", language="und", cue_count=0, coverage=None))
    embedded = facts["embedded_tracks"]
    fields = dict(tracks=tracks, track_count=len(tracks), embedded_tracks=embedded,
                  languages=sorted({t["language"] for t in tracks + embedded}))
    if tracks:
        best = max(tracks, key=lambda t: (t["valid"], t["language"] == "zh", not t["flags"]))
        fields.update(best)
        if any(not t["valid"] for t in tracks):
            state, reason = "review", "已有字幕无法完整核对，请检查文件或编码"
        elif best["language"] == "zh" and not best["flags"]:
            state, reason = "skipped_existing", "已有可解析中文字幕"
        else:
            state, reason = "review", intake_subtitles._reason(best)
        reason = f"外挂 {len(tracks)} 份 · {reason}"
    elif embedded:
        state, reason = "review", f"含 {len(embedded)} 条内嵌字幕，需核对语种和内容"
    elif not facts["audio"]:
        state, reason = "skipped_no_audio", "未检测到音轨，无需语音生成"
    else:
        state, reason = "missing", "未找到字幕，可转交批量生成"
    return intake_subtitles._state(state, reason, **fields)


def scan(cfg, inputs, *, subtitles: bool, cancel, log, notify, cached=None, on_item=None) -> list[dict]:
    """Check explicit local inputs without reading a server, catalogue or batch."""
    _check(cancel)
    paths = _files(cfg, inputs, cancel, log)
    _check(cancel)
    if not paths:
        log("没有可检查的本地正片")
        return []
    configured = cfg.merge_ffmpeg_path
    tool = None
    if not configured or local_input(configured):
        tool = tools.resolve_tool("ffprobe", configured_path=configured)
        if tool and not local_input(tool):
            tool = None
    index = _LiveIndex(cfg, cancel) if subtitles else None
    kind = "inventory" if subtitles else "filecheck"
    progress = BatchProgress(len(paths), "本地文件检查", notify)
    results = []
    for path in paths:
        _check(cancel)
        progress.start(path.name, phase="探测视频流")
        key = hashlib.sha256(os.fsencode(os.path.normcase(str(path)))).hexdigest()[:24]
        row = dict(id=key, kind=kind, src=str(path), dst=str(path), src_size=0,
                   eligible=False, selected=False, stage="bad", reason="文件检查未通过")
        reuse = False
        try:
            intake_library._regular(path)
            before = stamp(path.lstat())
            row.update(src_size=before[0], review_stamp=before)
            prior = (cached or {}).get(str(path))
            reuse = bool(prior and prior.get("stage") == "checked" and prior.get("review_stamp") == before)
            if reuse:
                # Reuse expensive stream facts, but always refresh sidecars.
                row.update({k: prior[k] for k in ("duration", "width", "height", "codec", "audio",
                                                 "audio_count", "embedded_tracks", "nonzero_ratio")})
            else:
                row.update(_probe(tool, path, cancel))
                progress.stage("六点非零字节检查")
                row["nonzero_ratio"] = _sample(path, before, cancel)
            reason = (f"{row['codec']} · {row['width']}×{row['height']} · {row['duration']:.1f} 秒"
                      f" · 六点抽样通过，最低非零比例 {row['nonzero_ratio']:.1%}")
            if subtitles:
                progress.stage("盘点现有字幕")
                row["subtitle"] = _inventory(index, path, row, cancel)
                reason = row["subtitle"]["reason"]
            _check(cancel)
            intake_library._regular(path)
            if stamp(path.lstat()) != before or download_in_progress(path):
                raise Stale("检查期间文件已变化，请重新检查")
            errors = [t["error"] for t in row.get("subtitle", {}).get("tracks", ()) if t.get("error")]
            if errors:
                row.update(error="字幕读取失败：" + errors[0], reason=reason)
            else:
                row.update(stage="checked", reason=reason)
        except InterruptedError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            row["error"] = str(exc) or "读取失败"
            if subtitles:
                row["subtitle"] = intake_subtitles._state(
                    "review", "视频或字幕无法核对，未标为缺失", tracks=[], track_count=0, languages=[]
                )
        results.append(row)
        if on_item:
            on_item(row, len(paths))
        log(f"{path.name} · {row.get('error') or row['reason']}")
        progress.finish(row["stage"] == "checked", cached=reuse)
    return results
