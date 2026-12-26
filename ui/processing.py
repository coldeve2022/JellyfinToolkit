"""Common engine selection and file queue for local video processing."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from ui.disclosure import Disclosure
from ui.services import busy, after_stopped, CallWorker, start_task
from ui.widgets import DragDropListWidget, FileInputActions, LogPanel
from ui.workflow import ActionMenu, PageHeader


def collect_video_inputs(owner, paths, receive):
    """Resolve directories and large lists off-thread, delivering one validated batch."""
    from pathlib import Path
    from utils.file_scan import iter_media_files

    roots = tuple(paths)
    if len(roots) <= 64 and not any(Path(path).is_dir() for path in roots):
        return False
    extensions = tuple(owner.cfg.video_extensions)
    excludes = tuple(owner.cfg.exclude_path_keywords)

    def collect(cancel):
        errors = []
        found = list(iter_media_files(roots, extensions, excludes, cancel, on_failure=errors.append))
        return found, errors

    def finish(result):
        found, errors = result
        if errors:
            owner.log_panel.log_warning(f"{len(errors)} 个路径不可用。{errors[0]}")
        receive(found, checked=True)

    worker = owner._import_worker = CallWorker(collect)
    worker.result.connect(lambda data: after_stopped(owner, lambda: finish(data)))
    worker.error.connect(owner.log_panel.log_error)
    start_task(owner, worker, "收集待处理视频")
    return True


class ProcessingPage(QWidget):
    """Keep inputs visible. Path selection, setup and help expand in place."""

    def _build_param_group(self):
        raise NotImplementedError

    def _build_output(self):
        raise NotImplementedError

    def _build_control_group(self):
        raise NotImplementedError

    def _refresh_tool_status(self):
        raise NotImplementedError

    def _processing_ui(self, title, engine, path_key, scan_text, scan, *, hint, parameters,
                       filter_control=None):
        self._engine = engine
        self._path_key = path_key
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        self.btn_tool = QPushButton("配置工具")
        self.btn_tool.setCheckable(True)
        layout.addWidget(PageHeader(title, hint, actions=(self.btn_tool,)))
        self.btn_probe = QPushButton("探测能力")
        self.btn_probe.setToolTip("在后台读取本机工具支持的参数")
        self.btn_probe.clicked.connect(self._probe)
        self.lbl_tool = QLabel()
        self.lbl_tool.setTextFormat(Qt.PlainText)
        self.lbl_tool.setProperty("cssClass", "subtitle")
        layout.addWidget(self.lbl_tool)

        self.tool_details = QWidget()
        tools = QVBoxLayout(self.tool_details)
        tools.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.input_tool = QLineEdit(getattr(self.cfg, path_key))
        self.input_tool.setPlaceholderText(f"选择 {engine.EXE_NAME} 或其所在目录")
        self.input_tool.setAccessibleName(f"{engine.EXE_NAME} 路径")
        row.addWidget(self.input_tool, 1)
        self.btn_browse = QPushButton("浏览…")
        self.btn_browse.clicked.connect(self._browse_tool)
        row.addWidget(self.btn_browse)
        self.btn_detect = QPushButton("自动查找")
        self.btn_detect.clicked.connect(self._autodetect)
        row.addWidget(self.btn_detect)
        row.addWidget(self.btn_probe)
        tools.addLayout(row)
        self.extra_tools = QHBoxLayout()
        tools.addLayout(self.extra_tools)
        self.btn_help = QPushButton("获取工具")
        self.btn_help.clicked.connect(self._show_hint)
        self.btn_settings = QPushButton("打开设置")
        self.btn_settings.clicked.connect(self._goto_settings)
        self.extra_tools.addStretch()
        self.tool_menu = ActionMenu("帮助与设置", [self.btn_help, self.btn_settings])
        self.extra_tools.addWidget(self.tool_menu)
        self.tool_notes = tools
        self.tool_details.hide()
        self.btn_tool.toggled.connect(self.tool_details.setVisible)
        layout.addWidget(self.tool_details)

        row = QHBoxLayout()
        self.file_actions = FileInputActions(self, self._add_paths)
        row.addWidget(self.file_actions)
        self.btn_scan = QPushButton(scan_text)
        self.btn_scan.clicked.connect(scan)
        row.addWidget(self.btn_scan)
        row.addStretch()
        self.btn_remove = QPushButton("移除选中")
        self.btn_remove.clicked.connect(self._remove_selected)
        self.btn_clear = QPushButton("清空清单")
        self.btn_clear.clicked.connect(self._clear)
        self.queue_menu = ActionMenu("清单操作", [self.btn_remove, self.btn_clear])
        row.addWidget(self.queue_menu)
        layout.addLayout(row)
        self.list_files = DragDropListWidget()
        self.list_files.setAccessibleName("待处理视频")
        self.list_files.setMinimumHeight(82)
        self.list_files.setToolTip("支持拖入视频和文件夹。按 Delete 从队列移除选中项。")
        self.list_files.paths_changed.connect(self._update_count)
        self.list_files.itemSelectionChanged.connect(self._update_count)
        self.list_files.files_dropped.connect(self._add_paths)
        layout.addWidget(self.list_files, 1)
        row = QHBoxLayout()
        self.lbl_count = QLabel()
        self.lbl_count.setProperty("cssClass", "subtitle")
        self._update_count()
        row.addWidget(self.lbl_count, 1)
        if filter_control is not None:
            row.addWidget(filter_control)
        layout.addLayout(row)
        layout.addWidget(self._build_output())
        self.parameters = Disclosure(parameters, self._build_param_group())
        layout.addWidget(self.parameters)
        self.log_panel = LogPanel()
        self.log_panel.setPlaceholderText("运行日志会显示在这里。任务中心可查看所有任务的进度。")
        self.log_panel.setMinimumHeight(90)
        self.log_panel.setMaximumHeight(160)
        layout.addWidget(self.log_panel)
        self._action_footer = self._build_control_group()
        layout.addWidget(self._action_footer)

    def _output_path(self, value):
        row = QHBoxLayout()
        label = QLabel("输出目录")
        row.addWidget(label)
        self.input_out = QLineEdit(value)
        self.input_out.setPlaceholderText("留空时保存在原视频旁")
        label.setBuddy(self.input_out)
        row.addWidget(self.input_out, 1)
        self.btn_output = QPushButton("选择目录…")
        self.btn_output.clicked.connect(lambda: self._pick_dir(self.input_out))
        row.addWidget(self.btn_output)
        return row

    def _show_tool_status(self):
        exe = self._tool.current()
        self.lbl_tool.setToolTip(str(exe or ""))
        if exe:
            text = self.lbl_tool.fontMetrics().elidedText(str(exe), Qt.ElideMiddle, 310)
            status = "已探测参数" if self.tool_options else "首次处理时自动探测参数"
            self.lbl_tool.setText(f"{text}　·　{status}")
        else:
            self.lbl_tool.setText(f"{self._engine.EXE_NAME}　·　运行时自动查找，或点「配置工具」指定路径。")
        return exe

    def _pick_dir(self, target):
        path = QFileDialog.getExistingDirectory(self, "选择输出目录", target.text().strip())
        if path:
            target.setText(path)

    def _browse_tool(self):
        path, _ = QFileDialog.getOpenFileName(
            self, f"选择 {self._engine.EXE_NAME}", "", "可执行文件 (*.exe);;所有文件 (*)"
        )
        if path:
            self._on_tool_search({"path": path})

    def _autodetect(self):
        self._tool.autodetect()

    def _on_tool_search(self, info):
        self.input_tool.setText(str(info["path"]))
        self.tool_options = None
        self._save_tool_path()
        self._refresh_tool_status()
        self.log_panel.log_success(f"已选择 {info['path']}")

    def _save_tool_path(self):
        value = self.input_tool.text().strip()
        if value != getattr(self.cfg, self._path_key):
            setattr(self.cfg, self._path_key, value)
            self.media_defaults.remember(self._path_key)
            try:
                self.cfg.save()
            except Exception as exc:
                self.log_panel.log_warning(f"路径已生效，但保存失败：{exc}")

    def _goto_settings(self):
        window = self.window()
        if hasattr(window, "open_media_settings"):
            window.open_media_settings()

    def _remove_selected(self):
        if not self.list_files.selectedItems():
            self.lbl_status.setText("请先在队列中选择视频。")
            return
        self.list_files._remove_selected()

    def _clear(self):
        if not busy(self):
            self.list_files.clear()
            self.progress.setValue(0)
            self.lbl_status.setText("队列已清空")

    def _update_count(self):
        count = self.list_files.count()
        self.list_files.setMaximumHeight(148 if count else 88)
        selected = len(self.list_files.selectedItems())
        self.btn_remove.setEnabled(bool(selected))
        self.btn_clear.setEnabled(bool(count))
        self.queue_menu.setEnabled(bool(count))
        label = f"已加入 {count} 个视频" if count else "也可以拖入视频或文件夹"
        self.lbl_count.setText(f"{label}　已选 {selected} 个" if selected else label)
