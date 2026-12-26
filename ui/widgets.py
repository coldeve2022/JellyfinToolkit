"""通用组件 — 可拖拽列表、日志面板、条形图等复用组件。"""

from __future__ import annotations

import math
import os
import subprocess
from collections import deque

from PySide6.QtCore import Qt, Signal, QUrl, QMimeData, QRectF, QTimer
from PySide6.QtGui import QColor, QDrag, QPainter, QPixmap, QRegion, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QListWidget,
    QListWidgetItem,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QHeaderView,
    QAbstractItemView,
    QMenu,
    QFrame,
    QProgressBar,
    QStyledItemDelegate,
    QStyle,
    QPushButton,
    QFileDialog,
    QDialog,
    QDialogButtonBox,
    QPlainTextEdit,
    QLineEdit,
)

from ui import theme


def accepts_file_input(widget) -> bool:
    """Honor disabled controls and the owning page's real task lifecycle."""
    if not widget.isEnabled():
        return False
    current = widget
    while current is not None:
        if hasattr(current, "cfg"):
            from ui.services import busy

            return not busy(current) and not getattr(current.window(), "_closing", False)
        current = current.parentWidget()
    return True


def report_input_error(widget, message):
    """Keep a visible reason for rejected input; never silently lose a path."""
    widget.setProperty("input_error", message)
    signal = getattr(widget, "input_rejected", None)
    if signal is not None:
        signal.emit(message)
    if not hasattr(widget, "input_feedback"):
        surface = widget.viewport() if hasattr(widget, "viewport") else widget
        widget.input_feedback = QLabel(surface)
        widget.input_feedback.setWordWrap(True)
        widget.input_feedback.setStyleSheet("background:#74352d;color:white;padding:8px;")
    label = widget.input_feedback
    label.setText(message)
    if label.parentWidget() is widget or hasattr(widget, "viewport"):
        label.setGeometry(8, 8, max(120, label.parentWidget().width() - 16), 100)
    label.show()
    label.raise_()


def local_input_paths(widget, paths):
    scope = widget
    while scope.parentWidget() is not None and not hasattr(scope, "cfg"):
        scope = scope.parentWidget()
    for target in [scope] + scope.findChildren(QWidget):
        if hasattr(target, "input_feedback"):
            target.setProperty("input_error", None)
            target.input_feedback.hide()
            target.input_feedback.clear()
    valid, errors = [], []
    for raw in paths:
        path = os.path.normpath(str(raw)) if raw else ""
        try:
            exists = bool(path) and os.path.exists(path)
        except (OSError, ValueError) as exc:
            errors.append(f"无法读取路径 {path}：{exc}")
            continue
        if exists:
            if path not in valid:
                valid.append(path)
        else:
            errors.append("路径不存在或当前不可访问：" + path)
    if errors:
        report_input_error(widget, "\n".join(errors))
    return valid


def accept_url_drag(widget, event):
    if (
        accepts_file_input(widget)
        and event.mimeData().hasUrls()
        and any(url.isLocalFile() for url in event.mimeData().urls())
        and event.possibleActions() & Qt.CopyAction
    ):
        event.setDropAction(Qt.CopyAction)
        event.accept()
    else:
        event.ignore()


def receive_url_drop(widget, event, receiver):
    if not accepts_file_input(widget) or not event.possibleActions() & Qt.CopyAction:
        event.ignore()
        return
    urls = event.mimeData().urls()
    paths = local_input_paths(widget, [url.toLocalFile() for url in urls if url.isLocalFile()])
    if any(not url.isLocalFile() for url in urls):
        report_input_error(widget, "只接受本地文件、文件夹或已挂载的共享目录。")
    if not paths:
        event.ignore()
        return
    event.setDropAction(Qt.CopyAction)
    event.accept()

    # Let the native drag operation unwind before models or workers change.
    def deliver():
        if accepts_file_input(widget):
            receiver(paths)
        else:
            report_input_error(widget, "任务正在进行，未添加本次输入；请结束后重试。")

    QTimer.singleShot(0, widget, deliver)


