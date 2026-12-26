"""批量生成字幕页 —— 驱动第三方的 Faster-Whisper / TransWithAI 工具。

页面本身只是一个"编排器"：真正识别字幕的是用户自己装的 ``infer.exe``
（见 :mod:`utils.whisper_tool` 的说明）。所以这一页有三件事必须做好：

1. **工具位置可配、可自动探测**，并且把"去哪儿下、要什么前置"直接写在界面上；
2. **进度与日志要能看**，因为一个文件可能要跑几分钟；
3. **和库里的其它功能联动** —— 最实用的是「一键挑出库里缺字幕的视频」，
   不用手工一个个拖进来。
"""

from __future__ import annotations

from ui.services import busy, start_task, stop_page, CallWorker, after_stopped
from ui.services import events, TaskManager

from pathlib import Path
import copy

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from config import ToolkitConfig
from ui.tool_discovery import ToolDiscovery
from ui.processing import ProcessingPage
from ui.workflow import ActionBar
from utils import subtitle_clean, whisper_tool
from utils.library import is_junk_attachment_path
from utils.task_progress import COUNT_HINT, ETA_HINT, task_item_timing, task_summary
from workers.whisper_gen import WhisperGenWorker


def _inspect_inputs(paths, cfg, cancel, *, walk=False, exclude=()):
    """Enumerate once and retain format facts so a UI change needs no second import."""
    from utils.file_scan import iter_media_files
    from utils.file_ops import path_key
    from utils.media_types import normalize_exts, DEFAULT_VIDEO_EXTENSIONS

    errors = []
    if walk:
        paths = iter_media_files(
            paths, cfg.video_extensions, cfg.exclude_path_keywords, cancel, on_failure=errors.append,
        )
    extensions = normalize_exts(cfg.video_extensions or DEFAULT_VIDEO_EXTENSIONS)
    index = subtitle_clean.SubtitleIndex(cancel, strict=True)
    formats = set(subtitle_clean.SUPPORTED_FORMATS)
    result, aux = {}, 0
    excluded = {path_key(p) for p in exclude}
    for raw in paths:
        if cancel():
            break
        path = Path(raw)
        key = str(path)
        if key in result or (excluded and path_key(path) in excluded) or path.suffix.lower() not in extensions:
            continue
        if is_junk_attachment_path(key):
            aux += 1
            continue
        if not walk and not path.is_file():
            continue
        matches = subtitle_clean.find_subtitles(
            path, formats, cfg.whisper_output_dir or None, index=index
        )
        result[key] = {p.suffix.lower().lstrip(".") for p in matches}
    if errors:
        raise OSError(f"有 {len(errors)} 个路径无法访问。{errors[0]}")
    return result, aux


