"""Local-only, CPU-only compression. No hardware discovery or service calls."""
from __future__ import annotations

from fractions import Fraction
import json
import math
from pathlib import Path

from utils import proc, tools
from utils.engine_output import probe_output
from utils.video_preflight import local_input


class Unsuitable(ValueError):
    """A supported local file whose properties do not fit the conservative profile."""


# The stage is intentionally independent from the repair page's temporary
# encoder overrides. These are encoding parameters, not perceptual scores.
PROFILE = dict(encoder="libx264", crf=20, min_save=10, replace=True, keep_backup=True)


def binaries(cfg):
    configured = getattr(cfg, "merge_ffmpeg_path", "")
    if configured and not local_input(configured):
        raise ValueError("请核对本地 FFmpeg 路径")
    result = {}
    for name in ("ffmpeg", "ffprobe"):
        tool = tools.resolve_tool(name, configured_path=configured)
        if not tool or not local_input(tool) or not Path(tool).is_file():
            raise ValueError(f"未找到本地 {name}，未启动压缩")
        result[name] = str(tool)
    return result


def _input(path):
    # Do not let a playlist, URL or a renamed container fetch other streams.
    return ["-protocol_whitelist", "file", "-format_whitelist", "mov,matroska", "-i", str(path)]


def _number(value):
    try:
        result = float(Fraction(str(value)))
    except (ValueError, OverflowError, ZeroDivisionError):
        return 0.0
    return result if math.isfinite(result) else 0.0


def probe(paths, path, stopped):
    """Read only local tracks. Reject unsupported layouts instead of dropping streams."""
    command = [
        paths["ffprobe"], "-v", "error", "-show_format", "-show_streams", "-show_chapters",
        "-of", "json", *_input(path),
    ]
    code, text = probe_output(command, 90, stopped)
    if stopped():
        raise InterruptedError("媒体探测已取消")
    if code:
        raise ValueError("ffprobe 无法确认本地视频格式或流信息")
    try:
        info = json.loads(text)
        streams = info["streams"]
        fmt = info["format"]
    except (ValueError, TypeError, KeyError) as exc:
        raise ValueError("ffprobe 未返回完整媒体信息") from exc
    expected = "mov" if path.suffix.lower() == ".mp4" else "matroska"
    if expected not in fmt.get("format_name", "").split(","):
        raise Unsuitable("实际容器与扩展名不匹配")
    if any(s.get("codec_type") not in {"video", "audio", "subtitle"} for s in streams):
        raise Unsuitable("含数据轨、附件或特殊轨道，保留原片")
    videos = [s for s in streams if s.get("codec_type") == "video"]
    if len(videos) != 1 or videos[0].get("disposition", {}).get("attached_pic"):
        raise Unsuitable("没有唯一主视频轨或含附图，保留原片")
    video = videos[0]
    w, h = video.get("width", 0), video.get("height", 0)
    if not w or not h or min(w, h) <= 0 or w % 2 or h % 2:
        raise Unsuitable("无法确认适用的偶数画幅")
    if max(w, h) > 1920 or min(w, h) > 1080:
        raise Unsuitable("高于 1080p，缺少同规格质量参考，保留原片")
    if video.get("pix_fmt") != "yuv420p":
        raise Unsuitable("仅支持 8 位 yuv420p，保留特殊像素格式")
    if (video.get("field_order") not in (None, "unknown", "progressive")
            or video.get("side_data_list") or video.get("color_primaries") == "bt2020"
            or video.get("color_transfer") in {"smpte2084", "arib-std-b67"}):
        raise Unsuitable("含隔行、旋转、HDR 或特殊色彩信息，保留原片")
    if video.get("codec_name") not in {"h264", "mpeg4", "mpeg2video"}:
        raise Unsuitable("视频编码不在保守压缩范围，避免重复有损转码")
    fps = _number(video.get("avg_frame_rate")) or _number(video.get("r_frame_rate"))
    nominal = _number(video.get("r_frame_rate"))
    if not 0 < fps <= 60 or (nominal and abs(nominal - fps) > max(.1, fps * .01)):
        raise Unsuitable("帧率不明确、波动明显或超过 60 fps，保留原片")
    duration = _number(fmt.get("duration"))
    if duration <= 0:
        raise Unsuitable("无法确认原片时长")
    # Codec, language, selection flags and audio properties must survive the
    # stream copy. Configuration-specific tags such as encoder names may change.
    tracks = []
    for stream in streams:
        kind = stream["codec_type"]
        tags = stream.get("tags") or {}
        disposition = stream.get("disposition") or {}
        codec = stream.get("codec_name")
        if not codec:
            raise Unsuitable("存在未知轨道编码")
        tracks.append(dict(
            type=kind, codec=codec if kind != "video" else "video",
            language=tags.get("language", "und"), title=tags.get("title", ""),
            channels=stream.get("channels"), rate=stream.get("sample_rate"),
            default=disposition.get("default", 0), forced=disposition.get("forced", 0),
        ))
    chapters = [
        [round(_number(c.get("start_time")), 2), round(_number(c.get("end_time")), 2),
         c.get("tags", {}).get("title", "")] for c in info.get("chapters", [])
    ]
    return dict(width=w, height=h, fps=fps, duration=duration, codec=video["codec_name"],
                video_duration=_number(video.get("duration")), tracks=tracks, chapters=chapters,
                aspect=video.get("sample_aspect_ratio") or "1:1")