class FileInputActions(QWidget):
    """Explicit, keyboard-accessible file/folder alternatives to native dragging."""

    input_rejected = Signal(str)

    def __init__(self, owner, receiver, role="main", *, files=True, folders=True):
        super().__init__(owner)
        self.setObjectName("input-actions-" + role)
        self.owner, self.receiver = owner, receiver
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        # setVisible(True) on an unparented button creates a native top-level
        # window, even if a layout reparents it only a few lines later.
        self.files_button = QPushButton("添加文件…", self)
        self.files_button.setObjectName("input-files-" + role)
        self.files_button.clicked.connect(self.choose_files)
        if not files:
            self.files_button.hide()
        row.addWidget(self.files_button)
        self.folders_button = QPushButton("添加文件夹…", self)
        if files and folders:
            row.setSpacing(0)
            self.files_button.setProperty("cssClass", "input-files")
            self.folders_button.setProperty("cssClass", "input-folders")
        self.folders_button.setObjectName("input-folders-" + role)
        self.folders_button.clicked.connect(self.choose_folder)
        if not folders:
            self.folders_button.hide()
        row.addWidget(self.folders_button)
        row.addStretch()
        layout.addLayout(row)
        self.input_feedback = QLabel()
        self.input_feedback.setWordWrap(True)
        layout.addWidget(self.input_feedback)
        self.input_feedback.hide()

    def _deliver(self, paths):
        if not paths or not accepts_file_input(self):
            return
        valid = local_input_paths(self, paths)
        if valid:
            self.receiver(valid)

    def choose_files(self):
        if accepts_file_input(self):
            paths, _ = QFileDialog.getOpenFileNames(
                self.owner,
                "添加视频文件",
                "",
                "视频文件 ("
                + " ".join("*" + ext for ext in self.owner.cfg.video_extensions)
                + ");;所有文件 (*)",
            )
            self._deliver(paths)

    def choose_folder(self):
        if accepts_file_input(self):
            path = QFileDialog.getExistingDirectory(self.owner, "添加文件夹")
            if path:
                self._deliver([path])


# ───────────────── 可拖拽出入的列表 ─────────────────


class DragDropListWidget(QListWidget):
    """支持外部文件拖入、内部文件拖出（到资源管理器）的通用列表组件。

    内置能力：
    - Delete 键 / 右键菜单删除选中项
    - 右键菜单打开所在文件夹
    """

    input_rejected = Signal(str)
    file_dropped = Signal(str)  # 拖入时发射文件路径
    files_dropped = Signal(list)  # 批量拖入
    paths_changed = Signal(list)  # canonical file queue, including Delete/context removal

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setDragEnabled(True)
        self.setDefaultDropAction(Qt.CopyAction)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)
        self._adding_batch = False
        self.model().rowsInserted.connect(self._notify_paths)
        self.model().rowsRemoved.connect(self._notify_paths)
        self.model().modelReset.connect(self._notify_paths)

    def _notify_paths(self, *args) -> None:
        if not self._adding_batch:
            self.paths_changed.emit(self.get_all_paths())

    # ── 拖拽 ──
    def startDrag(self, supportedActions):
        """向外拖拽：将选中文件的路径作为 URL 传出（可拖到资源管理器或 bat）。"""
        items = self.selectedItems()
        if not items:
            return
        mime = QMimeData()
        urls = [QUrl.fromLocalFile(it.data(Qt.UserRole)) for it in items if it.data(Qt.UserRole)]
        if not urls:
            super().startDrag(supportedActions)
            return
        mime.setUrls(urls)
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.CopyAction)

    def dragEnterEvent(self, event):
        accept_url_drag(self, event)

    def dragMoveEvent(self, event):
        accept_url_drag(self, event)

    def dropEvent(self, event):
        receive_url_drop(self, event, self.files_dropped.emit)

    # ── 删除与右键菜单 ──
    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Delete:
            self._remove_selected()
        else:
            super().keyPressEvent(event)

    def _show_context_menu(self, pos):
        item = self.itemAt(pos)
        if not item:
            return
        fp = item.data(Qt.UserRole)
        menu = QMenu(self)
        act_open = menu.addAction("打开所在文件夹")
        menu.addSeparator()
        act_del = menu.addAction("从列表移除 (Delete)")
        action = menu.exec(self.mapToGlobal(pos))
        if action == act_open and fp:
            subprocess.Popen(f'explorer /select,"{os.path.normpath(fp)}"')
        elif action == act_del:
            self._remove_selected()

    def _remove_selected(self) -> None:
        """删除所有选中项。"""
        rows = sorted({self.row(it) for it in self.selectedItems()}, reverse=True)
        for r in rows:
            self.takeItem(r)

    # ── 数据管理 ──
    def add_item(self, text: str, file_path: str) -> None:
        """添加带路径数据的列表项，自动去重。"""
        for i in range(self.count()):
            if self.item(i).data(Qt.UserRole) == file_path:
                return
        item = QListWidgetItem(text)
        item.setData(Qt.UserRole, file_path)
        item.setToolTip(file_path)
        self.addItem(item)

    def get_all_paths(self) -> list[str]:
        """获取列表中所有项的完整路径。"""
        return [self.item(i).data(Qt.UserRole) for i in range(self.count())]

    def add_items(self, entries) -> None:
        """Append a batch with one deduplication pass and one queue notification."""
        existing = set(self.get_all_paths())
        changed = False
        updates_enabled = self.updatesEnabled()
        self._adding_batch = True
        self.setUpdatesEnabled(False)
        try:
            for text, path in entries:
                if path in existing:
                    continue
                existing.add(path)
                item = QListWidgetItem(text)
                item.setData(Qt.UserRole, path)
                item.setToolTip(path)
                self.addItem(item)
                changed = True
        finally:
            self._adding_batch = False
            self.setUpdatesEnabled(updates_enabled)
        if changed:
            self._notify_paths()


