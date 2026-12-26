"""One visible library scope for collection, feedback, profiles and plans."""
from __future__ import annotations

import copy
import hashlib
import json

from PySide6.QtCore import Qt, Slot
from PySide6.QtGui import QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QLabel, QPushButton, QFrame,
    QListWidget, QListWidgetItem, QPlainTextEdit, QRadioButton,
    QDialogButtonBox,
)

from ui.services import CallWorker, TaskManager, events, start_task, busy


def selection_source(cfg):
    """Connection binding contains no credentials and needs no server access."""
    values = [getattr(cfg, key, "") for key in (
        "library_source", "jellyfin_server", "jellyfin_db_path", "server_type")]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


class ScopeBar(QWidget):
    def __init__(self, cfg, parent=None, *, host=None):
        super().__init__(parent)
        self.cfg = cfg
        self._host = host
        self._required = True
        self._dialog = None
        self._worker = None
        self.setObjectName("scope-bar")
        self.setAttribute(Qt.WA_StyledBackground)
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 6, 12, 6)
        self.summary = QLabel()
        self.summary.setObjectName("scope-summary")
        self.summary.setTextFormat(Qt.PlainText)
        self.summary.setWordWrap(True)
        row.addWidget(self.summary, 1)
        self.choose_button = QPushButton("选择媒体库 / 目录…")
        self.choose_button.clicked.connect(self.open_selector)
        row.addWidget(self.choose_button)
        events.config_changed.connect(self.refresh)
        TaskManager.instance().changed.connect(self._tasks_changed)
        self.refresh()

    def selection_ready(self):
        cfg = self.cfg
        bound = getattr(cfg, "library_scope_source", "")
        return bool(
            (getattr(cfg, "library_scope_confirmed", False)
             or getattr(cfg, "library_scope_ids", []) or getattr(cfg, "library_scope_paths", []))
            and (not bound or bound == selection_source(cfg))
        )

    def _tasks_running(self):
        if TaskManager.instance().running():
            return True
        return any(busy(page) for page in getattr(self.window(), "_pages", []))

    def _tasks_changed(self):
        running = self._tasks_running()
        self.choose_button.setEnabled(self._dialog is not None or not running)
        if self._dialog is not None:
            self.reload_button.setEnabled(not running)
            self.save_button.setEnabled(not running)
            self.scan_button.setEnabled(not running)

    def set_context(self, required):
        if required != self._required:
            self._required = required
            self.refresh()

    def refresh(self):
        ready = self.selection_ready()
        if not ready:
            text = ("未选择分析范围，选择媒体库或目录后即可分析。" if self._required
                    else "未选择媒体库。可直接添加本地文件。")
            full = text
        else:
            selected = set(getattr(self.cfg, "library_scope_ids", []))
            catalog = {row["id"]: row["name"] for row in getattr(self.cfg, "library_scope_catalog", [])
                       if isinstance(row, dict) and "id" in row and "name" in row}
            names = [catalog.get(key, "未解析的媒体库") for key in sorted(selected)]
            names += list(getattr(self.cfg, "library_scope_paths", []))
            full = "库分析范围：" + ("；".join(names) if names else "全部媒体库（已明确选择，会合并分析）")
            text = full
            if names and (len(full) > 36 or len(names) > 2):
                first = names[0]
                text = "库分析范围：" + (first[:12] + "…" + first[-10:] if len(first) > 23 else first)
                if len(names) > 1:
                    text += f" 等 {len(names)} 项"
        self.summary.setText(text)
        self.summary.setAccessibleDescription(full)
        self.summary.setToolTip(full + "\n影响概览、画像、打标、删除建议、从库挑选和自动化；手动添加文件按其输入处理。")
        # 未选范围时把提示标成警示色、按钮改成动作句：整页禁用曾让用户
        # 以为"功能坏了"，而唯一线索只有这一行灰字。
        self.summary.setProperty("scopeWarning", self._required and not ready)
        style = self.summary.style()
        if style is not None:
            style.unpolish(self.summary)
            style.polish(self.summary)
        self.choose_button.setText("返回当前页面" if self._dialog is not None else
                                   "选择媒体库 / 目录" if ready else
                                   "先选择媒体库范围" if self._required else "从库导入前选择范围")
        self.choose_button.setProperty("cssClass", "accent" if self._required and not ready else "")
        button_style = self.choose_button.style()
        if button_style is not None:
            button_style.unpolish(self.choose_button)
            button_style.polish(self.choose_button)
        self._tasks_changed()

    def apply_selection(self, catalog, ids, paths, *, all_libraries=False):
        if self._tasks_running():
            self.summary.setText("任务正在进行；请等待结束或停止后再切换分析范围。")
            return False
        from utils.library_scope import normalize_scope_path

        try:
            raw_paths = [str(path).strip() for path in paths if str(path).strip()]
            paths = sorted({normalize_scope_path(path) for path in raw_paths})
            if raw_paths and "" in paths:
                raise ValueError("目录必须是完整源路径，且不能包含上级目录跳转。")
            ids = sorted(set(ids))
            if not ids and not paths and not all_libraries:
                raise ValueError("请至少选择一个媒体库或填写一个目录；分析全部库需明确勾选。")
            fields = ("library_scope_ids", "library_scope_paths", "library_scope_confirmed",
                      "library_scope_catalog", "library_scope_source")
            old = {key: copy.deepcopy(getattr(self.cfg, key, None)) for key in fields}
            try:
                self.cfg.library_scope_ids = [] if all_libraries else ids
                self.cfg.library_scope_paths = [] if all_libraries else paths
                self.cfg.library_scope_confirmed = True
                self.cfg.library_scope_catalog = copy.deepcopy(catalog)
                self.cfg.library_scope_source = selection_source(self.cfg)
                self.cfg.save()
            except Exception:
                for key, value in old.items():
                    setattr(self.cfg, key, value)
                raise
        except (OSError, ValueError, TypeError) as exc:
            self.summary.setText("范围未保存：" + str(exc))
            return False
        events.config_changed.emit()
        self.refresh()
        return True

    def open_selector(self, *, setup=False):
        if self._dialog is not None:
            self.dismiss()
            return
        if self._tasks_running():
            self.summary.setText("任务正在进行；结束或停止后再选择分析范围。")
            return
        self._setup_mode = setup
        self._source = selection_source(self.cfg)
        self._keep_selection = self.selection_ready()
        dialog = self._dialog = QFrame(self._host or self)
        dialog.setProperty("cssClass", "panel-card")
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 14, 18, 14)
        title = QLabel("库分析范围")
        title.setProperty("cssClass", "page-title")
        layout.addWidget(title)
        hint = QLabel("勾选的媒体库和额外目录会一起分析。画像和打标记录按范围保存。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.selected_mode = QRadioButton("只分析所选媒体库和额外目录")
        self.all_mode = QRadioButton("明确分析全部媒体库（会合并不同分类的喜好）")
        all_selected = self.selection_ready() and not self.cfg.library_scope_ids and not self.cfg.library_scope_paths
        self.all_mode.setChecked(all_selected)
        self.selected_mode.setChecked(not all_selected)
        layout.addWidget(self.selected_mode)
        layout.addWidget(self.all_mode)
        self.library_list = QListWidget()
        layout.addWidget(self.library_list, 1)
        self.catalog_status = QLabel("读取服务器配置的媒体库；不会修改服务器或媒体文件。")
        self.catalog_status.setWordWrap(True)
        layout.addWidget(self.catalog_status)
        reload_button = self.reload_button = QPushButton("刷新媒体库列表")
        reload_button.clicked.connect(self._load_catalog)
        layout.addWidget(reload_button)
        layout.addWidget(QLabel("额外目录（源服务器路径，每行一项；包含全部子目录）："))
        self.path_edit = QPlainTextEdit("\n".join(self.cfg.library_scope_paths) if self._keep_selection else "")
        self.path_edit.setPlaceholderText("例如 /media/movies 或 盘符:\\电影\\某分类；按完整目录边界匹配")
        self.path_edit.setMaximumHeight(100)
        layout.addWidget(self.path_edit)
        self.all_mode.toggled.connect(lambda checked: self.library_list.setEnabled(not checked))
        self.all_mode.toggled.connect(lambda checked: self.path_edit.setEnabled(not checked))
        self.library_list.setEnabled(not all_selected)
        self.path_edit.setEnabled(not all_selected)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.save_button = buttons.button(QDialogButtonBox.Save)
        self.save_button.setText("保存范围")
        self.scan_button = buttons.addButton("保存并扫描", QDialogButtonBox.ActionRole)
        self.scan_button.clicked.connect(lambda: self._save_dialog(scan=True))
        can_scan = getattr(self.window(), "_current_page_module", lambda: "")() == "insight"
        if not can_scan:
            self.scan_button.hide()
        (self.scan_button if can_scan else self.save_button).setProperty("cssClass", "accent")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._save_dialog)
        buttons.rejected.connect(self.dismiss)
        QShortcut(QKeySequence("Escape"), dialog, self.dismiss, context=Qt.WidgetWithChildrenShortcut)
        layout.addWidget(buttons)
        self._catalog = copy.deepcopy(self.cfg.library_scope_catalog) if self._keep_selection else []
        self._fill_catalog(self._catalog)
        from ui.glass import ButtonFeedback
        ButtonFeedback(dialog)
        if self._host is not None:
            self._host.setCurrentIndex(self._host.addWidget(dialog))
        else:
            self.layout().addWidget(dialog)
        self.refresh()
        self.selected_mode.setFocus()
        self._load_catalog()

    def _fill_catalog(self, catalog):
        selected = set(self.cfg.library_scope_ids) if self._keep_selection else set()
        if self.library_list.count():
            selected = {self.library_list.item(i).data(Qt.UserRole) for i in range(self.library_list.count())
                        if self.library_list.item(i).checkState() == Qt.Checked}
        self.library_list.clear()
        known = set()
        for entry in catalog:
            key = entry["id"]
            known.add(key)
            item = QListWidgetItem(entry["name"] + " — " + "; ".join(entry.get("paths", [])))
            item.setData(Qt.UserRole, key)
            item.setCheckState(Qt.Checked if key in selected else Qt.Unchecked)
            self.library_list.addItem(item)
        for key in sorted(selected - known):
            item = QListWidgetItem("原选媒体库暂不可用，请刷新或取消选择")
            item.setData(Qt.UserRole, key)
            item.setCheckState(Qt.Checked)
            self.library_list.addItem(item)

    def _load_catalog(self):
        if self._tasks_running():
            return
        from utils.library_source import discover_scopes

        source = copy.deepcopy(self.cfg)
        request = selection_source(self.cfg)
        self._worker = CallWorker(lambda stop: discover_scopes(source, should_stop=stop))
        self._worker.request = request
        self._worker.result.connect(self._receive_catalog)
        self._worker.error.connect(self.catalog_status.setText)
        self.catalog_status.setText("正在后台读取媒体库列表…")
        if not start_task(self, self._worker, "读取可选媒体库"):
            self.catalog_status.setText("未能开始读取，请重试或填写目录。")

    @Slot(object)
    def _receive_catalog(self, rows):
        if self.sender() is self._worker:
            self._catalog_loaded(rows, self._worker.request)

    def _catalog_loaded(self, rows, request):
        if self._dialog is None:
            return
        if request != selection_source(self.cfg):
            self.catalog_status.setText("连接已变化，请刷新媒体库列表。")
            return
        self._catalog = rows
        self._fill_catalog(rows)
        self.catalog_status.setText(f"已发现 {len(rows)} 个媒体库。未发现时可手动填写额外目录。")
        if self._setup_mode and not self._keep_selection and len(rows) == 1 and not self.path_edit.toPlainText().strip():
            self.library_list.item(0).setCheckState(Qt.Checked)
            self.catalog_status.setText("已预选唯一的媒体库。请核对范围后再保存或扫描。")
        self._setup_mode = False

    def _save_dialog(self, *, scan=False):
        if self._source != selection_source(self.cfg):
            self.catalog_status.setText("连接发生变化，请取消后重新选择范围。")
            return
        ids = [self.library_list.item(i).data(Qt.UserRole) for i in range(self.library_list.count())
               if self.library_list.item(i).checkState() == Qt.Checked]
        if self.apply_selection(self._catalog, ids, [] if self.all_mode.isChecked() else self.path_edit.toPlainText().splitlines(),
                                all_libraries=self.all_mode.isChecked()):
            self.dismiss()
            if scan:
                window = self.window()
                if window._current_page_module() == "insight":
                    page = window._pages[window.stack.currentIndex()]
                    if page.btn_scan.isEnabled():
                        page.btn_scan.click()
                    else:
                        window.statusBar().showMessage("已保存范围。请等待当前任务结束后点击扫描库。", 10000)
        else:
            self.catalog_status.setText(self.summary.text())

    def dismiss(self):
        dialog = self._dialog
        if dialog is None:
            return
        if self._worker and self._worker.isRunning():
            self._worker.stop()
        self._dialog = None
        if self._host is not None:
            self._host.setCurrentIndex(0)
            self._host.removeWidget(dialog)
        dialog.deleteLater()
        self.refresh()
        self.choose_button.setFocus()
