"""字幕缺失检测页面 — 扫描视频目录，找出没有字幕文件的视频。"""

from __future__ import annotations

from ui.services import busy, start_task, stop_page, events, CallWorker, after_stopped
from ui.workflow import ActionBar, PageHeader

import json
import os

from PySide6.QtCore import Qt, QTimer, QSignalBlocker
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QProgressBar,
    QAbstractItemView,
)

from config import ToolkitConfig
from ui.media_controls import MediaDefaults
from ui.widgets import (
    DragDropListWidget,
    FileInputActions,
    accept_url_drag,
    receive_url_drop,
)
from utils import subtitle_clean
from workers.scanner import FileScannerWorker


class SubtitlePage(QWidget):
    """后台扫描视频目录，检测缺少同名或带语言标记字幕的视频。"""

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._directories: set[str] = set()
        self._checked: set[str] = set()  # 已检查路径（断点续传）
        self._aux_skipped = 0  # 本次扫描被忽略的预告片/主题视频数
        self._worker: FileScannerWorker | None = None
        self._refresh_pending = False
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(300)
        self._refresh_timer.timeout.connect(self._refresh_when_idle)
        self.setAcceptDrops(True)
        self._setup_ui()
        self.media_defaults = MediaDefaults(cfg, min_video_size_mb=self.spin_size)
        self._load_state()
        events.media_changed.connect(self._queue_refresh)
        events.subtitles_changed.connect(self._queue_refresh)

    @staticmethod
    def _state_file() -> str:
        """断点续传状态文件路径。

        不写成类常量：``from config import DATA_DIR`` 是导入期绑定，
        运行时重定向数据目录后（测试/便携模式）类常量会指向旧路径。
        """
        from config import DATA_DIR

        return str(DATA_DIR / "subtitle_state.json")

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        layout.addWidget(PageHeader("字幕缺失检测", "添加视频或目录并扫描，再将缺字幕的视频发送到批量生成。"))

        set_row = QHBoxLayout()
        set_row.addWidget(FileInputActions(self, self._on_dirs_dropped))
        set_row.addStretch()
        minimum = QLabel("最小文件")
        set_row.addWidget(minimum)
        self.spin_size = QSpinBox()
        minimum.setBuddy(self.spin_size)
        self.spin_size.setRange(0, 1_000_000)
        self.spin_size.setSuffix(" MB")
        self.spin_size.setSpecialValueText("不限")
        self.spin_size.setValue(self.cfg.min_video_size_mb)
        self.spin_size.setMinimumWidth(104)
        set_row.addWidget(self.spin_size)
        self.btn_clear = QPushButton("清空")
        self.btn_clear.setToolTip("移除扫描范围和结果，磁盘上的文件不受影响。")
        self.btn_clear.clicked.connect(self._clear_all)
        set_row.addWidget(self.btn_clear)
        layout.addLayout(set_row)

        self.dir_list = DragDropListWidget()
        self.dir_list.paths_changed.connect(self._sync_directories)
        self.dir_list.setMaximumHeight(120)
        self.dir_list.files_dropped.connect(self._on_dirs_dropped)
        layout.addWidget(self.dir_list)

        self.btn_add = self.findChild(FileInputActions).folders_button
        self.btn_start = QPushButton("开始扫描")
        self.btn_start.setProperty("cssClass", "accent")
        self.btn_start.clicked.connect(self._start_scan)
        self.btn_pause = QPushButton("暂停")
        self.btn_pause.setEnabled(False)
        self.btn_pause.clicked.connect(self._toggle_pause)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop_scan)
        self.btn_generate = QPushButton("发送缺失清单")
        self.btn_generate.setToolTip("只发送选中项，未选择时发送全部。发送前重新确认是否仍缺字幕。")
        self.btn_generate.setEnabled(False)
        self.btn_generate.clicked.connect(self._send_to_generator)
        self.status_label = QLabel("添加视频或文件夹后开始扫描。")
        self.status_label.setProperty("cssClass", "muted-label")
        self.progress = QProgressBar()
        self.progress.setValue(0)
        self.result_caption = QLabel("缺字幕的视频")
        layout.addWidget(self.result_caption)
        self.result_list = DragDropListWidget()
        self.result_list.setAccessibleName("缺字幕的视频")
        self.result_list.setAcceptDrops(False)
        self.result_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.result_list.paths_changed.connect(self._sync_results)
        self.result_list.itemSelectionChanged.connect(self._sync_results)
        layout.addWidget(self.result_list, 1)
        self._action_footer = ActionBar(
            self.btn_start, secondary=(self.btn_generate,), running=(self.btn_pause, self.btn_stop),
            status=self.status_label, progress=self.progress,
        )
        layout.addWidget(self._action_footer)

    def _sync_results(self):
        count = self.result_list.count()
        selected = len(self.result_list.selectedItems())
        self.result_caption.setText(
            f"缺字幕的视频 · {count} 个　可多选拖出，发送前会再次核对" if count else "缺字幕的视频"
        )
        self.btn_generate.setText(f"发送选中 {selected} 项" if selected else "发送全部缺失项")
        self.btn_generate.setEnabled(bool(count))

    # ── 拖拽支持（页面级 + 列表级） ──
    def _sync_directories(self, paths: list) -> None:
        if self._directories.difference(paths):
            self.result_list.clear()
            self._checked.clear()
            self.progress.setValue(0)
            self.status_label.setText("输入已更改，请重新扫描。")
            self._save_state()
        self._directories = set(paths)

    def _queue_refresh(self, _paths):
        # Generation emits once per file. Avoid rescanning every directory on
        # every notification while this page is hidden or a scan is in flight.
        self._refresh_pending = True
        if self.isVisible():
            self._refresh_timer.start()

    def showEvent(self, event):
        super().showEvent(event)
        if self._refresh_pending:
            self._refresh_timer.start()

    def _refresh_when_idle(self):
        if not self.isVisible() or not self._refresh_pending:
            return
        if busy(self):
            self._refresh_timer.start()
            return
        self._refresh_missing(background=True)

    def _refresh_missing(self, *, background=False, send=False):
        self._refresh_pending = False
        formats = tuple(self.cfg.subtitle_extensions or [".srt"])
        output = self.cfg.whisper_output_dir or None
        paths = self.result_list.get_all_paths()
        selected = {item.data(Qt.UserRole) for item in self.result_list.selectedItems()}
        requested = selected if send and selected else None
        if not paths:
            if send:
                self.status_label.setText("清单为空，请先扫描缺失字幕。")
            return

        def check(cancel):
            index = subtitle_clean.SubtitleIndex(cancel, strict=True)
            remaining = []
            for path in paths:
                if cancel():
                    break
                if requested is not None and path not in requested:
                    remaining.append(path)
                    continue
                if os.path.isfile(path) and not subtitle_clean.find_subtitles(
                    path, formats, output, index=index
                ):
                    remaining.append(path)
            return remaining

        def apply(remaining):
            if (
                self._refresh_pending or paths != self.result_list.get_all_paths()
                or formats != tuple(self.cfg.subtitle_extensions or [".srt"])
                or output != (self.cfg.whisper_output_dir or None)
            ):
                self.status_label.setText("文件已变化，请重新核对后再发送。")
                return
            transfer = [p for p in remaining if requested is None or p in requested]
            self.status_label.setText(f"缺失清单剩余 {len(remaining)} 项")
            if remaining != paths:
                with QSignalBlocker(self.result_list):
                    self.result_list.clear()
                    self._on_missing_batch(remaining)
                    for i, path in enumerate(remaining):
                        if path in selected:
                            self.result_list.item(i).setSelected(True)
                self._sync_results()
                self._save_state()
            if send and transfer:
                events.subtitle_ready.emit(transfer)
            elif send:
                self.status_label.setText("所选范围已无可发送的缺字幕视频，未转交其他项目。")

        if not background:
            apply(check(lambda: False))
            return
        self._refresh_worker = CallWorker(check)
        self._refresh_worker.result.connect(apply)
        self._refresh_worker.finished.connect(lambda: after_stopped(self, self._sync_results))
        self._refresh_worker.error.connect(
            lambda message: self.status_label.setText(f"核对失败，清单未发送：{message}")
        )
        start_task(self, self._refresh_worker, "核对缺字幕清单")

    def _send_to_generator(self):
        if busy(self):
            return
        self._refresh_missing(background=True, send=True)

    def dragEnterEvent(self, event):
        accept_url_drag(self, event)

    def dropEvent(self, event):
        receive_url_drop(self, event, self._on_dirs_dropped)

    def _on_dirs_dropped(self, paths: list[str]) -> None:
        if busy(self):
            return
        normalized = [os.path.normpath(raw) for raw in paths]
        self.dir_list.add_items((os.path.basename(p) or p, p) for p in normalized
                                if os.path.isdir(p) or os.path.isfile(p))

    def _add_folder(self) -> None:
        if busy(self):
            return
        from PySide6.QtWidgets import QFileDialog

        d = QFileDialog.getExistingDirectory(self, "选择视频文件夹")
        if d:
            self._directories.add(d)
            self.dir_list.add_item(os.path.basename(d) or d, d)

    def _clear_all(self) -> None:
        if busy(self):
            return
        self._directories.clear()
        self.dir_list.clear()
        self.result_list.clear()
        self._checked.clear()
        self.progress.setValue(0)
        self.status_label.setText("等待开始")
        self._save_state()

    # ── 扫描逻辑 ──
    def _start_scan(self) -> None:
        if busy(self):
            return
        dirs = self.dir_list.get_all_paths()
        if not dirs:
            self.status_label.setText("请先添加视频或文件夹。")
            return

        self._checked.clear()
        self._refresh_pending = False
        self.status_label.setToolTip("")
        self.result_list.clear()
        self.progress.setValue(0)
        self.status_label.setText("正在枚举视频文件…")

        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_pause.setEnabled(True)
        self.btn_pause.setText("暂停")

        exts = set(self.cfg.video_extensions)
        min_bytes = self.spin_size.value() * 1024 * 1024

        self._worker = FileScannerWorker(
            dirs,
            exts,
            min_bytes,
            checked_files=self._checked,
            subtitle_formats=self.cfg.subtitle_extensions or [".srt"],
            subtitle_output_dir=self.cfg.whisper_output_dir or None,
        )
        self._worker.skipped.connect(self._on_skipped)
        self._worker.progress.connect(self._on_progress)
        self._worker.missing_batch.connect(self._on_missing_batch)
        self._worker.finished.connect(self._on_finished)
        if not start_task(self, self._worker):
            self.status_label.setText("扫描未启动。请核对任务中心。")
            self.btn_start.setEnabled(True)
            self.btn_stop.setEnabled(False)
            self.btn_pause.setEnabled(False)

    def _on_skipped(self, count: int) -> None:
        """预告片/主题视频本来就不需要字幕，跳过是正常的 —— 但要说明白。

        注意：**本页没有 `log_panel`**（那是「批量生成字幕」页的控件），
        这里只能用 `status_label`。曾经误用 log_panel 导致扫描一碰到预告片就抛
        AttributeError。
        """
        self._aux_skipped = count
        self.status_label.setText(f"已忽略 {count} 个预告片 / 主题视频（无需字幕）")

    def _on_progress(self, filename: str, pct: int) -> None:
        from PySide6.QtCore import Qt

        if self._worker and (self._worker.is_paused or self._worker.cancelled):
            return
        self.status_label.setToolTip(filename)
        self.status_label.setText(
            "正在检查 " + self.status_label.fontMetrics().elidedText(filename, Qt.ElideMiddle, 330)
        )
        self.progress.setValue(pct)

    def _on_file_found(self, filename: str, filepath: str) -> None:
        """找到视频后，检查是否已有字幕。

        **统一走 `subtitle_clean.find_subtitles`**，不要在这里自己拼
        ``base + ext`` —— 那样只认 ``xxx.srt``，会把带语言标记的
        ``xxx.chs.srt`` 判成"没有字幕"（整库视频被误报，用户实际撞到过）。
        语言标记的写法太多，这个问题在仓库里被重复犯过三次，所以只留一处实现。
        """
        formats = [str(e).lstrip(".") for e in (self.cfg.subtitle_extensions or [".srt"])]
        if subtitle_clean.find_subtitles(filepath, formats, self.cfg.whisper_output_dir or None):
            return  # 有字幕，跳过
        self.result_list.add_item(filename, filepath)

    def _on_missing_batch(self, paths):
        self.result_list.add_items((os.path.basename(path), path) for path in paths)

    def _on_finished(self, _files: list, checked: list) -> None:
        self._checked.update(checked)
        count = self.result_list.count()
        self.status_label.setText(
            f"扫描完成，{count} 个视频缺字幕。可将清单发送到批量生成。"
            if count else "扫描完成，当前范围未发现缺字幕的视频。"
        )
        stopped = self._worker and getattr(self._worker, "_stopped", False)
        stats = getattr(self._worker, "stats", {})
        if stopped:
            self.status_label.setText("扫描已取消；已发现的结果仍保留。")
        elif stats.get("fail"):
            self.progress.setValue(0)
            self.status_label.setText(
                f"扫描未完整，{stats['fail']} 项读取失败，已发现 {self.result_list.count()} 个缺字幕视频。"
            )
            self.status_label.setToolTip(stats["error"])
        else:
            self.progress.setValue(100)
        self.btn_start.setEnabled(True)
        self.btn_pause.setEnabled(False)
        self.btn_pause.setText("暂停")
        self.btn_stop.setEnabled(False)
        self._save_state()

    def _toggle_pause(self) -> None:
        if self._worker and self._worker.isRunning():
            if self._worker.is_paused:
                self._worker.resume()
                self.btn_pause.setText("暂停")
                self.status_label.setText("正在继续检查字幕…")
            else:
                self._worker.pause()
                self.btn_pause.setText("继续")
                self.status_label.setText("已请求暂停，继续后保留当前扫描进度。")

    def _stop_scan(self) -> None:
        if self._worker and self._worker.isRunning():
            self._worker.stop()
        self.btn_start.setEnabled(False)
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.status_label.setText("正在停止扫描…")

    # ── 状态持久化（断点续传） ──
    def _save_state(self) -> None:
        state = {
            "directories": self.dir_list.get_all_paths(),
            "checked_files": sorted(self._checked),
            "missing": self.result_list.get_all_paths(),
        }
        try:
            from utils.profile_runtime import atomic_json

            atomic_json(self._state_file(), state)
        except OSError as exc:
            self.status_label.setText("扫描状态未能保存：" + str(exc))

    def _load_state(self) -> None:
        if not os.path.exists(self._state_file()):
            return
        try:
            with open(self._state_file(), "r", encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict) or any(
                not isinstance(state.get(key, []), list)
                or not all(isinstance(path, str) for path in state.get(key, []))
                for key in ("directories", "checked_files", "missing")
            ):
                raise ValueError("扫描状态格式不正确")
            self.dir_list.add_items(
                (os.path.basename(d) or d, d) for d in state.get("directories", [])
            )
            self._checked = set(state.get("checked_files", []))
            self.result_list.add_items(
                (os.path.basename(fp), fp) for fp in state.get("missing", [])
            )
            self._refresh_pending = bool(self.result_list.count())
            if self._directories:
                self.status_label.setText("已恢复上次扫描状态")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.status_label.setText(f"无法恢复上次扫描状态：{exc}")

    def shutdown(self) -> None:
        self._refresh_timer.stop()
        stop_page(self)