# ───────────────── 可拖拽表格（有码检测专用） ─────────────────


class DragDropTableWidget(QTableWidget):
    """支持右键菜单、拖出文件、多选的表格组件。"""

    files_dropped = Signal(list)
    input_rejected = Signal(str)

    def __init__(self, columns: list[str], parent=None):
        super().__init__(parent)
        self.setColumnCount(len(columns))
        self.setHorizontalHeaderLabels(columns)
        self.horizontalHeader().setStretchLastSection(True)
        for i in range(len(columns) - 1):
            self.horizontalHeader().setSectionResizeMode(i, QHeaderView.Stretch)
        self.horizontalHeader().setSectionResizeMode(len(columns) - 1, QHeaderView.ResizeToContents)
        self.verticalHeader().setVisible(False)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setDragEnabled(True)
        self.setDefaultDropAction(Qt.CopyAction)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setSortingEnabled(True)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._context_menu)

    def dragEnterEvent(self, event):
        accept_url_drag(self, event)

    def dragMoveEvent(self, event):
        accept_url_drag(self, event)

    def dropEvent(self, event):
        receive_url_drop(self, event, self.files_dropped.emit)

    def startDrag(self, supportedActions):
        mime = self.mimeData(self.selectedItems())
        if not mime.hasUrls():
            return
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.CopyAction)

    def _context_menu(self, pos):
        item = self.itemAt(pos)
        if not item:
            return
        fp = item.data(Qt.UserRole)
        if not fp:
            return
        menu = QMenu(self)
        act_open = menu.addAction("打开所在文件夹")
        menu.addSeparator()
        act_del = menu.addAction("从列表移除 (Delete)")
        action = menu.exec(self.mapToGlobal(pos))
        if action == act_open:
            subprocess.Popen(f'explorer /select,"{os.path.normpath(fp)}"')
        elif action == act_del:
            rows = sorted({it.row() for it in self.selectedItems()}, reverse=True)
            for r in rows:
                self.removeRow(r)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Delete:
            rows = sorted({it.row() for it in self.selectedItems()}, reverse=True)
            for r in rows:
                self.removeRow(r)
        else:
            super().keyPressEvent(event)

    def mimeData(self, items):
        mime = QMimeData()
        urls = []
        seen = set()
        for it in items:
            fp = it.data(Qt.UserRole)
            if fp and fp not in seen:
                urls.append(QUrl.fromLocalFile(fp))
                seen.add(fp)
        mime.setUrls(urls)
        return mime

    def add_file_row(self, filename: str, date_str: str, file_path: str) -> None:
        """添加一行，自动去重。"""
        for r in range(self.rowCount()):
            if self.item(r, 0) and self.item(r, 0).data(Qt.UserRole) == file_path:
                return
        self.setSortingEnabled(False)
        r = self.rowCount()
        self.insertRow(r)
        name_item = QTableWidgetItem(filename)
        date_item = QTableWidgetItem(date_str)
        name_item.setData(Qt.UserRole, file_path)
        date_item.setData(Qt.UserRole, file_path)
        name_item.setToolTip(file_path)
        name_item.setFlags(name_item.flags() & ~Qt.ItemIsEditable)
        date_item.setFlags(date_item.flags() & ~Qt.ItemIsEditable)
        self.setItem(r, 0, name_item)
        self.setItem(r, 1, date_item)
        self.setSortingEnabled(True)

    def clear_all(self) -> None:
        self.setRowCount(0)

    def gather_all_paths(self) -> set[str]:
        """获取表中所有唯一文件路径。"""
        paths = set()
        for r in range(self.rowCount()):
            it = self.item(r, 0)
            if it and it.data(Qt.UserRole):
                paths.add(it.data(Qt.UserRole))
        return paths


