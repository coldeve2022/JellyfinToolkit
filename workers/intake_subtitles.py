"""Run one isolated recognition pass inside the caller's existing batch thread."""
from __future__ import annotations

from copy import copy
from pathlib import Path
import shutil
import tempfile

from utils import whisper_tool
from workers.media_source import MediaSource
from workers.whisper_gen import WhisperGenWorker


def _copy_video(source, private, cancel):
    if source.stat().st_size > shutil.disk_usage(private.parent).free:
        raise OSError("批次目录空间不足，无法隔离视频")
    guard = MediaSource(source)
    with source.open("rb") as src, private.open("xb") as dst:
        while True:
            if cancel():
                raise InterruptedError("已取消")
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            dst.write(chunk)
    guard.verify()
    if private.stat().st_size != source.stat().st_size:
        raise OSError("隔离副本不完整")


def recognize(cfg, source: Path, work: Path, *, cancel, log):
    """Use the configured CLI only. No search, installation, engine patches or new queue."""
    tool = Path(cfg.whisper_tool_path.strip().strip('"'))
    if not tool.is_absolute() or tool.drive.startswith("\\\\"):
        raise ValueError("请先在设置中指定本机字幕工具路径")
    if tool.is_dir():
        tool /= whisper_tool.EXE_NAME
    if not tool.is_file() or tool.is_symlink():
        raise ValueError("指定的字幕工具不存在或指向链接")
    if cancel():
        raise InterruptedError("已取消")
    log("检查字幕工具和隔离输出能力")
    probe = whisper_tool.probe(tool, should_stop=cancel)
    if cancel():
        raise InterruptedError("已取消")
    options = probe.get("options") or set()
    if not probe.get("ok") or not {"--output_dir", "--sub_formats"} <= options:
        raise ValueError("未证实工具支持指定输出目录及字幕格式，已停止生成")
    request = copy(cfg)
    request.whisper_output_dir = ""
    request.whisper_overwrite = False
    request.whisper_sub_formats = "srt"
    task = "translate" if "--task" in options else ""
    if "--max_batch_size" in options and request.whisper_batching:
        request.whisper_max_batch_size = request.whisper_max_batch_size or request.whisper_batch_size
        request.whisper_batch_size = 0
    with tempfile.TemporaryDirectory(prefix="recognize-", dir=work) as temp:
        private = Path(temp) / ("input" + source.suffix.lower())
        log("复制隔离输入，原片与已有字幕保持不变")
        _copy_video(source, private, cancel)
        worker = WhisperGenWorker(request, [str(private)], tool, options, cancel=cancel,
                                  capture_srt=True, task=task, timeout=14_400)
        log("识别并请求翻译" if task else "识别字幕，工具未声明翻译参数，须人工核对语言")
        worker.run()  # synchronous; the intake worker owns cancellation and progress
        if worker.stats.get("cancelled") or cancel():
            raise InterruptedError("已取消")
        if worker.stats["ok"] != 1 or worker.stats.get("error") or not worker.candidate:
            message = worker.stats.get("error") or next(
                (reason for _, reason in worker.stats["fails"]), "没有可用产物"
            )
            raise ValueError(f"字幕生成失败（退出码 {worker.returncode}）：{str(message)[:160]}")
        return worker.candidate, worker.returncode, task or "engine_default"
