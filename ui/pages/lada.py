"""画面修复页（Lada）—— 驱动第三方的 ``lada-cli.exe``。

设计要点
--------
- **不写死任何预设/模型/设备名**：点「读取能力」后，下拉项全部来自
  ``lada-cli.exe`` 在这台机器上的真实输出（预设、检测模型、修复模型、设备）。
  用户看到的就是能用的，不会选了之后才发现名字不存在。
- **产出直接落在视频同目录**（默认），文件名 ``xxx.restored.mp4`` ——
  这样现有的「视频版本管理」页能直接认出它，两页串成一条流水线。
- **做完成校验**：Lada 偶尔会以退出码 0 结束却没写出可用文件，
  只信退出码会把"静默失败"当成功，所以产出后用 ffprobe 对一下时长。
"""

from __future__ import annotations

from ui.services import busy, start_task, stop_page, events, CallWorker, after_stopped, TaskManager

from copy import copy
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from config import ToolkitConfig
from ui.tool_discovery import ToolDiscovery
from ui.processing import ProcessingPage, collect_video_inputs
from ui.workflow import ActionBar
from utils import cpu_affinity, gpu, lada_tool
from utils.task_progress import task_summary, task_item_timing
from workers.lada_restore import LadaProbeWorker, LadaRestoreWorker


class _CensoredScan(QThread):
    """从媒体库里挑出「有码」的视频（与「视频有码检测」页同一套判定）。"""

    log = Signal(str)
    done = Signal(list)
    error = Signal(str)

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._stopped = False

    def stop(self):
        self._stopped = True

    def run(self) -> None:
        from utils import library_source
        from utils.file_ops import mapped_output_directory

        try:
            items = library_source.collect(
                self.cfg,
                log=self.log.emit,
                exclude_keywords=self.cfg.exclude_path_keywords,
                should_stop=lambda: self._stopped,
            )
        except Exception as e:  # noqa: BLE001
            self.log.emit(f"读取媒体库失败：{e}")
            self.error.emit(str(e))
            return
        picked = []
        for it in items:
            if self._stopped:
                return
            if not it.path or not Path(it.path).is_file():
                continue
            if getattr(it, "is_uncensored", False):
                continue
            # Mirror the worker's collision-safe directory and naming pattern.
            out_dir = mapped_output_directory(it.path, self.cfg.lada_output_dir)
            pattern = self.cfg.lada_output_pattern or lada_tool.OUTPUT_PATTERN
            if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
                self.error.emit("输出命名必须位于指定目录内。")
                return
            if (out_dir / pattern.replace("{orig_file_name}", Path(it.path).stem)).is_file():
                continue
            picked.append(it.path)
        self.log.emit(f"库里共 {len(items)} 个条目，其中 {len(picked)} 个判定为有码且尚未修复")
        self.done.emit(picked)