# ───────────────── 日志面板 ─────────────────


class LogPanel(QTextEdit):
    """只在读者位于末尾时跟进。子进程输出和文件名始终按纯文本插入。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setAccessibleName("运行日志")
        self.setToolTip("向上滚动可暂停跟随，回到底部继续。保留最近 5000 行。")
        self.document().setMaximumBlockCount(5000)
        self._buffer = deque(maxlen=5000)
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setInterval(45)
        self._flush_timer.timeout.connect(self._drain)
        self._immediate = 0

    def clear(self):
        self._buffer.clear()
        self._immediate = 0
        self._flush_timer.stop()
        super().clear()

    def toPlainText(self):
        self._drain()
        return super().toPlainText()

    def _drain(self):
        self._immediate = 0
        if not self._buffer:
            return
        text = "\n".join(self._buffer)
        self._buffer.clear()
        self._write(text)

    def _write(self, text, token=None):
        if token:
            self._drain()
        sb = self.verticalScrollBar()
        old = sb.value()
        follow = old >= sb.maximum() - 1 and not self.textCursor().hasSelection()
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.End)
        style = QTextCharFormat()
        if token:
            style.setForeground(QColor(theme.color(token)))
        cursor.beginEditBlock()
        if not self.document().isEmpty():
            cursor.insertBlock()
        cursor.insertText(str(text), style)
        cursor.endEditBlock()
        sb.setValue(sb.maximum() if follow else old)

    def log(self, text: str) -> None:
        # Feedback for a normal click stays synchronous. A burst of console
        # lines should only trigger one expensive text layout per frame batch.
        if not self._flush_timer.isActive():
            self._flush_timer.start()
        if self._immediate < 6 and not self._buffer:
            self._immediate += 1
            self._write(text)
        else:
            self._buffer.extend(line[-4096:] for line in str(text).split("\n")[-5000:])

    def log_info(self, text: str) -> None:
        self._write(text, "text_secondary")

    def log_success(self, text: str) -> None:
        self._write(text, "success")

    def log_warning(self, text: str) -> None:
        self._write(text, "warning")

    def log_error(self, text: str) -> None:
        self._write(text, "danger")


# ───────────────── 提示卡片 ─────────────────


class InfoCard(QLabel):
    """带背景色的信息提示卡片（样式由全局 QSS 的 cssClass="info-card" 控制）。"""

    def __init__(self, text: str, parent=None):
        super().__init__(text, parent)
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.setProperty("cssClass", "info-card")


# ───────────────── 双列拖拽面板（替代用） ─────────────────


class DualDropPanel(QWidget):
    """左/右两个 DragDropListWidget 的布局面板。"""

    def __init__(self, left_title: str, right_title: str, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        left_box = QVBoxLayout()
        left_box.addWidget(QLabel(left_title))
        self.left_list = DragDropListWidget()
        left_box.addWidget(self.left_list)

        right_box = QVBoxLayout()
        right_box.addWidget(QLabel(right_title))
        self.right_list = DragDropListWidget()
        right_box.addWidget(self.right_list)

        layout.addLayout(left_box)
        layout.addLayout(right_box)


# ───────────────── 横向条形图（画像可视化） ─────────────────


class HBarChart(QWidget):
    """一行行"名称 + 进度条 + 数值"的横向条形图，适合 Top 排名可视化。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: list[QProgressBar] = []
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)

    def clear(self) -> None:
        while self._layout.count():
            it = self._layout.takeAt(0)
            if it.widget():
                it.widget().hide()
                it.widget().deleteLater()
        self._rows = []

    def add(
        self, label: str, value: float, maxv: float, sub: str = "", color_key: str = "accent"
    ) -> None:
        """value: 当前值；maxv: 最大值用于归一化；sub: 右侧附加说明。"""
        row = QFrame()
        row.setObjectName("barRow")
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        lbl = QLabel(label)
        lbl.setObjectName("barLabel")
        lbl.setMaximumWidth(160)
        lbl.setMinimumWidth(110)
        lay.addWidget(lbl)
        bar = QProgressBar()
        bar.setRange(0, 100)
        bar.setTextVisible(False)
        bar.setAccessibleName(label)
        bar.setValue(0)
        m = maxv or 1
        bar.setValue(int(value / m * 100))
        col = theme.color(color_key)
        bar.setStyleSheet(f"""
            QProgressBar {{
                background: {theme.color("bg_input")};
                border: 1px solid {theme.color("border")};
                border-radius: 5px; height: 14px;
            }}
            QProgressBar::chunk {{
                background: {col}; border-radius: 4px;
            }}""")
        lay.addWidget(bar, 1)
        val = QLabel(sub or f"{value:g}")
        val.setObjectName("barValue")
        val.setMinimumWidth(70)
        val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(val)
        self._layout.addWidget(row)
        self._rows.append(bar)