class SubtitleGenPage(ProcessingPage):
    """批量生成字幕。"""

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.worker: WhisperGenWorker | None = None
        self.scanner: CallWorker | None = None
        self._candidates = {}
        self._visible = set()
        self._indexed_output = cfg.whisper_output_dir
        self._monitoring = False
        #: 工具支持的选项集合；None = 还没探测过
        self.tool_options = None
        self._setup_ui()
        from ui.media_controls import MediaDefaults

        self.media_defaults = MediaDefaults(
            cfg, whisper_tool_path=self.input_tool, whisper_output_dir=self.input_out,
            whisper_model=self.combo_model, whisper_sub_formats=self.combo_formats,
        )
        self._tool = ToolDiscovery(self, whisper_tool.EXE_NAME, whisper_tool.find_infer_exe)
        self.input_tool.textChanged.connect(self._sync_batch_options)
        self.combo_device.currentIndexChanged.connect(self._sync_batch_options)
        self.chk_batch.toggled.connect(self._sync_batch_options)
        self.list_files.paths_changed.connect(self._remember_removal)
        self.combo_formats.currentTextChanged.connect(self._refilter)
        self.input_out.editingFinished.connect(self._check_output)
        self._sync_batch_options()
        self._refresh_tool_status()
        TaskManager.instance().changed.connect(self._sync_progress)

    # ── 界面 ──
    def _setup_ui(self) -> None:
        self.chk_only_missing = QCheckBox("仅加入缺字幕的视频")
        self.chk_only_missing.setChecked(True)
        self.chk_only_missing.setToolTip("取消勾选后，才可选择是否覆盖已有字幕。")
        self._processing_ui(
            "批量生成字幕", whisper_tool, "whisper_tool_path", "从库筛选缺字幕", self._scan_missing,
            filter_control=self.chk_only_missing,
            hint="可直接补齐一个目录的缺失字幕，或先添加视频核对清单。",
            parameters="识别模型与批处理",
        )
        self.btn_scan.setToolTip("从已选媒体库中读取没有同名字幕的视频")
        self.lbl_patch = QLabel()
        self.lbl_patch.setWordWrap(True)
        self.lbl_patch.setProperty("cssClass", "subtitle")
        self.tool_notes.addWidget(self.lbl_patch)
        self.btn_patch = QPushButton("修补编码问题")
        self.btn_patch.setToolTip("针对第三方工具的 UnicodeEncodeError，修补前自动备份原文件。")
        self.btn_patch.clicked.connect(self._apply_encoding_patch)
        self.extra_tools.insertWidget(0, self.btn_patch)

    def _build_param_group(self):
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(4, 4, 4, 4)

        r1 = QHBoxLayout()
        r1.addWidget(QLabel("设备："))
        self.combo_device = QComboBox()
        self.combo_device.setAccessibleName("识别设备")
        for val, text in (
            ("cuda", "GPU（cuda，快）"),
            ("cpu", "CPU（慢但不挑显卡）"),
            ("auto", "自动"),
        ):
            self.combo_device.addItem(text, val)
        self._select(self.combo_device, self.cfg.whisper_device)
        r1.addWidget(self.combo_device)

        r1.addWidget(QLabel("模型："))
        self.combo_model = QComboBox()
        self.combo_model.setAccessibleName("识别模型")
        self.combo_model.setEditable(True)
        self.combo_model.addItem("引擎自带默认", "")
        for m in whisper_tool.MODEL_CHOICES[1:]:
            self.combo_model.addItem(m, m)
        self._select(self.combo_model, self.cfg.whisper_model)
        r1.addWidget(self.combo_model, 1)
        lay.addLayout(r1)
        batch = QHBoxLayout()
        self.chk_batch = QCheckBox("批处理加速")
        self.chk_batch.setChecked(self.cfg.whisper_batching)
        batch.addWidget(self.chk_batch)
        self.batch_size_label = QLabel("批大小")
        batch.addWidget(self.batch_size_label)
        self.spin_batch = QSpinBox()
        self.batch_size_label.setBuddy(self.spin_batch)
        self.spin_batch.setRange(1, 512)
        self.spin_batch.setValue(max(1, int(self.cfg.whisper_batch_size or 8)))
        batch.addWidget(self.spin_batch)
        self.batch_note = QLabel()
        self.batch_note.setWordWrap(True)
        self.batch_note.setProperty("cssClass", "subtitle")
        batch.addWidget(self.batch_note, 1)
        lay.addLayout(batch)
        return box

    def _build_output(self):
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        r1 = QHBoxLayout()
        r1.addWidget(QLabel("字幕格式"))
        self.combo_formats = QComboBox()
        self.combo_formats.setAccessibleName("字幕格式")
        self.combo_formats.setToolTip("支持 srt、vtt、txt、lrc。多种格式用英文逗号分隔。")
        self.combo_formats.setEditable(True)
        for v in ("srt", "srt,vtt", "srt,vtt,txt", "srt,vtt,lrc"):
            self.combo_formats.addItem(v, v)
        self._select(self.combo_formats, self.cfg.whisper_sub_formats)
        r1.addWidget(self.combo_formats)
        self.chk_cleanup = QCheckBox("去重并拆分长句")
        self.chk_cleanup.setChecked(self.cfg.whisper_cleanup)
        r1.addWidget(self.chk_cleanup)
        self.chk_overwrite = QCheckBox("覆盖已有字幕")
        self.chk_overwrite.setChecked(self.cfg.whisper_overwrite)
        self.chk_overwrite.setVisible(not self.chk_only_missing.isChecked())
        self.chk_only_missing.toggled.connect(self.chk_overwrite.setHidden)
        r1.addWidget(self.chk_overwrite)
        r1.addStretch()
        lay.addLayout(r1)
        lay.addLayout(self._output_path(self.cfg.whisper_output_dir))
        return box


    def _build_control_group(self) -> QWidget:
        self.progress = QProgressBar()
        self.progress.setValue(0)
        self.btn_start = QPushButton("开始生成")
        self.btn_start.setProperty("cssClass", "accent")
        self.btn_start.clicked.connect(self._start)
        self.btn_pause = QPushButton("暂停")
        self.btn_pause.setToolTip("当前文件生成结束后暂停，避免留下未完成的字幕。")
        self.btn_pause.setEnabled(False)
        self.btn_pause.clicked.connect(self._toggle_pause)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop)
        self.lbl_status = QLabel("只处理缺字幕的视频，已有字幕会跳过。")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setToolTip(COUNT_HINT + "\n" + ETA_HINT)
        self.btn_quick = QPushButton("选目录并补缺…")
        self.btn_quick.setToolTip("仅扫描所选目录及子目录，补齐缺字幕的视频。保留当前清单，不覆盖文件。")
        self.btn_quick.clicked.connect(self._quick_folder)
        self.chk_only_missing.toggled.connect(self._filter_changed)
        return ActionBar(self.btn_start, secondary=(self.btn_quick,), running=(self.btn_pause, self.btn_stop),
                         status=self.lbl_status, progress=self.progress)

    def _filter_changed(self, checked):
        self.btn_quick.setVisible(checked)
        self._refilter()
        self.lbl_status.setText(
            "只处理缺字幕的视频，已有字幕会跳过。" if checked
            else "已恢复本次导入的全部视频，请核对覆盖选项。"
        )

    # ── 小工具 ──
    def _select(self, combo: QComboBox, value: str) -> None:
        idx = combo.findData(value)
        if idx < 0 and combo.isEditable():
            combo.setEditText(value or "")
        elif idx >= 0:
            combo.setCurrentIndex(idx)


    def _probe(self) -> None:
        if busy(self):
            return
        exe = self._tool.for_action(self._probe)
        if not exe:
            return
        self.tool_options = None
        self._sync_batch_options()
        self._probe_worker = CallWorker(lambda cancel: whisper_tool.probe(exe, should_stop=cancel))
        self._probe_worker.result.connect(self._on_tool_probe)
        self._probe_worker.error.connect(self.log_panel.log_error)
        self._probe_worker.finished.connect(self._probe_ended)
        self.lbl_status.setText("正在读取字幕工具能力…")
        if start_task(self, self._probe_worker, "读取字幕工具能力"):
            self.btn_stop.setEnabled(True)
        else:
            self.lbl_status.setText("探测未启动，请查看任务中心。")

    def _probe_ended(self):
        self.btn_stop.setEnabled(False)
        if self._probe_worker._stopped:
            self.lbl_status.setText("已取消探测，当前参数保持不变。")

    def _refresh_tool_status(self) -> None:
        exe = self._show_tool_status()

        if not exe:
            self.lbl_patch.setText("")
            self.btn_patch.setEnabled(False)
            return
        src = whisper_tool.find_infer_source(str(exe))
        if not src:
            self.lbl_patch.setText(
                "未找到可修补源码。若出现 UnicodeEncodeError，请检查工具版本和目录。"
            )
            self.btn_patch.setEnabled(False)
            return
        patched = whisper_tool.is_encoding_patched(src)
        self.btn_patch.setEnabled(not patched)
        self.lbl_patch.setText(
            "已检测到编码补丁。识别能力以运行结果为准。"
            if patched else "未检测到编码补丁。若遇到 UnicodeEncodeError，可尝试修补。"
        )

    def _apply_encoding_patch(self) -> None:
        # Never patch an unrelated automatically discovered executable.
        exe = self._tool.current()
        if not exe:
            self._show_hint()
            return
        changed, note, src = whisper_tool.patch_encoding(str(exe))
        if src:
            self.log_panel.log(f"目标文件：{src}")
        if changed:
            self.log_panel.log_success(note)
            self.log_panel.log_info("现在可以开始生成字幕了。")
        else:
            self.log_panel.log_info(note)
        self._refresh_tool_status()

    def _show_hint(self) -> None:
        QMessageBox.information(self, "怎么获取识别工具", whisper_tool.prerequisites_hint())


    def _wanted_formats(self) -> list:
        return [
            f.strip()
            for f in (self._combo_value(self.combo_formats) or "srt").split(",")
            if f.strip()
        ]

    def _wanted_set(self):
        return {f.lower().lstrip(".") for f in self._wanted_formats()}

    def _remember_removal(self, paths):
        current = set(paths)
        for path in self._visible - current:
            self._candidates.pop(path, None)
        self._visible = current

    def _clear(self):
        if not busy(self):
            self._candidates.clear()
            self._visible.clear()
            super()._clear()

    def _refilter(self):
        if not self._candidates:
            return
        wanted = self._wanted_set()
        only_missing = self.chk_only_missing.isChecked()
        paths = [p for p, found in self._candidates.items() if not only_missing or not wanted & found]
        if paths != self.list_files.get_all_paths():
            with QSignalBlocker(self.list_files):
                self.list_files.clear()
                self.list_files.add_items((p, p) for p in paths)
        self._visible = set(paths)
        self._update_count()
        hidden = len(self._candidates) - len(paths)
        if hidden:
            self.queue_menu.setEnabled(True)
            self.btn_clear.setEnabled(True)
            self.lbl_count.setText(f"待生成 {len(paths)} 个　已有字幕 {hidden} 个")

    def _input_config(self):
        cfg = copy.deepcopy(self.cfg)
        cfg.whisper_output_dir = self.input_out.text().strip()
        return cfg

    def _apply_inputs(self, data, *, quiet=False, replace=False):
        found, aux = data
        before = set(self.list_files.get_all_paths())
        if replace:
            self._candidates.clear()
        self._candidates.update(found)
        self._indexed_output = self.input_out.text().strip()
        self._refilter()
        if not self._candidates and replace:
            self.list_files.clear()
        stats = dict(added=len(self._visible - before), aux=aux,
                     has_sub=len(set(found) - self._visible))
        self._last_import_stats = stats
        if not quiet:
            text = f"新增 {stats['added']} 个视频，跳过 {stats['has_sub']} 个已有字幕的视频"
            if aux:
                text += f"，忽略 {aux} 个附属视频"
            self.lbl_status.setText(text)
            self.log_panel.log_info(text)
        return stats

    def _scan_inputs(self, paths, *, library=False, quick=False, refresh=False, quiet=False):
        if busy(self):
            return
        cfg = self._input_config()
        existing = tuple(self._candidates)
        manual = tuple(self.list_files.get_all_paths())
        paths = tuple(paths)
        wanted = self._wanted_set()
        self.lbl_status.setText("正在检查视频和已有字幕…")

        def inspect(cancel):
            if library:
                from utils import library_source
                items = library_source.collect(
                    cfg, exclude_keywords=cfg.exclude_path_keywords,
                    log=lambda _: None, should_stop=cancel,
                )
                inputs = [*existing, *(item.path for item in items if item.path)]
                return _inspect_inputs(inputs, cfg, cancel)
            if refresh:
                return _inspect_inputs(existing, cfg, cancel)
            excluded = (*existing, *manual) if quick else ()
            return _inspect_inputs(paths, cfg, cancel, walk=True, exclude=excluded)

        def apply(data):
            if (self.scanner is not worker or worker._stopped
                    or cfg.whisper_output_dir != self.input_out.text().strip()):
                self.lbl_status.setText("输入已更改，未使用旧扫描结果。")
                return
            if not quick:
                if library:
                    found, aux = data
                    data = ({p: formats for p, formats in found.items() if not wanted & formats}, aux)
                self._apply_inputs(data, replace=library or refresh, quiet=quiet)
                return
            if (not self.chk_only_missing.isChecked() or wanted != self._wanted_set()
                    or manual != tuple(self.list_files.get_all_paths())):
                self.lbl_status.setText("清单或格式已更改，本次未开始生成。")
                return
            found, _ = data
            missing = [p for p, matches in found.items() if not wanted & matches]
            if not missing:
                self.lbl_status.setText("所选目录没有需要补齐的字幕，已排除当前待处理清单。")
                return
            self.log_panel.log_info(f"仅补齐所选目录中的 {len(missing)} 个视频，原清单保持不变。")
            self._launch(missing, quick=True)

        worker = self.scanner = CallWorker(inspect)
        worker.result.connect(lambda data: after_stopped(self, lambda: apply(data)))
        worker.error.connect(self.log_panel.log_error)
        worker.error.connect(self.lbl_status.setText)
        worker.finished.connect(self._inspection_ended)
        if start_task(self, worker, "检查视频与已有字幕"):
            self.btn_stop.setEnabled(True)
        else:
            self.lbl_status.setText("筛选未启动，请查看任务中心。")

    def _inspection_ended(self):
        if self.sender() is self.scanner:
            self.btn_stop.setEnabled(False)
            if self.scanner._stopped:
                self.lbl_status.setText("已取消检查，未启动生成。")

    def _check_output(self):
        if self._candidates and self._indexed_output != self.input_out.text().strip():
            if len(self._candidates) <= 8:
                try:
                    self._on_scan_done([])
                except OSError as exc:
                    self.lbl_status.setText(f"检查输出目录失败：{exc}")
            else:
                self._scan_inputs([], refresh=True)

    def _pick_dir(self, target):
        super()._pick_dir(target)
        self._check_output()

    def _quick_folder(self):
        if busy(self, mutating=True):
            self.lbl_status.setText("当前有写入任务，请完成后再补齐字幕。")
            return
        try:
            formats = whisper_tool.output_formats(self._combo_value(self.combo_formats))
        except ValueError as exc:
            self.lbl_status.setText(str(exc))
            return
        folder = QFileDialog.getExistingDirectory(
            self, f"选择目录并生成缺失的 {','.join(formats)} 字幕（含子目录，不覆盖，保留原清单）"
        )
        if folder:
            self._scan_inputs([folder], quick=True)

    def _add_paths(self, paths, quiet=False):
        """Transfers and ordinary file selection only update the editable queue."""
        paths = list(paths or [])
        empty = dict(added=0, aux=0, has_sub=0)
        if busy(self):
            self.lbl_status.setText("当前任务仍在进行，本次未添加视频。")
            return empty
        if len(paths) > 64 or any(Path(p).is_dir() for p in paths):
            self._scan_inputs(paths, quiet=quiet)
            return empty
        try:
            return self._apply_inputs(_inspect_inputs(paths, self._input_config(), lambda: False), quiet=quiet)
        except OSError as exc:
            self.lbl_status.setText(f"检查字幕失败：{exc}")
            return empty

    def _scan_missing(self):
        self._scan_inputs([], library=True)

    def _on_scan_done(self, paths):
        """Apply a supplied library result to the current queue without starting a write."""
        data = _inspect_inputs([*self._candidates, *paths], self._input_config(), lambda: False)
        self._apply_inputs(data, replace=True)

    # ── 运行 ──
    def _start(self) -> None:
        self._launch(self.list_files.get_all_paths())

    def _launch(self, files, *, quick=False):
        if busy(self, mutating=True):
            self.lbl_status.setText("其他写入任务正在运行，请在任务中心查看。")
            return
        if self.worker and self.worker.isRunning():
            return
        if not files:
            self.lbl_status.setText("请先添加视频或从媒体库筛选。")
            return
        try:
            formats = whisper_tool.output_formats(self._combo_value(self.combo_formats))
        except ValueError as exc:
            self.log_panel.log_error(str(exc))
            self.lbl_status.setText("请检查输出格式")
            return
        self.combo_formats.setEditText(",".join(formats))
        exe = self._tool.for_action(lambda: self._launch(files, quick=quick))
        if not exe:
            return
        self._apply_params()
        self._save_tool_path()
        self.progress.setValue(0)
        request = copy.deepcopy(self.cfg)
        if quick or self.chk_only_missing.isChecked():
            # The file may have gained a subtitle since it joined the queue.
            request.whisper_overwrite = False
        self.worker = WhisperGenWorker(request, files, exe, self.tool_options)
        self.worker.auto_probe = self.tool_options is None
        self.worker.quick = quick
        self._generated_formats = set(formats)
        self.worker.log.connect(self.log_panel.log)
        self.worker.progress.connect(self.progress.setValue)
        self.worker.generated.connect(self._on_generated)
        self.worker.finished.connect(self._on_finished)
        if start_task(self, self.worker):
            self._set_running(True)
            self._sync_progress()
        else:
            self.lbl_status.setText("未启动，请查看日志")

    def _apply_params(self) -> None:
        self.cfg.whisper_device = self.combo_device.currentData() or "cuda"
        self.cfg.whisper_model = self._combo_value(self.combo_model)
        self.cfg.whisper_sub_formats = self._combo_value(self.combo_formats)
        self.cfg.whisper_output_dir = self.input_out.text().strip()
        self.cfg.whisper_overwrite = self.chk_overwrite.isChecked()
        self.cfg.whisper_batching = self.chk_batch.isChecked()
        self.cfg.whisper_batch_size = self.spin_batch.value()
        self.cfg.whisper_cleanup = self.chk_cleanup.isChecked()
        self.media_defaults.remember("whisper_model", "whisper_sub_formats", "whisper_output_dir")
        try:
            self.cfg.save()
        except Exception as e:  # noqa: BLE001
            self.log_panel.log_warning(f"参数已生效，但写入配置失败：{e}")

    def _toggle_pause(self) -> None:
        if not self.worker:
            return
        if self.worker.is_paused:
            self.worker.resume()
            self.btn_pause.setText("暂停")
        else:
            self.worker.pause()
            self.btn_pause.setText("继续")

    @staticmethod
    def _combo_value(combo) -> str:
        if combo.currentText() == combo.itemText(combo.currentIndex()):
            value = combo.currentData()
            return str(value) if value is not None else ""
        return combo.currentText().strip()

    def _stop(self) -> None:
        if busy(self):
            stop_page(self)
            self.btn_pause.setEnabled(False)
            self.btn_stop.setEnabled(False)
            self.lbl_status.setText("正在停止…")

    def _sync_progress(self):
        if self._monitoring:
            for entry in TaskManager.instance()._active.values():
                if entry["worker"] is self.worker:
                    record = entry["record"]
                    timing = task_item_timing(record)
                    self.lbl_status.setText(task_summary(record) + ("\n" + timing if timing else ""))
                    if record["status"] == "stopping":
                        self.btn_pause.setEnabled(False)
                        self.btn_stop.setEnabled(False)
                    break

    def _on_generated(self, path: str) -> None:
        if path in self._candidates:
            self._candidates[path].update(self._generated_formats)
        # A sidecar does not change the video identity or its visual review.
        events.subtitles_changed.emit([path])

    def _on_finished(self, stats: dict) -> None:
        detected = getattr(self.worker, "probe_result", None)
        if detected and detected.get("ok"):
            self.tool_options = detected["options"]
            self._refresh_tool_status()
            after_stopped(self, self._sync_batch_options)
        self._set_running(False)
        if not getattr(self.worker, "quick", False):
            self._refilter()
        elif stats.get("fails"):
            retry = {p: set() for p, _ in stats["fails"]}
            self._apply_inputs((retry, 0), quiet=True)
        skipped = stats.get("skipped", 0)
        done = stats["ok"] + stats["fail"] + skipped
        if stats.get("cancelled"):
            state = "已取消"
        elif stats.get("error") or stats["fail"]:
            state = "有失败项，请查看日志"
        else:
            state = "完成"
        self.lbl_status.setText(
            f"{state} · 已完成 {done}/{stats.get('total', done)}\n"
            f"成功 {stats['ok']}　失败 {stats['fail']}　跳过 {skipped}"
        )

    def _set_running(self, running: bool) -> None:
        self._monitoring = running
        self.btn_start.setEnabled(not running)
        self.btn_pause.setEnabled(running)
        self.btn_stop.setEnabled(running)
        self._sync_batch_options()
        self.btn_pause.setText("暂停")
        if running:
            self.lbl_status.setText("正在运行…")

    def _sync_batch_options(self):
        supported = self.tool_options is None or "--enable_batching" in self.tool_options
        cpu = self.combo_device.currentData() == "cpu"
        enabled = not cpu and supported and not self._monitoring
        self.chk_batch.setEnabled(enabled)
        if cpu:
            note = "CPU 模式不启用批处理，保留原偏好。"
        elif not supported:
            note = "当前工具未提供批处理选项。"
        else:
            note = "显存不足时可关闭批处理。"
        self.chk_batch.setToolTip(note)
        self.batch_note.setText(note)
        adjustable = self.tool_options is None or "--batch_size" in self.tool_options
        self.batch_size_label.setVisible(not cpu and supported and self.chk_batch.isChecked())
        self.spin_batch.setVisible(not cpu and supported and self.chk_batch.isChecked())
        self.spin_batch.setEnabled(enabled and adjustable and self.chk_batch.isChecked())
        self.spin_batch.setToolTip(note if adjustable else "当前工具不支持设置批大小。")

    # ── 退出时收尾 ──
    def shutdown(self) -> None:
        stop_page(self)

    def _on_tool_probe(self, info):
        if not info.get("ok"):
            self.lbl_status.setText("探测失败，请核对工具路径或日志。")
            self.log_panel.log_error(info.get("error") or "能力探测失败")
            return
        self.tool_options = info["options"]
        self.lbl_status.setText(f"已读取 {len(self.tool_options)} 项工具参数。")
        after_stopped(self, self._sync_batch_options)
        self._refresh_tool_status()
        self.log_panel.log_success("已读取工具真实支持的参数。")
        if "--output_dir" not in self.tool_options:
            self.log_panel.log_warning(
                "此版本不支持指定输出目录。为保护原文件，每次会在输出目录临时复制一个视频。"
            )
