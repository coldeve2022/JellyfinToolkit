"""批量生成字幕的后台线程。

按队列逐个文件调用第三方的 ``infer.exe``（详见 :mod:`utils.whisper_tool`），
生成完可选地做一次去重 / 长句拆分（:mod:`utils.subtitle_clean`）。

线程里只做"排队 + 调工具 + 汇报"，所有参数怎么拼由 ``whisper_tool.build_command``
决定 —— 这样参数逻辑可以脱离 Qt 单测。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
import shutil
import tempfile
from threading import Event

from PySide6.QtCore import QThread, Signal

from utils import subtitle_clean, whisper_tool
from utils.task_progress import BatchProgress
from workers.media_source import MediaSource
from utils.engine_output import ToolLogBuffer


class WhisperGenWorker(QThread):
    """逐个生成字幕。

    信号
    ----
    ``log(str)``            日志（子进程的原始输出合并为多行文本）
    ``task_status(dict)``   当前项、已完成数、结果拆分及基于实际用时的预计剩余时间
    ``progress(int)``       总体进度 0~100
    ``file_done(str, bool, str)``  单个文件结束（路径 / 是否成功 / 补充说明）
    ``finished(dict)``      ``{"ok","fail","fails","cancelled"}``
    """

    log = Signal(str)
    task_status = Signal(object)
    progress = Signal(int)
    file_done = Signal(str, bool, str)
    generated = Signal(str)
    finished = Signal(dict)

    def __init__(self, cfg, files, infer_exe, options=None, parent=None, *,
                 cancel=None, capture_srt=False, task="", timeout=0):
        super().__init__(parent)
        self.cfg = cfg
        self.files = [str(f) for f in (files or [])]
        self.infer_exe = infer_exe
        #: 仅成功探测的非空选项能证明某个参数不受支持。
        self.options = set(options) if options else None
        self.auto_probe = False
        self.probe_result = None
        self._batch = None
        self._stopped = False
        self._paused = False
        self._ready = Event()
        self._ready.set()
        self._output = ToolLogBuffer(self.log.emit)
        self._cancel = cancel
        self._capture_srt = capture_srt
        self._task = task
        self._timeout = timeout
        self.candidate = None
        self.returncode = None

    def _cancelled(self):
        if not self._stopped and self._cancel and self._cancel():
            self.stop()
        return self._stopped

    # ── 外部控制 ──
    def stop(self) -> None:
        """请求停止：当前文件会被结束（含它的子进程），队列不再继续。"""
        self._stopped = True
        self._ready.set()

    @property
    def is_paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        """请求暂停：**当前文件跑完**后挂起（中途打断会留下半成品字幕）。"""
        if self._stopped:
            return
        self._ready.clear()
        self._paused = True

    def resume(self) -> None:
        self._paused = False
        self._ready.set()

    # ── 主流程 ──
    def run(self) -> None:
        self.stats = dict(ok=0, fail=0, fails=[], skipped=0, total=len(self.files))
        try:
            self._run_batch()
        except Exception as exc:
            self.stats["error"] = str(exc) or type(exc).__name__
            self.log.emit(f"字幕任务异常中止：{self.stats['error']}")
        finally:
            self._output.flush()
            self.stats["cancelled"] = self._stopped
            self.finished.emit(self.stats)

    def _run_batch(self) -> None:
        cfg = self.cfg
        stats = self.stats
        total = len(self.files)
        if self._capture_srt and (total != 1 or cfg.whisper_sub_formats != "srt"):
            raise ValueError("复核模式每次只能处理一份 SRT")
        self._batch = batch = BatchProgress(total, "准备字幕", self.task_status.emit)
        self.log.emit(f"开始批量生成字幕：共 {total} 个文件")
        self.log.emit(f"识别工具：{whisper_tool.describe_exe(self.infer_exe)}")

        requested = self._arguments(whisper_tool.output_formats(cfg.whisper_sub_formats))
        skipped = whisper_tool.skipped_arguments(requested, self.options)
        if self.options is None and not self.auto_probe:
            self.log.emit("工具参数尚未探测，将按当前设置请求隔离输出。")
        if cfg.whisper_batching and cfg.whisper_device == "cpu":
            self.log.emit("当前使用 CPU，未启用批处理。")
        if skipped:
            self.log.emit("⚠️ 以下参数当前版本的工具不支持，已跳过：" + "、".join(skipped))

        for index, path in enumerate(self.files):
            if self._cancelled():
                break
            if self._paused and not self._stopped:
                batch.paused()
                self._ready.wait()
            if self._stopped:
                break

            name = Path(path).name
            batch.start(name, phase="准备字幕")
            self.log.emit(f"[{datetime.now():%H:%M:%S}] ({index + 1}/{total}) {name}")
            self._last_skipped = False
            try:
                success, note = self._one(path)
            except Exception as exc:
                # Directory creation, hashing and journal setup precede _one's
                # transaction. A failure there must still release the queue.
                success, note = False, str(exc) or type(exc).__name__
            finally:
                self._flush_tool_lines()
            self.log.emit(f"{name} · {note}")
            if self._stopped and not success:
                break  # An interrupted item was neither completed nor failed.
            skipped_item = success and self._last_skipped
            if skipped_item:
                stats["skipped"] += 1
            elif success:
                stats["ok"] += 1
                self.generated.emit(path)
            else:
                stats["fail"] += 1
                stats["fails"].append((path, note))
            batch.finish(success, skipped=skipped_item)
            self.file_done.emit(path, success, note)
            if total:
                self.progress.emit(int((index + 1) / total * 100))

        state = "已停止" if self._stopped else "处理结束"
        self.log.emit(
            f"{state}：成功 {stats['ok']} / 失败 {stats['fail']} / 跳过 {stats['skipped']}"
        )

    def _arguments(self, formats):
        cfg = self.cfg
        return dict(
            task=self._task,
            model=cfg.whisper_model,
            device=cfg.whisper_device,
            compute_type=cfg.whisper_compute_type,
            audio_suffixes=cfg.whisper_audio_suffixes
            or whisper_tool.default_audio_suffixes(cfg.video_extensions),
            sub_formats=",".join(formats),
            overwrite=cfg.whisper_overwrite,
            language=cfg.whisper_language,
            enable_batching=cfg.whisper_batching and cfg.whisper_device != "cpu",
            batch_size=cfg.whisper_batch_size,
            max_batch_size=cfg.whisper_max_batch_size,
            merge_segments=cfg.whisper_merge_segments,
            vad_threshold=cfg.whisper_vad_threshold,
            generation_config=cfg.whisper_generation_config,
        )

    def _stage(self, phase):
        if self._batch is not None:
            self._batch.stage(phase)

    def _probe_once(self, formats):
        if not self.auto_probe or self.options is not None or self.probe_result is not None:
            return
        self._stage("读取工具参数")
        self.probe_result = whisper_tool.probe(self.infer_exe, should_stop=self._cancelled)
        if self._stopped:
            return
        if not self.probe_result.get("ok") or not self.probe_result.get("options"):
            self.log.emit("未能验证工具参数，仍请求隔离输出：" + str(self.probe_result.get("error", "")))
            return
        self.options = set(self.probe_result["options"])
        self.log.emit(f"已读取 {len(self.options)} 项工具参数。")
        skipped = whisper_tool.skipped_arguments(self._arguments(formats), self.options)
        if skipped:
            self.log.emit("当前版本不支持以下参数，已跳过：" + "、".join(skipped))

    def _copy_for_legacy_tool(self, video, staged):
        """A tool without --output_dir writes beside its input. Never alias the original."""
        self._stage("复制兼容副本")
        before = video.stat()
        if shutil.disk_usage(staged).free < before.st_size:
            raise OSError("旧版工具需要视频临时副本，输出目录可用空间不足")
        self.log.emit("工具不支持指定输出目录，正在复制本项视频到隔离目录，处理后自动移除副本。")
        copy = staged / video.name
        with video.open("rb") as source, copy.open("xb") as target:
            while not self._cancelled():
                block = source.read(1024 * 1024)
                if not block:
                    break
                target.write(block)
        if self._stopped:
            raise InterruptedError("复制已停止")
        after = video.stat()
        if (copy.stat().st_size != before.st_size or after.st_size != before.st_size
                or after.st_mtime_ns != before.st_mtime_ns):
            raise OSError("复制期间视频发生变化，已中止本项")
        return copy

    @staticmethod
    def _validate(text, fmt):
        if not text.strip() or "\x00" in text:
            raise ValueError(f"{fmt} 字幕内容为空")
        if fmt == "srt":
            cues = subtitle_clean.parse_srt(text)
        elif fmt == "vtt":
            if not re.match(r"^WEBVTT(?:[ \t].*)?(?:\r?\n|$)", text):
                raise ValueError("VTT 字幕缺少有效文件头")
            cues = subtitle_clean.parse_vtt(text)[0]
        elif fmt == "lrc":
            if not re.search(r"(?m)^(?:\[\d+:[0-5]\d(?:[.:]\d{1,3})?\])+[ \t]*[^\s\[]", text):
                raise ValueError("LRC 字幕没有有效的时间标签和正文")
            return
        else:
            return
        if (not cues or len(cues) != text.count("-->")
                or any(not c["text"].strip() or c["end"] <= c["start"] for c in cues)):
            raise ValueError(f"{fmt} 字幕无法完整解析或时间范围无效")

    def _prepare_outputs(self, staged, video, formats):
        self._stage("校验字幕")
        made = subtitle_clean.find_subtitles(staged / video.name, formats)
        missing = set(formats) - {p.suffix.lower().lstrip(".") for p in made}
        if missing:
            raise ValueError("缺少请求的字幕格式：" + "、".join(sorted(missing)))
        if len({Path(p.name) for p in made}) != len(made):
            raise ValueError("工具生成多个同名字幕，无法确定要安装的文件")
        for file in made:
            if self._cancelled():
                raise InterruptedError("校验已停止")
            if file.is_symlink() or not file.resolve().is_relative_to(staged.resolve()):
                raise ValueError("字幕指向隔离目录以外的位置，已拒绝安装")
            if self._capture_srt:
                stat = file.stat()
                if stat.st_nlink != 1 or stat.st_size > 16 * 1024 * 1024:
                    raise ValueError("候选字幕文件不安全或体积异常")
            self._validate(file.read_text(encoding="utf-8-sig"), file.suffix.lower()[1:])
        if self.cfg.whisper_cleanup:
            self._stage("清理字幕")
            for file in made:
                if self._stopped:
                    raise InterruptedError("清理已停止")
                fmt = file.suffix.lower()[1:]
                text = file.read_text(encoding="utf-8-sig")
                cleaned = subtitle_clean.clean_subtitle_text(
                    text, fmt, self.cfg.whisper_cleanup_max_duration, self.cfg.whisper_cleanup_similarity
                )
                self._validate(cleaned, fmt)
                if cleaned.strip() != text.strip():
                    # The temporary file has no independent recovery lifecycle.
                    # Only final, validated outputs belong in the operation journal.
                    file.write_text(cleaned, encoding="utf-8")
        return made

    def _one(self, path: str) -> tuple:
        from utils.file_ops import file_hash, safe_replace, mapped_output_directory, OperationJournal

        cfg = self.cfg
        video = Path(path)
        original = MediaSource(video)
        self._last_skipped = False
        formats = whisper_tool.output_formats(cfg.whisper_sub_formats)
        destination = mapped_output_directory(path, cfg.whisper_output_dir, self.files)
        destination.mkdir(parents=True, exist_ok=True)
        old = subtitle_clean.find_subtitles(
            path, formats, cfg.whisper_output_dir or None, index=subtitle_clean.SubtitleIndex(strict=True)
        )
        if old and not cfg.whisper_overwrite:
            self._last_skipped = True
            return True, "已有字幕，已跳过（未新生成）"
        self._probe_once(formats)
        if self._stopped:
            return False, "已停止"
        signatures = {
            p: file_hash(p) for p in old if p.parent == destination and not p.is_symlink()
        }
        legacy = self.options is not None and "--output_dir" not in self.options
        installed = []
        journal = None
        try:
            with tempfile.TemporaryDirectory(prefix=".toolkit-infer-", dir=destination) as temporary:
                staged = Path(temporary)
                source = self._copy_for_legacy_tool(video, staged) if legacy else video
                if self._cancelled():
                    raise InterruptedError("已停止")
                self._stage("运行识别引擎")
                result = whisper_tool.run_one(
                    self.infer_exe,
                    str(source),
                    options=self.options,
                    output_dir="" if legacy else str(staged),
                    on_line=self._on_tool_line,
                    should_stop=self._cancelled,
                    timeout=self._timeout,
                    **self._arguments(formats),
                )
                self._flush_tool_lines()
                self.returncode = result.get("code")
                if result.get("error") or self.returncode != 0 or self._cancelled():
                    return False, result.get("error") or "识别失败或已停止"
                original.verify()
                made = self._prepare_outputs(staged, video, formats)
                if self._capture_srt:
                    if len(made) != 1 or self._cancelled():
                        return False, "未得到唯一可复核的 SRT"
                    self.candidate = made[0].read_bytes()
                    return True, "已读回候选字幕，尚未安装"
                journal = OperationJournal()
                self._stage("安装字幕")
                for file in made:
                    target = destination / file.name
                    if target.is_symlink():
                        raise OSError("目标为链接，已拒绝覆盖")
                    result = safe_replace(
                        file, target,
                        journal=journal,
                        allow_overwrite=cfg.whisper_overwrite and target in signatures,
                        expected_target_hash=signatures.get(target),
                        validator=original.verify,
                        should_stop=self._cancelled,
                        kind="subtitle_generate",
                    )
                    if not result["ok"]:
                        raise OSError(result["error"])
                    installed.append(result)
                return True, "新字幕已生成：" + "、".join(formats)
        except Exception as exc:
            errors = []
            if installed:
                self._stage("回滚字幕")
            for operation in reversed(installed):
                try:
                    recovered = journal.restore(operation["operation_id"])
                    if not recovered["ok"]:
                        errors.append(recovered["error"])
                except Exception as recovery_error:
                    errors.append(str(recovery_error))
            return False, str(exc) + ("；回滚需人工处理：" + "；".join(errors) if errors else "")

    def _on_tool_line(self, line: str) -> None:
        """Coalesce bursts at the source, before they flood Qt's event queue."""
        text = (line or "").rstrip()
        if text:
            self._output.append("    │ " + text)

    def _flush_tool_lines(self):
        self._output.flush()