# ───────────────── 表格占比条 delegate ─────────────────


class TableBarDelegate(QStyledItemDelegate):
    """在单元格中绘制一个横向占比条 + 文字。项需在 Qt.UserRole 存入 0-100 数值。"""

    def paint(self, painter: QPainter, option, index) -> None:
        value = index.data(Qt.UserRole)
        if isinstance(value, (int, float)):
            # 背景
            painter.fillRect(option.rect, QColor(theme.color("bg_input")))
            ratio = max(0.0, min(1.0, float(value) / 100.0))
            w = int(option.rect.width() * ratio)
            rc = QRectF(option.rect.left(), option.rect.top() + 2, w, option.rect.height() - 4)
            painter.fillRect(rc, QColor(theme.color("progress")))
            # 文字
            text = index.data(Qt.DisplayRole)
            painter.setPen(QColor(theme.color("text_primary")))
            painter.drawText(option.rect, Qt.AlignCenter, str(text))
        else:
            super().paint(painter, option, index)


class NumericItem(QTableWidgetItem):
    """按数值排序的表项（UserRole 存数值；解决按字符串排序的 bug）。"""

    def __lt__(self, other: QTableWidgetItem) -> bool:
        a = self.data(Qt.UserRole)
        b = other.data(Qt.UserRole)
        try:
            return float(a) < float(b)
        except (TypeError, ValueError):
            return super().__lt__(other)


def make_number_item(text: str, number: float) -> NumericItem:
    """可排序数值项：显示 text，排序/绘制用 number（存 UserRole）。"""
    item = NumericItem(str(text))
    item.setData(Qt.UserRole, float(number))
    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
    return item


# ───────────────── 环形图（占比可视化，QPainter 自绘）─────────────────


