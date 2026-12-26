"""视频修复转码页面 — 合并了坏帧修复 + Jellyfin 兼容性转码两个功能。"""

from __future__ import annotations

from ui.services import busy, start_task, stop_page, after_stopped
from ui.processing import collect_video_inputs

import os
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QProgressBar,
    QCheckBox,
    QComboBox,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QAbstractItemView,
)
from PySide6.QtGui import QColor, QBrush

from config import ToolkitConfig
from ui.media_controls import ACCELERATORS, ENCODERS, MediaDefaults, combo_value, fill_combo
from ui.workflow import ActionBar, PageHeader
from ui.disclosure import Disclosure
from ui.widgets import (
    DragDropListWidget,
    LogPanel,
    FileInputActions,
    accept_url_drag,
    receive_url_drop,
)
from utils.library import is_junk_attachment_path
from workers.ffmpeg import FFprobeAnalyzer, FFmpegRepairWorker


class RepairPage(QWidget):
    """视频修复 + 转码 — 分析并修复损坏视频，转码不兼容格式。

    交互约定：
    - 文件列表是唯一数据源（拖入文件/文件夹）
    - 扫描检测（体检报告）与开始修复互斥；**扫描结果会被保存复用**，
      修复时不再重新分析（解决"扫一遍又扫一遍"的重复低效）
    - 扫描完成自动汇总：损坏/不兼容/正常 各多少、具体原因，展示在结果表格
    """

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.setAcceptDrops(True)
        self._worker: FFmpegRepairWorker | None = None
        self._analyzer: FFprobeAnalyzer | None = None
        self._scanning = False
        self._queued_paths = set()
        self._scan_files_list: list[str] = []  # 当前扫描批次的文件（已过滤附属）
        self._scan_results: dict[str, dict] = {}  # 扫描结果 {path: analyze_video 结果}
        self._setup_ui()
        self.media_defaults = MediaDefaults(
            cfg, ffmpeg_gpu_codec=self.combo_codec, ffmpeg_hardware_accel=self.combo_hw,
            transcode_crf=self.spin_crf,
        )
        self._probe_source = cfg.merge_ffmpeg_path

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        layout.addWidget(PageHeader(
            "视频修复转码", "先扫描查看损坏和兼容性，再按所选方式处理。未扫描也可直接开始。"
        ))
        inputs = QHBoxLayout()
        inputs.addWidget(FileInputActions(self, self._on_files_dropped))
        inputs.addStretch()
        self.btn_clear = QPushButton("清空清单")
        self.btn_clear.clicked.connect(self._clear)
        inputs.addWidget(self.btn_clear)
        layout.addLayout(inputs)
        self.file_list = DragDropListWidget()
        self.file_list.setMaximumHeight(110)
        self.file_list.setAccessibleName("待处理视频")
        self.file_list.files_dropped.connect(self._on_files_dropped)
        self.file_list.paths_changed.connect(self._queue_changed)
        layout.addWidget(self.file_list)

        opt_row = QHBoxLayout()
        self.cb_repair = QCheckBox("修复坏帧")
        self.cb_repair.setChecked(True)
        opt_row.addWidget(self.cb_repair)

        self.cb_transcode = QCheckBox("不兼容转码")
        self.cb_transcode.setChecked(True)
        opt_row.addWidget(self.cb_transcode)

        self.cb_skip_small = QCheckBox("处理时跳过小于 20 MB 的视频")
        self.cb_skip_small.setChecked(True)
        opt_row.addWidget(self.cb_skip_small)

        opt_row.addStretch()
        layout.addLayout(opt_row)

        performance = QWidget()
        gpu_row = QHBoxLayout(performance)
        gpu_row.setContentsMargins(4, 4, 4, 4)
        gpu_row.addWidget(QLabel("编码器"))
        self.combo_codec = QComboBox()
        fill_combo(self.combo_codec, ENCODERS, self.cfg.ffmpeg_gpu_codec)
        gpu_row.addWidget(self.combo_codec)

        gpu_row.addWidget(QLabel("硬件解码"))
        self.combo_hw = QComboBox()
        fill_combo(self.combo_hw, ACCELERATORS, self.cfg.ffmpeg_hardware_accel)
        gpu_row.addWidget(self.combo_hw)

        gpu_row.addWidget(QLabel("质量 CRF"))
        self.spin_crf = QSpinBox()
        self.spin_crf.setRange(15, 35)
        self.spin_crf.setValue(self.cfg.transcode_crf)
        self.spin_crf.setFixedWidth(60)
        gpu_row.addWidget(self.spin_crf)

        gpu_row.addStretch()
        self.parameters = Disclosure("编码与画质（仅本次）", performance)
        layout.addWidget(self.parameters)

        self.status_label = QLabel("先扫描可筛选问题文件。两项都选时自动跳过正常视频。")
        self.status_label.setProperty("cssClass", "muted-label")
        self.progress = QProgressBar()
        self.progress.setValue(0)

        # ── 扫描结果汇总卡片 ──
        self.summary_label = QLabel("尚未扫描")
        self.summary_label.setWordWrap(True)
        self.summary_label.setProperty("cssClass", "subtitle")
        layout.addWidget(self.summary_label)

        # ── 扫描结果表格（直观查看每个文件状态/原因）──
        self.result_table = QTableWidget(0, 4)
        self.result_table.setHorizontalHeaderLabels(["文件", "状态", "编码", "原因 / 说明"])
        hh = self.result_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Interactive)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        self.result_table.setColumnWidth(0, 260)
        self.result_table.verticalHeader().setVisible(False)
        self.result_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.result_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.result_table.setMaximumHeight(160)
        self.result_table.setAccessibleName("视频扫描结果")
        layout.addWidget(self.result_table)

        self.log_panel = LogPanel()
        self.log_panel.setMaximumHeight(135)
        self.log_panel.setPlaceholderText("扫描和处理详情显示在这里。")
        layout.addWidget(self.log_panel)

        self.btn_scan = QPushButton("扫描检测")
        self.btn_scan.clicked.connect(self._scan_files)

        self.btn_start = QPushButton("开始修复")
        self.btn_start.setProperty("cssClass", "accent")
        self.btn_start.setEnabled(False)
        self.btn_start.clicked.connect(self._start_repair)

        self.btn_pause = QPushButton("暂停")
        self.btn_pause.setEnabled(False)
        self.btn_pause.clicked.connect(self._toggle_pause)

        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop)
        self._action_footer = ActionBar(
            self.btn_start, secondary=(self.btn_scan,), running=(self.btn_pause, self.btn_stop),
            status=self.status_label, progress=self.progress,
        )
        layout.addWidget(self._action_footer)

    def _queue_changed(self, paths):
        self.btn_start.setEnabled(bool(paths))
        current = set(paths)
        removed = self._queued_paths - current
        self._queued_paths = current
        if self._scan_results.keys() & removed:
            for path in removed:
                self._scan_results.pop(path, None)
            for row in reversed(range(self.result_table.rowCount())):
                if self.result_table.item(row, 0).toolTip() not in current:
                    self.result_table.removeRow(row)
            self.summary_label.setText(f"保留 {len(self._scan_results)} 条扫描结果")
        self.status_label.setText(f"待处理 {len(paths)} 个视频" if paths else "队列已清空")
        self.progress.setValue(0)

    # ── 拖拽 ──
    def dragEnterEvent(self, event):
        accept_url_drag(self, event)

    def dropEvent(self, event):
        receive_url_drop(self, event, self._on_files_dropped)

    def _on_files_dropped(self, paths: list[str], *, checked=False) -> None:
        if busy(self):
            return
        if not checked and collect_video_inputs(self, paths, self._on_files_dropped):
            return
        from utils.media_types import normalize_exts

        exts = normalize_exts(self.cfg.video_extensions)
        skipped_junk = 0
        added = []
        for p in paths:
            pp = Path(p)
            if checked or pp.is_file():
                if pp.suffix.lower() not in exts:
                    continue
                # 排除 Jellyfin 生成的附属文件(theme/backdrop/fanart/trailer 等)，
                # 它们用于缩略图/预告片，与视频本体无关，不应当"正片"修复/转码
                if is_junk_attachment_path(str(pp)):
                    skipped_junk += 1
                    continue
                added.append((pp.name, str(pp)))
        before = self.file_list.count()
        self.file_list.add_items(added)
        if self.file_list.count() == before:
            self.status_label.setText("未添加新视频，请检查格式和重复项。")
        if skipped_junk:
            self.log_panel.log_info(
                f"已自动排除 {skipped_junk} 个 Jellyfin 附属文件(theme/backdrop/fanart/trailer，非正片)。"
            )
        # 拖入文件即可直接修复，无需先扫描
        self.btn_start.setEnabled(bool(self.file_list.count()))

    # ── 扫描检测 ──
    def _filtered_files(self) -> list[str]:
        """过滤掉 Jellyfin 附属文件(theme/backdrop/fanart/trailer，非正片)。

        拖入时已过滤，但旧列表可能残留（历史版本），这里兜底排除，
        避免 theme_video.mp4 等被当成"损坏视频"分析/修复。
        """
        files = self.file_list.get_all_paths()
        keep = [f for f in files if not is_junk_attachment_path(f)]
        skipped = len(files) - len(keep)
        if skipped:
            self.log_panel.log_info(
                f"已排除 {skipped} 个 Jellyfin 附属文件(theme/backdrop/fanart/trailer，非正片)。"
            )
        return keep

    def _select_repair_queue(self, mode: str) -> list[str]:
        """扫描结果已知时，只挑出**需要处理**的文件，正常文件完全不进队列。

        这是"复用扫描结果"的终极形态：不再是遍历全部文件再静默跳过，
        而是扫描完就知道谁要修，直接把问题文件送进修复队列，
        正常的（兼容且正常）一个都不再触碰——既省时间又干净。

        Args:
            mode: auto/repair/transcode（决定挑哪些文件）。

        Returns:
            要处理的文件列表（损坏→修复、不兼容→转码；正常的不进）。
            无扫描结果时返回空列表，由调用方回退到全量修复。
        """
        if not self._scan_results:
            return []  # legacy facade: caller falls back to current full queue
        queue = []
        for path in self._filtered_files():
            info = self._scan_results.get(path)
            if info is None:
                queue.append(path)  # new inputs are analyzed by the worker
                continue
            if info.get("probe_failed"):
                continue
            if mode == "transcode":
                # 只转码"不兼容"的
                if not info.get("is_corrupted") and not info.get("is_compatible"):
                    queue.append(path)
            elif mode == "repair":
                # 只修"损坏"的
                if info.get("is_corrupted"):
                    queue.append(path)
            else:  # auto
                # 损坏→修复，不兼容→转码；正常的不进队列
                if info.get("is_corrupted") or not info.get("is_compatible"):
                    queue.append(path)
        return queue

    def _scan_files(self) -> None:
        if busy(self):
            return
        files = self._filtered_files()
        if not files:
            self.status_label.setText("请先添加视频。")
            return
        if self._scanning:
            return

        self._scanning = True
        self._scan_files_list = files  # 记住本批要扫描的文件（已过滤附属）
        self._scan_results = {}  # 清空旧扫描结果
        self.result_table.setRowCount(0)
        self.summary_label.setText("扫描中…")
        self.btn_scan.setEnabled(False)
        self.btn_start.setEnabled(False)
        self.log_panel.clear()
        self.progress.setValue(0)
        self.btn_stop.setEnabled(True)
        self.log_panel.log_info(f"开始分析 {len(files)} 个文件...")
        self._analyzer = FFprobeAnalyzer(files)
        self._analyzer.result.connect(self._on_analyzed)
        self._analyzer.task_status.connect(self._scan_progress)
        self._analyzer.finished.connect(self._finish_scan)
        if not start_task(self, self._analyzer):
            self._scanning = False
            self.summary_label.setText("本次扫描没有开始。")
            self._on_finished()

    def _scan_progress(self, payload):
        if not self._scanning:
            return
        self.progress.setValue(payload["progress"])
        if payload.get("current"):
            self.status_label.setText(
                f"正在检测第 {payload['current']}/{payload['total']} 个 · {payload['detail']}"
            )

    def _finish_scan(self):
        self.btn_stop.setEnabled(False)
        if self._analyzer._stopped:
            self._scanning = False
            text = f"扫描已取消，已检测 {len(self._scan_results)}/{len(self._scan_files_list)} 个。"
            self.status_label.setText(text)
            self.summary_label.setText(text)
            self.btn_scan.setEnabled(True)
            self.btn_start.setEnabled(bool(self.file_list.count()))
        else:
            self._on_scan_done()

    def _on_analyzed(self, filepath: str, info: dict) -> None:
        self._scan_results[filepath] = info  # 保存扫描结果供修复复用（不重复分析）
        name = os.path.basename(filepath)
        if info.get("probe_failed"):
            status = "⚠️ 无法检测"
            reason = info.get("error") or "探测失败"
            self.log_panel.log_error(f"无法检测: {name} — {reason}")
        elif info["is_corrupted"]:
            status = "❌ 损坏"
            reason = info.get("error") or "结构异常"
            self.log_panel.log_error(f"❌ 损坏: {name} — {reason}")
        elif not info["is_compatible"]:
            codec = info.get("video_codec") or "未知"
            status = "⚠️ 不兼容"
            reason = f"编码 {codec}（将自动转码）"
            self.log_panel.log_warning(f"⚠️ 不兼容: {name} (编码: {codec}) — 将自动转码")
        else:
            status = "✅ 正常"
            reason = "兼容且可播放"
            self.log_panel.log_success(f"✅ 正常: {name}")
        self._append_result_row(filepath, status, info.get("video_codec") or "", reason)

    def _append_result_row(self, filepath: str, status: str, codec: str, reason: str) -> None:
        """往结果表格追加一行，状态列着色。"""
        row = self.result_table.rowCount()
        self.result_table.insertRow(row)
        name_cell = QTableWidgetItem(os.path.basename(filepath))
        name_cell.setToolTip(filepath)
        status_cell = QTableWidgetItem(status)
        codec_cell = QTableWidgetItem(codec)
        reason_cell = QTableWidgetItem(reason)
        reason_cell.setToolTip(reason)
        # 状态着色（随主题）
        try:
            from ui import theme

            if status.startswith("❌"):
                color = theme.color("danger")
            elif status.startswith("⚠"):
                color = theme.color("warning")
            else:
                color = theme.color("success")
            status_cell.setForeground(QBrush(QColor(color)))
        except Exception:  # noqa: BLE001
            pass
        self.result_table.setItem(row, 0, name_cell)
        self.result_table.setItem(row, 1, status_cell)
        self.result_table.setItem(row, 2, codec_cell)
        self.result_table.setItem(row, 3, reason_cell)

    def _theme_c(self, role: str) -> str:
        """取主题色 hex 值，供汇总卡片 HTML 使用；失败时返回主题无关的兜底色。"""
        try:
            from ui import theme

            return theme.color(role)
        except Exception:  # noqa: BLE001
            fallback = {
                "danger": "#e06c75",
                "warning": "#e5c07b",
                "success": "#98c379",
                "primary": "#61afef",
            }.get(role)
            return fallback or "#9aa0a6"

    def _on_scan_done(self) -> None:
        """扫描全部完成——汇总结果：损坏/不兼容/正常 各多少、原因，并更新 UI。

        同时把本批 `_scan_results` 缓存下来，供「开始修复」直接用 precomputed
        复用，避免修复时又重复 ffprobe 分析一遍。
        """
        if not self._scanning:
            return
        self._scanning = False
        self.btn_scan.setEnabled(True)
        self.btn_start.setEnabled(bool(self.file_list.get_all_paths()))

        total = len(self._scan_files_list)
        results = {p: v for p, v in self._scan_results.items() if not v.get("probe_failed")}
        failed = len(self._scan_results) - len(results)
        failed_note = f"　无法检测 {failed} 个（不参与修复）" if failed else ""
        n_ok = sum(
            1 for k, v in results.items() if not v.get("is_corrupted") and v.get("is_compatible")
        )
        n_bad = sum(1 for v in results.values() if v.get("is_corrupted"))
        n_comp = sum(
            1 for v in results.values() if not v.get("is_corrupted") and not v.get("is_compatible")
        )

        if not results:
            self.summary_label.setText("未扫描到任何有效文件。" + failed_note)
            self.status_label.setText("扫描结束，无有效文件" + failed_note)
            return

        # 汇总卡片（HTML，随主题着色）
        c_danger = self._theme_c("danger")
        c_warn = self._theme_c("warning")
        c_ok = self._theme_c("success")
        c_primary = self._theme_c("primary")
        summary_html = (
            f"<span style='color:{c_primary};font-weight:600;'>扫描完成</span>"
            f"　共 {total} 个文件　"
            f"<span style='color:{c_danger};'>❌ 损坏 {n_bad}</span>　"
            f"<span style='color:{c_warn};'>⚠️ 不兼容 {n_comp}</span>　"
            f"<span style='color:{c_ok};'>✅ 正常 {n_ok}</span>"
            f"{failed_note}"
        )
        self.summary_label.setText(summary_html)
        self.status_label.setText(
            f"扫描完成: 共 {total} 个 | 损坏 {n_bad} | 不兼容 {n_comp} | 正常 {n_ok}{failed_note}"
        )

        self.log_panel.log_info("─" * 50)
        self.log_panel.log_info(
            f"📋 扫描汇总: 共 {total} 个文件 → "
            f"❌ 损坏 {n_bad} 个 | ⚠️ 不兼容 {n_comp} 个 | ✅ 正常 {n_ok} 个{failed_note}"
        )
        # 具体问题文件列表（便于排查）
        for name, v in results.items():
            if v.get("is_corrupted"):
                self.log_panel.log_error(
                    f"  · {os.path.basename(name)} — {v.get('error') or '结构异常'}"
                )
            elif not v.get("is_compatible"):
                self.log_panel.log_warning(
                    f"  · {os.path.basename(name)} — 编码 "
                    f"{v.get('video_codec') or '未知'}，将自动转码"
                )
        self.log_panel.log_info("─" * 50)
        self.log_panel.log_info("✅ 扫描结果已保存，点「开始修复」将直接复用，不再重复分析。")

    # ── 修复/转码 ──
    def _start_repair(self) -> None:
        if busy(self, mutating=True):
            self.status_label.setText("当前有其他任务，请在任务中心查看。")
            return
        files = self._filtered_files()
        if not files:
            self.status_label.setText("请先添加视频。")
            return
        if self._scanning:
            self.status_label.setText("请等待当前扫描完成。")
            return
        if not self.cb_repair.isChecked() and not self.cb_transcode.isChecked():
            self.status_label.setText("请至少勾选一项处理方式。")
            return

        self.btn_start.setEnabled(False)
        self.btn_scan.setEnabled(False)
        self.btn_pause.setEnabled(True)
        self.btn_stop.setEnabled(True)
        self.progress.setValue(0)

        if self.cb_repair.isChecked() and self.cb_transcode.isChecked():
            mode = "auto"
        elif self.cb_transcode.isChecked():
            mode = "transcode"
        else:
            mode = "repair"

        min_bytes = 20 * 1024 * 1024 if self.cb_skip_small.isChecked() else 0

        # 已扫描过 → 只挑出**需要处理**的文件（损坏→修复，不兼容→转码），
        # 正常文件完全不进队列、不遍历、不刷日志，直接奔着问题文件去。
        self._repair_queue = files
        if self._scan_results:
            queue = self._select_repair_queue(mode)
            if queue:
                self._repair_queue = queue
                files = queue
                self.log_panel.log_info(
                    f"🎯 已从扫描结果中筛出 {len(queue)} 个待处理文件 "
                    f"(损坏/不兼容)，其余正常文件不再遍历。"
                )
            else:
                self.status_label.setText("当前模式没有匹配文件，无法检测的项目不会自动处理。")
                self._on_finished()
                return

        self._worker = FFmpegRepairWorker(
            files,
            mode,
            combo_value(self.combo_codec),
            combo_value(self.combo_hw),
            self.spin_crf.value(),
            min_size_bytes=min_bytes,
            precomputed=self._scan_results,  # 复用扫描结果，不重复 ffprobe 分析
            timeout=self.cfg.ffmpeg_timeout,  # 单文件处理超时，防损坏文件无限挂起
            log_skips=False,  # 只处理问题文件，无需再刷"跳过"日志
        )
        self._worker.log.connect(self.log_panel.log)
        self._worker.progress.connect(self.progress.setValue)
        self._worker.task_status.connect(self._repair_progress)
        self._worker.finished.connect(self._on_finished)
        if not start_task(self, self._worker):
            self.status_label.setText("处理未启动。请核对任务中心。")
            self._on_finished()

    def _repair_progress(self, info):
        if info.get("paused"):
            self.status_label.setText("已暂停，点击继续可恢复处理。")
        elif info.get("current"):
            self.status_label.setText(
                f"正在处理第 {info['current']}/{info['total']} 个 · 已完成 {info['completed']} 个"
            )
            self.status_label.setToolTip(info.get("detail", ""))

    def _toggle_pause(self) -> None:
        if self._worker and self._worker.isRunning():
            if self._worker.is_paused:
                self._worker.resume()
                self.btn_pause.setText("暂停")
            else:
                self._worker.pause()
                self.btn_pause.setText("继续")

    def _stop(self) -> None:
        if self._worker and self._worker.isRunning():
            self._worker.stop()
            self.status_label.setText("正在停止处理，已完成的文件保持不变。")
        elif self._scanning and self._analyzer:
            self.status_label.setText("正在停止扫描，等待当前文件检测结束…")
        self.btn_start.setEnabled(False)
        self.btn_scan.setEnabled(False)
        self.btn_stop.setEnabled(False)
        stop_page(self)
        after_stopped(self, self._on_finished)

    def _on_finished(self) -> None:
        self._scanning = False
        self.btn_start.setEnabled(bool(self.file_list.get_all_paths()))
        self.btn_scan.setEnabled(True)
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.btn_pause.setText("暂停")
        if self._worker and self.sender() is self._worker:
            stats = getattr(self._worker, "stats", {})
            if self._worker._stopped:
                self.status_label.setText("处理已取消，已完成的文件仍保留。")
            elif stats.get("error") or stats.get("failed"):
                self.status_label.setText("有文件未处理成功，请查看日志。")
            else:
                self.status_label.setText(
                    f"视频处理完成。修复 {stats.get('repaired', 0)} 个，"
                    f"转码 {stats.get('transcoded', 0)} 个，跳过 {stats.get('skipped', 0)} 个。"
                )

    def _clear(self) -> None:
        if busy(self):
            return
        self.file_list.clear()
        self.log_panel.clear()
        self.progress.setValue(0)
        self.status_label.setText("等待开始")
        self.btn_start.setEnabled(False)
        self._scan_results = {}
        self._scan_files_list = []
        self.result_table.setRowCount(0)
        self.summary_label.setText("尚未扫描")

    def shutdown(self) -> None:
        stop_page(self)