def _run(command, timeout, stopped):
    if stopped():
        raise InterruptedError("已取消本地压缩")
    progress = {}

    def line(value):
        name, _, content = value.partition("=")
        if name in ("frame", "progress"):
            progress[name] = content.strip()

    result = proc.run_streaming(
        command, timeout=timeout, should_stop=stopped, on_line=line,
        extra_env={"CUDA_VISIBLE_DEVICES": "-1", "NVIDIA_VISIBLE_DEVICES": "none"},
    )
    if stopped() or result.get("stopped"):
        raise InterruptedError("本地压缩已停止，当前临时产物不安装")
    if result.get("code") != 0 or result.get("error") or result.get("timed_out"):
        detail = result.get("error") or "；".join(result.get("lines", [])[-2:])
        raise ValueError(f"FFmpeg 执行失败：{detail or '返回码异常'}"[:240])
    if progress.get("progress") != "end" or not progress.get("frame", "").isdigit():
        raise ValueError("没有收到 FFmpeg 的完整结束记录")
    frames = int(progress["frame"])
    if not frames:
        raise ValueError("没有可解码的视频帧")
    return frames


def _base(paths, src):
    return [paths["ffmpeg"], "-nostdin", "-v", "error", "-xerror", "-nostats",
            "-progress", "pipe:1", "-threads", "2", *_input(src)]


def encode(paths, src, out, timeout, stopped):
    flags = tools.encoder_args(PROFILE["encoder"], PROFILE["crf"])
    return _run([
        *_base(paths, src), "-n", "-map", "0", "-map_metadata", "0", "-map_chapters", "0",
        *flags, "-threads:v", "2", "-pix_fmt", "yuv420p", "-c:a", "copy", "-c:s", "copy",
        *(["-movflags", "+faststart"] if out.suffix.lower() == ".mp4" else []), str(out),
    ], timeout, stopped)


def validate(paths, original, output, frames, timeout, stopped):
    actual = probe(paths, output, stopped)
    if actual["codec"] != "h264" or any(
        original[key] != actual[key] for key in ("width", "height", "tracks", "aspect", "chapters")
    ):
        raise ValueError("产物画幅、轨道、语言、章节或编码未通过校验")
    tolerance = max(.15, 2 / original["fps"])
    if abs(actual["fps"] - original["fps"]) > max(.1, original["fps"] * .01):
        raise ValueError("产物帧率不符")
    for key in ("duration", "video_duration"):
        if original[key] and abs(actual[key] - original[key]) > tolerance:
            raise ValueError("产物时长与原片不符")
    decoded = _run([*_base(paths, output), "-map", "0:V:0", "-map", "0:a?", "-f", "null", "-"],
                   timeout, stopped)
    if decoded != frames:
        raise ValueError("产物解码帧数与编码记录不一致")
    return actual