class DonutChart(QWidget):
    """环形图：显示一组 (label, value, color_key) 的占比。随主题切换用 theme.color()。

    用 QPainter 绘制，无第三方依赖。value 全为 0 时显示"暂无数据"文字。
    """

    def __init__(self, parent=None, center_text: str = ""):
        super().__init__(parent)
        self._segments: list[tuple[str, float, str]] = []  # (label, value, color_key)
        self._center_text = center_text
        self.setMinimumHeight(140)
        self.setAccessibleName("分类占比")

    def set_center(self, text: str) -> None:
        self._center_text = text
        self.update()

    def set_data(self, segments: list[tuple[str, float, str]]) -> None:
        """segments: [(label, value, color_key)]，color_key 如 'accent'/'success'..."""
        self._segments = segments
        total = sum(value for _, value, _ in segments)
        details = "\n".join(
            f"{label}　{value:g}　{value / total:.1%}" for label, value, _ in segments
            if value > 0 and total > 0
        )
        self.setToolTip(details)
        self.setAccessibleDescription(details or "暂无数据")
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        side = min(w, h) - 20
        if side <= 0:
            p.end()
            return
        rect = QRectF((w - side) / 2, (h - side) / 2, side, side)
        total = sum(v for _, v, _ in self._segments)
        # 背景环
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.color("bg_hover")))
        ring_w = side * 0.22
        p.drawEllipse(rect)

        if total > 0:
            start = 90 * 16  # 从顶部开始，PySide 角度单位 1/16 度
            cumulative = 0
            labels = []
            for _, value, ck in self._segments:
                if value <= 0:
                    continue
                cumulative += value
                end = 90 * 16 - round(cumulative / total * 360 * 16)
                span = end - start
                p.setBrush(QColor(theme.color(ck)))
                p.drawPie(rect, start, span)
                labels.append((math.radians((start + end) / 32), value / total))
                start = end
            # A small sector must never spill its label into a neighbour.
            font = self.font()
            font.setPointSize(9)
            font.setBold(True)
            p.setFont(font)
            p.setPen(QColor(theme.color("selection_text")))
            radius = (side - ring_w) / 2
            metrics = p.fontMetrics()
            for angle, fraction in labels:
                text = f"{fraction:.0%}"
                width, height = metrics.horizontalAdvance(text) + 3, metrics.height() + 2
                room = 2 * radius * math.sin(math.pi * min(fraction, .5))
                if math.hypot(width, height) <= min(ring_w, room):
                    x = w / 2 + radius * math.cos(angle)
                    y = h / 2 - radius * math.sin(angle)
                    p.drawText(QRectF(x - width / 2, y - height / 2, width, height), Qt.AlignCenter, text)
            p.setPen(Qt.NoPen)
        # 挖空中心
        inner = side - 2 * ring_w
        if inner > 0:
            inner_rect = QRectF((w - inner) / 2, (h - inner) / 2, inner, inner)
            p.setBrush(QColor(theme.color("bg_card")))
            p.drawEllipse(inner_rect)

        # 中心文字
        if self._center_text or not total:
            p.setPen(QColor(theme.color("text_primary")))
            f = self.font()
            f.setPointSize(10)
            f.setBold(True)
            p.setFont(f)
            p.drawText(rect, Qt.AlignCenter, self._center_text if total else "暂无数据")
        p.end()


# ───────────────── 竖直柱状图（趋势可视化）─────────────────


class VBarChart(QWidget):
    """竖直柱状图：显示 (label, value, color_key) 序列，适合年份分布等趋势。"""

    def __init__(self, parent=None, max_bars: int = 12):
        super().__init__(parent)
        self._bars: list[tuple[str, float, str]] = []
        self._max_bars = max_bars
        self.setMinimumHeight(120)
        self.setAccessibleName("发行年份分布")

    def set_data(self, bars: list[tuple[str, float, str]]) -> None:
        self._bars = bars[-self._max_bars :]
        details = "\n".join(f"{label}　{value:g}" for label, value, _ in self._bars)
        self.setToolTip(details)
        self.setAccessibleDescription(details or "暂无数据")
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not self._bars:
            p.setPen(QColor(theme.color("text_muted")))
            p.drawText(self.rect(), Qt.AlignCenter, "暂无数据")
            p.end()
            return
        w, h = self.width(), self.height()
        n = len(self._bars)
        maxv = max((v for _, v, _ in self._bars), default=1) or 1
        f = self.font()
        f.setPointSize(9)
        p.setFont(f)
        metrics = p.fontMetrics()
        text_h = metrics.height() + 2
        pad_l, pad_b, pad_t, pad_r = 8, text_h + 10, text_h + 6, 8
        plot_w = w - pad_l - pad_r
        plot_h = h - pad_b - pad_t
        if min(plot_w, plot_h) <= 0:
            p.end()
            return
        slot = plot_w / n
        bar_w = min(slot * 0.6, 34)
        widest = max(metrics.horizontalAdvance(str(label)) for label, _, _ in self._bars)
        label_stride = max(1, math.ceil((widest + 2) / slot))
        # Reserve the actual text bounds so gridlines never cross digits.
        values = []
        grid = QRegion(self.rect())
        for i, (_, value, _) in enumerate(self._bars):
            center = pad_l + slot * (i + .5)
            y = pad_t + plot_h * (1 - value / maxv)
            text = str(int(value))
            width = metrics.horizontalAdvance(text) + 2
            if width <= slot or value == maxv:
                box = QRectF(center - width / 2, y - text_h - 3, width, text_h)
                grid = grid.subtracted(QRegion(box.toAlignedRect()))
                values.append((box, text))
        p.save()
        p.setClipRegion(grid)
        for g in range(4):
            gy = pad_t + plot_h * g / 3
            p.setPen(QColor(theme.color("border")))
            p.drawLine(pad_l, int(gy), pad_l + plot_w, int(gy))
        p.restore()
        for i, (label, value, ck) in enumerate(self._bars):
            x = pad_l + slot * i + (slot - bar_w) / 2
            bh = (value / maxv) * plot_h
            y = pad_t + plot_h - bh
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(theme.color(ck)))
            p.drawRoundedRect(QRectF(x, y, bar_w, bh), 2, 2)
            center = x + bar_w / 2
            # 标签
            if (n - i - 1) % label_stride:
                continue
            p.setPen(QColor(theme.color("text_muted")))
            p.drawText(
                QRectF(center - widest / 2 - 1, pad_t + plot_h + 4, widest + 2, text_h),
                Qt.AlignCenter,
                str(label),
            )
        p.setPen(QColor(theme.color("text_secondary")))
        for box, text in values:
            p.drawText(box, Qt.AlignCenter, text)
        p.end()


