"""后台扫描 Worker — 通用的文件系统遍历与视频发现。"""

from pathlib import Path
from typing import List, Set, Optional
from time import monotonic

from PySide6.QtCore import QThread, Signal


class FileScannerWorker(QThread):
    """遍历目录，收集符合条件的文件路径。

    支持暂停/停止；支持传入已检查集合实现断点续传。
    """

    progress = Signal(str, int)  # 当前文件名, 进度百分比
    task_status = Signal(object)
    file_found = Signal(str, str)  # 文件名, 绝对路径
    skipped = Signal(int)  # 跳过的附属文件数（预告片/主题视频等）
    finished = Signal(list, list)  # 找到的文件路径列表, 已检查路径列表
    missing_batch = Signal(list)  # subtitle mode: paths already checked in this thread
    log = Signal(str)

    def __init__(
        self,
        directories: List[str],
        extensions: Set[str],
        min_size_bytes: int = 0,
        checked_files: Optional[Set[str]] = None,
        parent=None,
        *,
        subtitle_formats=None,
        subtitle_output_dir=None,
    ):
        super().__init__(parent)
        self._dirs = directories
        self._exts = {e.lower() for e in extensions}
        self._min_size = min_size_bytes
        self._checked: Set[str] = set(checked_files or [])
        self._paused = False
        self._stopped = False
        #: 被跳过的附属文件数（预告片 / 主题视频），供界面如实汇报
        self._skipped = 0
        self._subtitle_formats = tuple(subtitle_formats) if subtitle_formats is not None else None
        self._subtitle_output_dir = subtitle_output_dir
        self.stats = {"fail": 0, "error": ""}

    @property
    def is_paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    def stop(self) -> None:
        self._stopped = True
        self._paused = False

    @property
    def cancelled(self) -> bool:
        return self._stopped

    def run(self) -> None:
        from utils.file_scan import iter_media_files
        from utils.task_progress import BatchProgress

        results = []
        pending = []
        last_progress = 0.0
        paused_during_check = False
        status = dict(phase="枚举视频", detail="", progress=None, completed=0, total=None)
        self.task_status.emit(status)

        def report(snapshot):
            nonlocal last_progress, status
            status = snapshot
            # File checks may run by the thousands per second. Forward the
            # first item, the live item at most 10 times/sec, and a final count.
            if ((snapshot.get("current") and monotonic() - last_progress >= 0.1)
                    or snapshot["completed"] == snapshot["total"]):
                self.task_status.emit(snapshot)
                self.progress.emit(snapshot["detail"], snapshot["progress"])
                last_progress = monotonic()

        def cancelled():
            nonlocal paused_during_check
            if self._paused:
                paused_during_check = True
                self.task_status.emit(dict(status, paused=True, eta_deadline=None))
                while self._paused and not self._stopped:
                    self.msleep(100)
                if not self._stopped:
                    self.task_status.emit(dict(status, paused=False, eta_deadline=None))
            return self._stopped

        def issue(message):
            self.stats["fail"] += 1
            if not self.stats["error"]:
                self.stats["error"] = message
            self.log.emit(message)

        try:
            from utils import subtitle_clean

            index = subtitle_clean.SubtitleIndex(cancelled, strict=True)
            candidates = []
            for path in iter_media_files(
                self._dirs, video_exts=self._exts, should_stop=cancelled,
                log=self.log.emit, on_failure=issue,
            ):
                candidates.append(Path(path))
                if monotonic() - last_progress >= 0.1:
                    status = dict(status, detail=Path(path).name)
                    self.task_status.emit(status)
                    self.progress.emit(Path(path).name, 0)
                    last_progress = monotonic()
            total = len(candidates)
            if self._stopped:
                return
            last_progress = 0.0
            batch = BatchProgress(total, "核对字幕", report)
            if not total:
                status = dict(phase="核对字幕", detail="", progress=0, completed=0, total=0)
            for fp in candidates:
                if cancelled():
                    break
                key = str(fp)
                paused_during_check = False
                batch.start(fp.name)
                try:
                    skipped = key in self._checked or fp.stat().st_size < self._min_size
                    if not skipped:
                        if self._subtitle_formats is None:
                            results.append(key)
                            self.file_found.emit(fp.name, key)
                        elif not subtitle_clean.find_subtitles(
                            key, self._subtitle_formats, self._subtitle_output_dir, index=index
                        ):
                            results.append(key)
                            pending.append(key)
                            if len(pending) >= 256:
                                self.missing_batch.emit(pending)
                                pending = []
                    self._checked.add(key)
                    # An interrupted sample would include the user's pause.
                    batch.finish(True, skipped=skipped, cached=paused_during_check)
                except InterruptedError:
                    if not self._stopped:
                        issue(f"检查中断：{fp.name}")
                    break
                except OSError as exc:
                    issue(f"无法检查 {fp.name}：{exc}")
                    batch.finish(False)
        except Exception as exc:
            issue(f"扫描中断：{exc}")
        finally:
            self.stats["cancelled"] = self._stopped
            if not status.get("total") or self._stopped or self.stats["error"]:
                self.task_status.emit(status)
            if pending:
                self.missing_batch.emit(pending)
            self.finished.emit(results, list(self._checked))