class LadaPage(ProcessingPage):
    """画面修复（需要用户自行准备 Lada）。"""

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.worker: LadaRestoreWorker | None = None
        self.probe_worker: LadaProbeWorker | None = None
        self.scanner: _CensoredScan | None = None
        self.tool_options = None
        self._ffprobe = "ffprobe"
        self._outputs = []
        self._originals = []
        self._setup_ui()
        self._device_selected = bool(cfg.lada_device)
        self._monitoring = False
        TaskManager.instance().changed.connect(self._sync_progress)
        self._auto_choice = ""
        self.combo_device.activated.connect(self._device_chosen)
        from ui.media_controls import MediaDefaults

        self.media_defaults = MediaDefaults(cfg, lada_cli_path=self.input_tool, lada_output_dir=self.input_out)
        self._tool = ToolDiscovery(self, lada_tool.EXE_NAME, lada_tool.find_lada_cli)
        self.input_affinity.setEnabled((self.cfg.lada_cpu_affinity or "auto") == "custom")
        self._refresh_tool_status()

    # ── 界面 ──
    def _device_chosen(self):
        self._device_selected = True

    def _setup_ui(self) -> None:
        self._processing_ui(
            "画面修复（Lada）", lada_tool, "lada_cli_path", "从库筛选待修复", self._scan,
            hint="添加视频并另存修复版。完成后可送到视频版本管理核对。",
            parameters="修复模型、设备与资源限制",
        )
        self.btn_scan.setToolTip("从已选范围筛选候选视频，跳过已有修复产物的文件")

    def _build_output(self):
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(self._output_path(self.cfg.lada_output_dir))
        row = QHBoxLayout()
        row.addWidget(QLabel("编码预设"))
        self.combo_preset = QComboBox()
        self.combo_preset.setAccessibleName("编码预设")
        self._fill_combo(self.combo_preset, [], self.cfg.lada_encoding_preset, "Lada 默认")
        row.addWidget(self.combo_preset, 1)
        self.chk_validate = QCheckBox("校验输出时长")
        self.chk_validate.setChecked(self.cfg.lada_validate_output)
        self.chk_validate.setToolTip("用 ffprobe 对比输入与输出时长，避免把静默失败当成成功。")
        row.addWidget(self.chk_validate)
        layout.addLayout(row)
        return box

    def _build_param_group(self):
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        model_group = QGroupBox("修复模型")
        models = QVBoxLayout(model_group)
        resource_group = QGroupBox("性能与资源限制")
        resources = QVBoxLayout(resource_group)
        lay.addWidget(model_group)
        lay.addWidget(resource_group)

        r1 = QHBoxLayout()
        r1.addWidget(QLabel("设备："))
        self.combo_device = QComboBox()
        self.combo_device.setAccessibleName("修复设备")
        self._fill_combo(self.combo_device, [], self.cfg.lada_device)
        r1.addWidget(self.combo_device)

        resources.addLayout(r1)

        r2 = QHBoxLayout()
        r2.addWidget(QLabel("检测模型："))
        self.combo_detect = QComboBox()
        self.combo_detect.setAccessibleName("检测模型")
        self._fill_combo(
            self.combo_detect, [], self.cfg.lada_detection_model, empty_label="Lada 默认"
        )
        r2.addWidget(self.combo_detect, 1)

        r2.addWidget(QLabel("修复模型："))
        self.combo_restore = QComboBox()
        self.combo_restore.setAccessibleName("修复模型")
        self._fill_combo(
            self.combo_restore, [], self.cfg.lada_restoration_model, empty_label="Lada 默认"
        )
        r2.addWidget(self.combo_restore, 1)
        models.addLayout(r2)

        clips = QHBoxLayout()
        clips.addWidget(QLabel("片段长度"))
        self.spin_clip = QSpinBox()
        self.spin_clip.setSuffix(" 帧")
        self.spin_clip.setRange(0, 2000)
        self.spin_clip.setSpecialValueText("默认")
        self.spin_clip.setValue(int(self.cfg.lada_max_clip_length or 0))
        self.spin_clip.setToolTip("0 = 用 Lada 默认（180 帧）。调高提升时序稳定性，更吃显存")
        clips.addWidget(self.spin_clip)
        models.addLayout(clips)

        self.chk_fp16 = QCheckBox("FP16（省显存）")
        self.chk_fp16.setChecked(self.cfg.lada_fp16)
        r1.addWidget(self.chk_fp16)
        self.chk_face = QCheckBox("检测并处理面部马赛克")
        self.chk_face.setChecked(self.cfg.lada_detect_face_mosaics)
        self.chk_face.setToolTip("v3 及更新的检测模型支持；可能降低对 NSFW 区域的识别率")
        clips.addWidget(self.chk_face)
        clips.addStretch()
        r1.addWidget(QLabel("并发数"))
        self.spin_workers = QSpinBox()
        self.spin_workers.setRange(1, 4)
        self.spin_workers.setValue(int(self.cfg.lada_parallel_workers or 1))
        self.spin_workers.setToolTip("每个并发各占一份显存；显存不够就保持 1")
        r1.addWidget(self.spin_workers)
        r1.addStretch()

        # ── 性能相关的两项：都只对特定硬件有意义，所以默认保守、可关、可手填 ──
        r5 = QHBoxLayout()
        self.chk_gate = QCheckBox("显存门控")
        self.chk_gate.setChecked(self.cfg.lada_vram_gate)
        self.chk_gate.setToolTip(
            "开着时：显存占用超过「高水位」就暂缓启动新任务，低于「低水位」再继续。\n"
            "开启后可根据本机显存容量查看推荐阈值。"
        )
        resources.addWidget(self.chk_gate)
        self.gate_fields = QWidget()
        self.gate_fields.setLayout(r5)
        r5.setContentsMargins(0, 0, 0, 0)
        r5.addWidget(QLabel("暂停阈值"))
        self.spin_high = QDoubleSpinBox()
        self.spin_high.setRange(1.0, 96.0)
        self.spin_high.setSingleStep(0.5)
        self.spin_high.setValue(float(self.cfg.lada_vram_high or 10.5))
        self.spin_high.setSuffix(" GB")
        r5.addWidget(self.spin_high)
        r5.addWidget(QLabel("恢复阈值"))
        self.spin_low = QDoubleSpinBox()
        self.spin_low.setRange(0.5, 96.0)
        self.spin_low.setSingleStep(0.5)
        self.spin_low.setValue(float(self.cfg.lada_vram_low or 8.5))
        self.spin_low.setSuffix(" GB")
        r5.addWidget(self.spin_low)
        btn_rec = QPushButton("推荐阈值")
        btn_rec.setToolTip("读取显卡总显存，按比例推算一组阈值（会同时填好上下两个值）")
        btn_rec.clicked.connect(self._recommend_vram)
        r5.addWidget(btn_rec)
        r5.addStretch()
        resources.addWidget(self.gate_fields)

        r6 = QHBoxLayout()
        r6.addWidget(QLabel("CPU 绑定："))
        self.combo_affinity = QComboBox()
        self.combo_affinity.addItem("自动探测 P 核", "auto")
        self.combo_affinity.addItem("不绑定（交给系统）", "off")
        self.combo_affinity.addItem("自定义核心", "custom")
        idx = self.combo_affinity.findData(self.cfg.lada_cpu_affinity or "auto")
        self.combo_affinity.setCurrentIndex(idx if idx >= 0 else 0)
        self.combo_affinity.setToolTip(
            "把修复进程绑定到指定 CPU 核心。\n"
            "· 只对 Intel 12 代及以后的混合架构（P 核 + E 核）有明显效果；\n"
            "· 其他 CPU 上会自动退回「全部核心」（等同于不绑）；\n"
            "· 绑错了可能更慢 —— 拿不准就选「不绑定」。"
        )
        self.combo_affinity.currentIndexChanged.connect(self._on_affinity_changed)
        r6.addWidget(self.combo_affinity)

        self.input_affinity = QLineEdit(self.cfg.lada_cpu_affinity_cores)
        self.input_affinity.setPlaceholderText("如 0-11 或 0-5,12-15")
        self.input_affinity.setToolTip("线程号从 0 开始；范围和逗号都可以写")
        r6.addWidget(self.input_affinity, 1)
        self.btn_detect_affinity = QPushButton("检测核心")
        self.btn_detect_affinity.setToolTip("读一次本机 CPU 拓扑，看看自动模式会绑到哪些核心")
        self.btn_detect_affinity.clicked.connect(self._detect_affinity)
        r6.addWidget(self.btn_detect_affinity)
        r6.addStretch()
        resources.addLayout(r6)

        self.lbl_perf = QLabel()
        self.lbl_perf.setWordWrap(True)
        self.lbl_perf.setProperty("cssClass", "subtitle")
        resources.addWidget(self.lbl_perf)
        self.chk_gate.toggled.connect(self._refresh_perf_hint)
        self.combo_device.currentIndexChanged.connect(self._refresh_perf_hint)
        self.spin_workers.valueChanged.connect(self._refresh_perf_hint)
        self._on_affinity_changed()
        self._refresh_perf_hint()
        return box


    def _build_control_group(self) -> QWidget:
        self.progress = QProgressBar()
        self.progress.setValue(0)
        self.btn_start = QPushButton("开始修复")
        self.btn_start.setProperty("cssClass", "accent")
        self.btn_start.clicked.connect(self._start)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop)
        self.btn_pause = QPushButton("暂停")
        self.btn_pause.setToolTip("停止分配新文件，已开始的修复完成后暂停。")
        self.btn_pause.setEnabled(False)
        self.btn_pause.clicked.connect(self._toggle_pause)
        self.btn_replace = QPushButton("送到视频版本管理")
        self.btn_replace.setToolTip("修复完成后用它把产物替换回库中对应位置")
        self.btn_replace.clicked.connect(self._send_outputs)
        self.btn_replace.setEnabled(False)
        self.lbl_status = QLabel("修复版单独保存，不覆盖原视频或已有产物。")
        return ActionBar(self.btn_start, secondary=(self.btn_replace,), running=(self.btn_pause, self.btn_stop),
                         status=self.lbl_status, progress=self.progress)

    # ── 工具定位与探测 ──
    # ── 性能相关的小工具（只做「告诉你 + 帮你填」，不替用户拍板）──
    def _on_affinity_changed(self) -> None:
        mode = self.combo_affinity.currentData()
        self.input_affinity.setVisible(mode == "custom")
        self.input_affinity.setEnabled(mode == "custom")
        info = getattr(self, "_affinity_info", {})
        if mode == "custom" and not self.input_affinity.text().strip() and info.get("cores"):
            self.input_affinity.setText(cpu_affinity.format_core_spec(info["cores"]))
        self._refresh_perf_hint()

    def _detect_affinity(self) -> None:
        if busy(self):
            return
        self._hardware_worker = CallWorker(lambda cancel: cpu_affinity.detect_affinity("auto"))
        self._hardware_worker.result.connect(self._show_affinity)
        self._hardware_worker.error.connect(self.log_panel.log_error)
        start_task(self, self._hardware_worker, "检测CPU核心拓扑")

    def _show_affinity(self, info):
        self._affinity_info = info
        self.log_panel.log_info("CPU 拓扑检测：" + cpu_affinity.describe_affinity(info))
        self.log_panel.log(str(info.get("reason", "")))
        self._refresh_perf_hint()

    def _recommend_vram(self) -> None:
        if busy(self):
            return
        self._hardware_worker = CallWorker(lambda cancel: (gpu.vram_total_gb(), gpu.vram_used_gb()))
        self._hardware_worker.result.connect(self._show_vram)
        self._hardware_worker.error.connect(self.log_panel.log_error)
        start_task(self, self._hardware_worker, "检测GPU显存容量")

    def _show_vram(self, result):
        total, used = result
        self._vram_total = total
        if total <= 0:
            self.log_panel.log_warning("无法读取显存；请手动设置，或检查NVIDIA驱动和nvidia-smi。")
            return
        high, low = gpu.recommend_vram_thresholds(total)
        self.spin_high.setValue(high)
        self.spin_low.setValue(low)
        self.log_panel.log_success(
            f"显存 {total:.0f} GB；建议高水位 {high:.1f} GB / 低水位 {low:.1f} GB，已用 {used:.1f} GB"
        )
        self._refresh_perf_hint()

    def _refresh_perf_hint(self) -> None:
        cuda = str(self.combo_device.currentData() or "").startswith("cuda")
        self.chk_gate.setEnabled(cuda)
        self.gate_fields.setVisible(cuda and self.chk_gate.isChecked())
        total = getattr(self, "_vram_total", 0)
        if not cuda:
            text = "显存门控仅在指定 CUDA 设备时生效。"
        elif self.chk_gate.isChecked():
            text = "达到暂停阈值后暂停新任务，降到恢复阈值后继续。"
            if total > 0:
                text += f" 检测到 {total:.1f} GB 显存。"
        else:
            text = "并发会增加显存占用。显存不足时先使用单任务。"
        self.lbl_perf.setText(text)

    def _fill_combo(
        self, combo: QComboBox, rows: list, current: str, empty_label: str = "（默认）"
    ) -> None:
        combo.clear()
        combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(8)
        combo.addItem(empty_label, "")
        for row in rows:
            name = row.get("name") or ""
            if not name:
                continue
            desc = row.get("description") or ""
            combo.addItem(f"{name} — {desc[:40]}" if desc else name, name)
        idx = combo.findData(current)
        if idx >= 0:
            combo.setCurrentIndex(idx)
        elif current:
            combo.addItem(current, current)
            combo.setCurrentIndex(combo.count() - 1)


    def _probe(self) -> None:
        if busy(self):
            return
        cli = self._tool.for_action(self._probe)
        if not cli:
            return
        if self.probe_worker and self.probe_worker.isRunning():
            return
        self._save_tool_path()
        self.tool_options = None
        self._auto_choice = ""
        self.lbl_status.setText("正在读取 Lada 能力…")
        self.probe_worker = LadaProbeWorker(cli)
        self.probe_worker.log.connect(self.log_panel.log)
        self.probe_worker.done.connect(self._on_probe_done)
        self.probe_worker.finished.connect(self._probe_ended)
        if start_task(self, self.probe_worker, "读取 Lada 能力"):
            self.btn_stop.setEnabled(True)
        else:
            self.lbl_status.setText("探测未启动，请查看任务中心。")

    def _probe_ended(self):
        self.btn_stop.setEnabled(False)
        if self.probe_worker._stopped:
            self.lbl_status.setText("已取消探测，当前参数保持不变。")

    def _on_probe_done(self, info: dict) -> None:
        if not info.get("ok") and not (info.get("presets") or info.get("devices")):
            self.lbl_status.setText("探测失败，请检查工具路径或日志。")
            self.log_panel.log_error(info.get("error") or "读取能力失败")
            return
        self.tool_options = info.get("options") or None
        self._fill_combo(
            self.combo_preset, info.get("presets", []), self.combo_preset.currentData(), "Lada 默认"
        )
        self._fill_combo(
            self.combo_detect,
            info.get("detection_models", []),
            self.combo_detect.currentData(),
            "Lada 默认",
        )
        self._fill_combo(
            self.combo_restore,
            info.get("restoration_models", []),
            self.combo_restore.currentData(),
            "Lada 默认",
        )
        self._fill_combo(
            self.combo_device, info.get("devices", []), self.combo_device.currentData(), "Lada 默认"
        )
        for row in info.get("presets", [])[:20]:
            self.log_panel.log(f"    预设 {row.get('name', '')}：{row.get('description', '')[:70]}")
        for row in info.get("devices", []):
            self.log_panel.log(f"    设备 {row.get('name', '')}：{row.get('description', '')}")
        self._refresh_tool_status()
        self.lbl_status.setText("已更新可用选项，保留当前选择。" if info.get("ok") else "仅获取部分选项，请核对日志。")
        after_stopped(self, self._refresh_perf_hint)

    def _refresh_tool_status(self) -> None:
        self._show_tool_status()

    def _show_hint(self) -> None:
        QMessageBox.information(self, "怎么获取修复工具", lada_tool.prerequisites_hint())


    def _add_paths(self, paths, *, checked=False) -> None:
        if busy(self):
            return
        if not checked and collect_video_inputs(self, paths, self._add_paths):
            return
        exts = {e.lower() for e in (self.cfg.video_extensions or [])}
        exts |= {".mp4", ".mkv", ".avi", ".mov", ".ts", ".wmv", ".flv", ".webm", ".m4v"}
        from utils.library import is_junk_attachment_path

        before = self.list_files.count()
        self.list_files.add_items(
            (str(p), str(p)) for p in map(Path, paths or [])
            if p.suffix.lower() in exts and (checked or p.is_file()) and not is_junk_attachment_path(str(p))
        )
        added = self.list_files.count() - before
        self.lbl_status.setText(f"已添加 {added} 个视频" if added else "未添加新视频，请检查格式和重复项。")

    def _scan(self) -> None:
        if busy(self):
            return
        if self.scanner and self.scanner.isRunning():
            return
        self.lbl_status.setText("正在筛选待修复视频…")
        self.log_panel.log_info("正在从媒体库挑出有码视频…")
        draft = copy(self.cfg)
        draft.lada_output_dir = self.input_out.text().strip()
        if self.tool_options is not None and "--output-file-pattern" not in self.tool_options:
            draft.lada_output_pattern = lada_tool.OUTPUT_PATTERN
        self.scanner = _CensoredScan(draft)
        self.scanner.log.connect(self.log_panel.log)
        self.scanner.done.connect(
            lambda paths: after_stopped(self, lambda: self._on_scan_done(paths))
        )
        self.scanner.error.connect(self.lbl_status.setText)
        if not start_task(self, self.scanner):
            self.lbl_status.setText("筛选未启动，请查看任务中心。")

    def _on_scan_done(self, paths: list) -> None:
        if not paths:
            self.lbl_status.setText("本次范围没有待修复视频。")
            self.log_panel.log_info("本次范围没有待处理的视频。")
            return
        self._add_paths(paths)

    # ── 运行 ──
    def _start(self) -> None:
        if busy(self, mutating=True):
            self.lbl_status.setText("其他写入任务正在运行，请在任务中心查看。")
            return
        if self.worker and self.worker.isRunning():
            return
        files = self.list_files.get_all_paths()
        if not files:
            self.lbl_status.setText("请先添加视频或从媒体库筛选。")
            return
        if (self.chk_gate.isEnabled() and self.chk_gate.isChecked()
                and self.spin_low.value() >= self.spin_high.value()):
            self.parameters.toggle.setChecked(True)
            self.lbl_status.setText("请将恢复阈值调至暂停阈值以下。")
            return
        cli = self._tool.for_action(self._start)
        if not cli:
            return
        if int(self.spin_workers.value()) > 1:
            ok = QMessageBox.question(
                self,
                "并发提醒",
                f"你将同时跑 {self.spin_workers.value()} 个修复任务。\n"
                "每个任务各占一份显存，显存不足时反而会更慢甚至失败。\n\n"
                "确定继续吗？",
            )
            if ok != QMessageBox.Yes:
                return
        self._apply_params()
        self._save_tool_path()
        self._outputs = []
        self._originals = []
        self.progress.setValue(0)
        self.btn_replace.setEnabled(False)
        request = copy(self.cfg)
        if not self._device_selected and not request.lada_device and self.tool_options:
            request.lada_device = self._auto_choice
        self.worker = LadaRestoreWorker(request, files, cli, self.tool_options, self._ffprobe)
        self.worker.auto_probe = self.tool_options is None
        self.worker.auto_device = not self._device_selected and not self.cfg.lada_device
        self.worker.log.connect(self.log_panel.log)
        self.worker.progress.connect(self.progress.setValue)
        self.worker.file_done.connect(self._on_file_done)
        self.worker.finished.connect(self._on_finished)
        if start_task(self, self.worker):
            self._set_running(True)
        else:
            self.lbl_status.setText("修复未启动，请查看任务中心。")

    def _apply_params(self) -> None:
        self.cfg.lada_device = self.combo_device.currentData() or ""
        self.cfg.lada_encoding_preset = self.combo_preset.currentData() or ""
        self.cfg.lada_detection_model = self.combo_detect.currentData() or ""
        self.cfg.lada_restoration_model = self.combo_restore.currentData() or ""
        self.cfg.lada_max_clip_length = int(self.spin_clip.value())
        self.cfg.lada_fp16 = self.chk_fp16.isChecked()
        self.cfg.lada_detect_face_mosaics = self.chk_face.isChecked()
        self.cfg.lada_validate_output = self.chk_validate.isChecked()
        self.cfg.lada_parallel_workers = int(self.spin_workers.value())
        self.cfg.lada_cpu_affinity = self.combo_affinity.currentData() or "auto"
        self.cfg.lada_cpu_affinity_cores = self.input_affinity.text().strip()
        self.cfg.lada_output_dir = self.input_out.text().strip()
        self.media_defaults.remember("lada_output_dir")
        self.cfg.lada_vram_gate = self.chk_gate.isChecked()
        self.cfg.lada_vram_high = float(self.spin_high.value())
        self.cfg.lada_vram_low = float(self.spin_low.value())
        try:
            self.cfg.save()
        except Exception as e:  # noqa: BLE001
            self.log_panel.log_warning(f"参数已生效，但写入配置失败：{e}")

    def _stop(self) -> None:
        if busy(self):
            stop_page(self)
            self.btn_stop.setEnabled(False)
            self.btn_pause.setEnabled(False)
            self.lbl_status.setText("正在停止，等待工具进程退出…")

    def _toggle_pause(self):
        if not self._monitoring or self.worker._stopped:
            return
        if self.worker.is_paused:
            self.worker.resume()
            self.btn_pause.setText("暂停")
        else:
            self.worker.pause()
            self.btn_pause.setText("继续")

    def _sync_progress(self):
        if not self._monitoring:
            return
        for entry in TaskManager.instance()._active.values():
            if entry["worker"] is not self.worker:
                continue
            record = entry["record"]
            details = task_item_timing(record)
            self.lbl_status.setText(task_summary(record) + ("\n" + details if details else ""))
            self.lbl_status.setToolTip(record.get("detail", ""))
            if record["status"] == "stopping":
                self.btn_stop.setEnabled(False)
                self.btn_pause.setEnabled(False)
            break

    def _on_file_done(self, path: str, ok: bool, note: str) -> None:
        if not ok and note:
            self.log_panel.log_error(f"    {Path(path).name}：{note}")

    def _send_outputs(self):
        if busy(self):
            return
        if self._outputs:
            if not all(Path(p).is_file() for p in [*self._outputs, *self._originals]):
                self.lbl_status.setText("原片或修复版已不在原路径，请重新核对。")
                return
            events.restored_ready.emit(list(self._outputs), list(self._originals))
        else:
            self.lbl_status.setText("暂无本次产物，请先完成修复。")

    def _on_finished(self, stats: dict) -> None:
        detected = getattr(self.worker, "probe_result", None)
        if detected and detected.get("ok"):
            self.tool_options = detected["options"]
            self._auto_choice = self.worker.cfg.lada_device if self.worker.auto_device else ""
            self._refresh_tool_status()
        # Only send successful input/output pairs. Deriving them from current
        # settings would lose custom names or send stale files after an edit.
        outputs = stats.get("outputs", {})
        self._originals = list(outputs)
        self._outputs = list(outputs.values())
        self._set_running(False)
        if stats.get("cancelled"):
            self.lbl_status.setText(f"已停止（成功 {stats['ok']} / 失败 {stats['fail']}）")
        elif stats.get("error") or stats["fail"]:
            self.lbl_status.setText(f"修复有误，请查看日志（成功 {stats['ok']} / 失败 {stats['fail']}）")
        else:
            self.lbl_status.setText(f"全部完成：成功 {stats['ok']} / 失败 {stats['fail']}")
        if self.worker and self._outputs and not self.worker.cfg.lada_validate_output:
            self.lbl_status.setText(self.lbl_status.text() + " · 未校验时长")

    def _set_running(self, running: bool) -> None:
        self._monitoring = running
        self.btn_start.setEnabled(not running)
        self.btn_stop.setEnabled(running)
        self.btn_pause.setText("暂停")
        self.btn_pause.setEnabled(running)
        self.btn_replace.setEnabled(not running and bool(self._outputs))
        for w in (
            self.combo_device,
            self.combo_preset,
            self.combo_detect,
            self.combo_restore,
            self.spin_clip,
            self.spin_workers,
            self.combo_affinity,
            self.btn_detect_affinity,
        ):
            w.setEnabled(not running)
        self.input_affinity.setEnabled(
            not running and self.combo_affinity.currentData() == "custom"
        )
        if running:
            self.lbl_status.setText("正在运行…")

    def set_ffprobe(self, path: str) -> None:
        """主窗口在探测到 ffprobe 后注入（产出校验用）。"""
        self._ffprobe = path or "ffprobe"

    def shutdown(self) -> None:
        stop_page(self)