# ───────────────── 封面缩略图（打标卡片/删除候选用）─────────────────


class CoverThumb(QWidget):
    """居中显示一张封面图，按比例缩放适配，无图时画占位符。

    path 为空或文件不存在时显示"无封面"灰色占位（含🎬图标）。
    """

    def __init__(self, parent=None, size: int = 96):
        super().__init__(parent)
        self._size = size
        self._path: str | None = None
        self.setFixedSize(size, size)

    def set_cover(self, path: str | None) -> None:
        self._path = path if path and os.path.isfile(path) else None
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        rect = self.rect().adjusted(2, 2, -2, -2)
        # 背景
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.color("bg_hover")))
        p.drawRoundedRect(rect, 6, 6)
        if self._path:
            pix = QPixmap(self._path)
            if not pix.isNull():
                scaled = pix.scaled(
                    self._size - 6, self._size - 6, Qt.KeepAspectRatio, Qt.SmoothTransformation
                )
                x = (self.width() - scaled.width()) / 2
                y = (self.height() - scaled.height()) / 2
                p.drawPixmap(int(x), int(y), scaled)
                p.end()
                return
        # 占位符
        p.setPen(QColor(theme.color("text_muted")))
        f = self.font()
        f.setPointSize(9)
        p.setFont(f)
        p.drawText(self.rect(), Qt.AlignCenter, "🎬\n无封面")
        p.end()


# 单元格封面 delegate：在表格单元格里画封面（项在 Qt.DecorationRole 存路径）
class CoverThumbDelegate(QStyledItemDelegate):
    """在单元格中绘制封面缩略图。项需在 Qt.DecorationRole 存入封面路径。"""

    THUMB = 40

    def paint(self, painter: QPainter, option, index) -> None:
        path = index.data(Qt.DecorationRole)
        # 画选中态背景
        if option.state & QStyle.State_Selected:
            painter.fillRect(option.rect, QColor(theme.color("accent_dark")))
        if path and os.path.isfile(str(path)):
            pix = QPixmap(str(path))
            if not pix.isNull():
                scaled = pix.scaled(
                    self.THUMB, self.THUMB, Qt.KeepAspectRatio, Qt.SmoothTransformation
                )
                x = option.rect.center().x() - scaled.width() / 2
                y = option.rect.center().y() - scaled.height() / 2
                # 圆角裁剪
                painter.save()
                painter.setRenderHint(QPainter.Antialiasing)
                painter.setRenderHint(QPainter.SmoothPixmapTransform)
                painter.drawPixmap(int(x), int(y), scaled)
                painter.restore()
                return
        # 无图占位
        painter.setPen(QColor(theme.color("text_muted")))
        painter.drawText(option.rect, Qt.AlignCenter, "–")


def confirm_lines(rows) -> list[str]:
    """确认框里每一行「新版本 → 原文件」。

    只写文件名不写完整路径：同名附属文件本来就在同一目录，全路径几十条写下来
    除了撑爆窗口没有别的作用（要看全路径，表格里有）。
    """
    return [f'{os.path.basename(str(row.get("source", "")))}'
            f'  →  {os.path.basename(str(row.get("target", "")))}'
            for row in rows]


class ScrollableListDialog(QDialog):
    """固定尺寸、清单可滚动的确认框。

    ``QMessageBox`` 的正文会把窗口撑高：几十条路径就能让它比屏幕还高，
    底下的「确认 / 取消」被顶到屏幕外，整批没法确认。这里把清单放进固定高度
    的滚动区，条目再多也不会长过 460 像素。
    """

    def __init__(self, parent=None, *, title: str, headline: str,
                 lines=None, rows=None, notes: str = '',
                 ok_text: str = '确认', cancel_text: str = '取消',
                 empty_text: str = ''):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        layout = QVBoxLayout(self)

        head = QLabel(headline)
        head.setWordWrap(True)
        layout.addWidget(head)

        body = list(lines) if lines is not None else confirm_lines(rows or [])
        if body:
            view = QPlainTextEdit()
            view.setReadOnly(True)
            view.setLineWrapMode(QPlainTextEdit.NoWrap)
            view.setPlainText('\n'.join(body))
            # 固定高度是重点：清单再长也不会把按钮挤出可视区域
            view.setFixedHeight(260)
            layout.addWidget(view)
        elif empty_text:
            layout.addWidget(QLabel(empty_text))

        if notes:
            note = QLabel(notes)
            note.setWordWrap(True)
            note.setProperty('cssClass', 'muted-label')
            layout.addWidget(note)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(ok_text)
        buttons.button(QDialogButtonBox.Ok).setProperty('cssClass', 'accent')
        buttons.button(QDialogButtonBox.Cancel).setText(cancel_text)
        buttons.button(QDialogButtonBox.Ok).setAutoDefault(False)
        buttons.button(QDialogButtonBox.Cancel).setDefault(True)
        buttons.button(QDialogButtonBox.Cancel).setFocus()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.resize(720, 460)

    @classmethod
    def ask(cls, parent=None, **kwargs) -> bool:
        return cls(parent, **kwargs).exec() == QDialog.Accepted


class MultiPickDialog(QDialog):
    """从一长串取值里多选（标签、演员这类可能上百个的维度）。

    用 QMenu 铺一长条勾选项根本没法用：既不能搜索，也太高。这里给一个带搜索框
    的列表，勾选后确定。搜索只过滤显示，已勾选但被过滤掉的项不会丢。
    """

    def __init__(self, parent=None, *, title: str = '选择', values=(), selected=(),
                 hint: str = '', empty_text: str = '没有可选项'):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self._all = [str(v) for v in values]
        self._chosen = {str(v) for v in (selected or ())}

        layout = QVBoxLayout(self)
        if hint:
            label = QLabel(hint)
            label.setWordWrap(True)
            layout.addWidget(label)

        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索…')
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._refill)
        layout.addWidget(self.search)

        self.list = QListWidget()
        self.list.setSelectionMode(QListWidget.NoSelection)
        self.list.setFixedHeight(300)
        self.list.itemChanged.connect(self._remember)
        layout.addWidget(self.list)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText('确定')
        buttons.button(QDialogButtonBox.Cancel).setText('取消')
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        if not self._all:
            self.list.addItem(QListWidgetItem(empty_text))
        else:
            self._refill()
        self.resize(460, 480)

    def _refill(self):
        word = self.search.text().strip().casefold()
        self.list.clear()
        for value in self._all:
            if word and word not in value.casefold():
                continue
            item = QListWidgetItem(value)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if value in self._chosen else Qt.Unchecked)
            self.list.addItem(item)

    def _remember(self, item):
        if item.checkState() == Qt.Checked:
            self._chosen.add(item.text())
        else:
            self._chosen.discard(item.text())

    def selected_values(self) -> list[str]:
        return [v for v in self._all if v in self._chosen]

    @classmethod
    def pick(cls, parent=None, **kwargs):
        dialog = cls(parent, **kwargs)
        if dialog.exec() != QDialog.Accepted:
            return None
        return dialog.selected_values()
