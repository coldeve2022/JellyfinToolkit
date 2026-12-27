"""Native workspace for a reviewed intake batch. Only the footer advances a batch."""
from __future__ import annotations

from pathlib import Path
import uuid
import sqlite3

from PySide6.QtCore import (
    QAbstractTableModel, QModelIndex, QPointF, QRectF, QSignalBlocker, Qt, QTimer,
    QUrl, QVariantAnimation, QEasingCurve,
)
from PySide6.QtGui import QDesktopServices, QLinearGradient, QPainter, QPen, QPainterPath
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QProgressBar, QSizePolicy,
    QStackedWidget, QTableView, QVBoxLayout, QWidget,
)

from automation import intake as flow, intake_workflow as recipes, intake_resume as cursor
from ui.forms import button, choice, message
from ui.glass import GlassTabs, GlassTabWidget, animate_value, tint
from ui.services import TaskManager, after_stopped, busy, events, start_task, stop_page
from ui.widgets import LogPanel, ScrollableListDialog
from ui.workflow import ActionBar, ActionMenu
from utils.task_progress import task_summary
from workers.intake import IntakeWorker

MODES = {
    "scan": ("配对入库", "拖入新片，先看配对清单", "按编号查找旧版。核对原路径、时长和备份后，再决定是否入库。"),
    "direct": ("单独压缩", "选择要压缩的 MP4 或 MKV", "预检压缩计划，确认后原位压缩，保留原件备份。"),
    "filecheck": ("文件校验", "检查本地视频", "读取视频流、编码、分辨率和时长，在六个位置抽样检查文件数据。"),
    "inventory": ("字幕盘点", "检查字幕和音轨", "核对外挂字幕的语种、时间轴和内嵌轨道。可把缺字幕的影片转给批量生成。"),
    "resume": ("继续批次", "从上次停下的地方继续", "按步骤查找批次。打开后先核对上次的结果，再选择下一步。"),
}
RESUME_OPTIONS = (("", "所有记录"), ("paused", "中断待续办"), ("apply", "配对与入库"), ("compress", "压缩与重连"),
                  ("verify", "校验成片"), ("subtitles", "字幕复核"), ("finish", "批次收尾"))
ROUTE_OPTIONS = tuple((key, data[0]) for key, data in flow.ROUTES.items())


def _reviewable(row):
    return row.get("stage") == "verified" and row.get("subtitle", {}).get("can_review")


class InboxMark(QWidget):
    """Two film frames and a drop arrow. No idle repainting."""
    def __init__(self):
        super().__init__()
        self.setFixedSize(118, 82)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        for i in range(2):
            p.save()
            p.translate(53 + i * 7, 36 + i * 9)
            p.rotate(-13 if not i else 6)
            fill = QLinearGradient(-40, -27, 48, 38)
            fill.setColorAt(0, tint("lens", .78))
            fill.setColorAt(.52, tint("accent", .85 if i else .48))
            fill.setColorAt(1, tint("iris", .94))
            p.setPen(QPen(tint("glass_edge"), 1.4))
            p.setBrush(fill)
            p.drawRoundedRect(QRectF(-40, -26, 80, 52), 10, 10)
            p.setPen(Qt.NoPen)
            p.setBrush(tint("selection_text", .82))
            for x in range(-31, 32, 10):
                p.drawRoundedRect(QRectF(x, -20, 5, 2.8), 1, 1)
            if i:
                p.setPen(QPen(tint("selection_text"), 3.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                path = QPainterPath(QPointF(0, -9))
                path.lineTo(0, 9)
                path.moveTo(-8, 1)
                path.lineTo(0, 9)
                path.lineTo(8, 1)
                path.moveTo(-13, 15)
                path.lineTo(13, 15)
                p.drawPath(path)
            p.restore()
        p.end()


class StageStrip(QWidget):
    """Non-clickable status rail. Mark current position without implying success."""
    def __init__(self):
        super().__init__()
        self.setFixedHeight(46)
        self._labels = ()
        self._step = 0
        self._x = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(320)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._move)

    def _move(self, value):
        self._x = value
        self.update()

    def set_stage(self, phase, direct=False, route="full", workflow=None):
        _, compress, subtitles = flow.ROUTES[route]
        labels = (("选片", "压缩", "结果") if direct else ("配对", "清单") if route == "pair" else
                  ("配对", "入库") + (("压缩",) if compress else ()) + ("校验",) +
                  (("字幕",) if subtitles else ()) + ("收尾",))
        if direct and workflow:
            labels = ("选片", "压缩", "校验") + (("字幕",) if subtitles else ()) + ("结果",)
        name = {"paired": labels[0], "apply": "入库", "ready": "压缩", "planned": "压缩",
                "monitor": "压缩", "verify": "校验", "checked": "校验", "subtitles": "字幕"}.get(phase)
        step = labels.index(name) if name in labels else len(labels) - 1
        if self._labels == labels and step == self._step:
            return
        self._anim.stop()
        snap = self._labels != labels or self.window().property("reduceMotion") or not self.isVisible()
        self._labels, self._step = labels, step
        self.setAccessibleName(f"当前步骤 {step + 1} / {len(labels)}，{labels[step]}")
        if snap:
            self._move(float(step))
        else:
            animate_value(self._anim, self._x, float(step), 210)

    def paintEvent(self, event):
        if not self._labels:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        width = self.width() / len(self._labels)
        lens = QRectF(width * self._x + 2, 4, width - 4, 38)
        fill = QLinearGradient(lens.topLeft(), lens.bottomRight())
        fill.setColorAt(0, tint("lens", .24))
        fill.setColorAt(.62, tint("bg_card", .8))
        fill.setColorAt(1, tint("iris", .23))
        painter.setPen(QPen(tint("accent", .26), 1))
        painter.setBrush(fill)
        painter.drawRoundedRect(lens, 17, 17)
        for i, name in enumerate(self._labels):
            x = width * (i + .5)
            active = i == self._step
            painter.setPen(Qt.NoPen)
            painter.setBrush(tint("accent") if active else tint("text_secondary", .12))
            painter.drawEllipse(QPointF(x - 21, 23), 10, 10)
            painter.setPen(tint("selection_text" if active else "text_secondary"))
            painter.drawText(QRectF(x - 31, 11, 20, 24), Qt.AlignCenter, str(i + 1))
            painter.setPen(tint("accent" if active else "text_secondary"))
            painter.drawText(QRectF(x - 7, 9, 43, 28), Qt.AlignCenter, name)
        painter.end()


class IntakeModel(QAbstractTableModel):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.rows, self.visible = [], []
        self.editable = False
        self.cleaning = False
        self.headers = ()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.visible)

    def columnCount(self, parent=QModelIndex()):
        return len(self.headers)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self.headers[section]
        return super().headerData(section, orientation, role)

    def reset(self, rows, *, editable, cleaning, query=""):
        self.beginResetModel()
        self.rows = rows
        self.editable, self.cleaning = editable, cleaning
        self.check = self.owner.batch["phase"] if self.owner.batch["phase"] in flow.CHECKS else ""
        self.headers = (("文件", "文件校验", "体积", "编码", "核对说明") if self.check == "filecheck" else
                        ("文件", "字幕状态", "外挂 / 内嵌", "语种", "核对说明") if self.check else
                        ("文件", "安全检查", "处理依据") if cleaning else
                        ("新片 / 编号", "建议", "原片 → 新片", "处理依据") if editable else
                        ("文件", "入库 / 校验", "压缩", "字幕", "核对说明"))
        terms = query.casefold().split()
        self.visible = [i for i, row in enumerate(rows) if not terms or all(
            t in " ".join(str(row.get(k, "")) for k in ("code", "src", "dst", "path", "reason")).casefold()
            for t in terms)]
        self.endResetModel()

    def flags(self, index):
        flags = super().flags(index)
        if self.editable and index.isValid() and index.column() == 0:
            if self.rows[self.visible[index.row()]].get("eligible"):
                flags |= Qt.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Qt.EditRole):
        if (role != Qt.CheckStateRole or not self.flags(index) & Qt.ItemIsUserCheckable
                or self.owner.running):
            return False
        row = self.rows[self.visible[index.row()]]
        row["selected"] = value == Qt.Checked or value == Qt.Checked.value
        self.dataChanged.emit(index, index, [role])
        self.owner.sync()
        self.owner.save_selection()
        return True

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[self.visible[index.row()]]
        col = index.column()
        if role == Qt.CheckStateRole and not col and self.editable and row["eligible"]:
            return Qt.Checked if row["selected"] else Qt.Unchecked
        if role == Qt.ForegroundRole and col == 1:
            if row.get("error"):
                return tint("danger")
            if self.editable or self.cleaning:
                return tint("success" if row.get("eligible", row.get("safe")) else "warning")
        if role not in (Qt.DisplayRole, Qt.ToolTipRole, Qt.AccessibleTextRole):
            return None
        if self.check == "filecheck":
            fields = (Path(row["src"]).name, flow.stage_label(row), size(row["src_size"]),
                      row.get("codec") or "—", flow.describe(row))
        elif self.check == "inventory":
            sub = row.get("subtitle") or {}
            tracks = f"{sub.get('track_count', 0)} / {len(sub.get('embedded_tracks', []))}"
            fields = (Path(row["src"]).name, "文件异常" if row.get("error") else
                      flow.SUB_LABELS.get(sub.get("state"), "需核对"), tracks,
                      "、".join(sub.get("languages", [])) or "—", flow.describe(row))
        elif self.cleaning:
            fields = (Path(row["path"]).name, "可隔离" if row["safe"] else "保留", row["reason"])
        elif self.editable:
            old = size(row["old_size"]) + " → " if row.get("old_size") else ""
            fields = (row.get("code") or Path(row["src"]).name, flow.KINDS.get(row["kind"], "待检查"),
                      old + size(row.get("src_size")), row["reason"])
        else:
            fields = (Path(row["dst"]).name, flow.stage_label(row),
                      flow.compression_label(row.get("compression", {}).get("state")),
                      flow.SUB_LABELS.get(row.get("subtitle", {}).get("state"), "—"), flow.describe(row))
        return str(fields[col])


def size(value):
    value = int(value or 0)
    return f"{value / (1024**3):.2f} GiB" if value >= 1024**3 else f"{value / (1024**2):.1f} MiB"


class IntakePage(QWidget):
    def __init__(self, cfg, parent):
        super().__init__(parent)
        self.parent_page = parent
        self.cfg = cfg
        self.batch = self.worker = None
        self.running = False
        self._build()
        self.setAcceptDrops(True)
        TaskManager.instance().changed.connect(self._task)
        self.sync()

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)
        top = QHBoxLayout()
        self.heading = QLabel("新片入库")
        self.heading.setProperty("cssClass", "panel-title")
        self.heading.setMinimumWidth(90)
        self.heading.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        top.addWidget(self.heading, 1)
        self.history = QComboBox()
        self.history.setAccessibleName("继续入库批次")
        self.history.setFixedWidth(208)
        self.history.activated.connect(self._history)
        top.addWidget(self.history)
        self.new = button("新建", lambda: self.reset(open_editor=True))
        top.addWidget(self.new)
        self.settings = button("压缩设置", self._settings)
        self.connection = button("媒体库连接", lambda: self.window().open_settings_section("连接"))
        self.subtools = button("字幕工具", lambda: self.window().open_settings_section("媒体工具"))
        self.open_dir = button("打开批次目录", self._folder)
        self.export = button("导出脱敏报告…", self._export)
        self.undo = button("撤回本批变更…", lambda: self._act("rollback"))
        self.more = ActionMenu("批次", (self.connection, self.settings, self.subtools, None,
                                      self.open_dir, self.export, self.undo))
        top.addWidget(self.more)
        root.addLayout(top)
        self.strip = StageStrip()
        root.addWidget(self.strip)
        self.modes = GlassTabs()
        self.modes.setAccessibleName("本次任务")
        for name, _, tip in MODES.values():
            self.modes.setTabToolTip(self.modes.addTab(name), tip)
        self.modes.currentChanged.connect(self.sync)
        root.addWidget(self.modes)
        self.body = QStackedWidget()
        root.addWidget(self.body, 1)
        landing = QFrame()
        landing.setProperty("cssClass", "panel-card")
        layout = QVBoxLayout(landing)
        layout.setContentsMargins(24, 18, 24, 18)
        layout.setSpacing(10)
        layout.addStretch(2)
        self.inbox_mark = InboxMark()
        layout.addWidget(self.inbox_mark, 0, Qt.AlignCenter)
        title = self.prompt = QLabel()
        title.setProperty("cssClass", "page-title")
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)
        self.explanation = message()
        self.explanation.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.explanation)
        self.route = choice(ROUTE_OPTIONS, "full")
        self.route.setAccessibleName("配对后的步骤")
        self.route.setMinimumWidth(260)
        self.route.currentIndexChanged.connect(self.sync)
        self.mode_tip = message()
        self.mode_tip.setAlignment(Qt.AlignCenter)
        self.resume_stage = choice(RESUME_OPTIONS, "")
        self.resume_stage.setAccessibleName("按可继续步骤筛选")
        self.resume_stage.currentIndexChanged.connect(self._resume_list)
        self.resume_batch = QComboBox()
        self.resume_batch.setAccessibleName("选择要继续的批次")
        self.resume_batch.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.resume_batch.setFixedWidth(300)
        self.resume_button = button("打开批次", lambda: self.open_batch(self.resume_batch.currentData()))
        options = QWidget()
        options.setFixedHeight(max(36, self.route.sizeHint().height(), self.resume_stage.sizeHint().height()))
        group = QHBoxLayout(options)
        group.setContentsMargins(0, 0, 0, 0)
        group.addStretch()
        group.addWidget(self.route)
        group.addWidget(self.mode_tip)
        group.addWidget(self.resume_stage)
        group.addWidget(self.resume_batch)
        group.addStretch()
        layout.addWidget(options)
        pick = QHBoxLayout()
        pick.addStretch()
        self.folder_button = button("选择文件夹…", lambda: self._pick(True))
        self.folder_button.setProperty("cssClass", "accent")
        self.files_button = button("选择视频…", lambda: self._pick(False))
        pick.addWidget(self.folder_button)
        pick.addWidget(self.files_button)
        pick.addWidget(self.resume_button)
        pick.addStretch()
        layout.addLayout(pick)
        layout.addStretch(2)
        self.body.addWidget(landing)
        panel = QWidget()
        inner = QVBoxLayout(panel)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(5)
        tools = QHBoxLayout()
        self.count = message()
        tools.addWidget(self.count, 1)
        self.review_route = choice(ROUTE_OPTIONS, "full")
        self.review_route.setAccessibleName("调整配对后的步骤")
        self.review_route.activated.connect(self._change_route)
        tools.addWidget(self.review_route)
        self.select_all = button("勾选本页", self._select)
        tools.addWidget(self.select_all)
        self.backend = QComboBox()
        self.backend.addItem("本地压缩 · FFmpeg", "local")
        self.backend.addItem("映简 · 保留备份", "yingjian")
        self.backend.setAccessibleName("压缩方式")
        self.backend.currentIndexChanged.connect(self.sync)
        tools.addWidget(self.backend)
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("筛选文件或编号")
        self.search.setAccessibleName("筛选当前批次")
        self.search.setFixedWidth(158)
        self.search.textChanged.connect(self._render)
        tools.addWidget(self.search)
        inner.addLayout(tools)
        self.tabs = GlassTabWidget()
        self.tabs.setProperty("taskInteractive", True)
        self.table = QTableView()
        self.table.setAccessibleName("批次处理清单")
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(35)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.model = IntakeModel(self)
        self.table.setModel(self.model)
        self.table.selectionModel().currentChanged.connect(self._detail)
        self.tabs.addTab(self.table, "处理清单")
        self.log = LogPanel()
        self.tabs.addTab(self.log, "运行日志")
        inner.addWidget(self.tabs, 1)
        details = QHBoxLayout()
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setMaximumHeight(85)
        self.detail.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.detail.setMinimumHeight(52)
        self.detail.setAccessibleName("当前文件核对详情")
        self.detail.setProperty("taskInteractive", True)
        details.addWidget(self.detail, 1)
        self.pick_candidate = button("核对旧版…", self._candidate)
        self.approve = button("审阅字幕…", lambda: self._act("approve"))
        details.addWidget(self.pick_candidate)
        details.addWidget(self.approve)
        inner.addLayout(details)
        self.body.addWidget(panel)
        self.notice = message()
        self.notice.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.notice.setMaximumHeight(62)
        root.addWidget(self.notice)
        self.primary = button("继续", lambda: self._act(self.next_action))
        self.alt = button("备用", lambda: self._act(self.alternative))
        self.keep = button("保留并结束", lambda: self._act("finish"))
        self.stop = button("停止", self._stop)
        self.pause = button("暂停", self._pause)
        self.cancel_remote = button("取消压缩", self._cancel)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        for control in (self.stop, self.pause, self.cancel_remote):
            control.setEnabled(False)
        self.footer = ActionBar(self.primary, secondary=(self.keep, self.alt),
                                running=(self.pause, self.cancel_remote, self.stop), progress=self.progress)
        root.addWidget(self.footer)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.inbox_mark.setVisible(self.height() > 440)
        self.detail.setMaximumHeight(62 if self.height() < 480 else 85)

    def _settings(self):
        window = self.window()
        if window.goto_label("设置"):
            window._pages[window.stack.currentIndex()].open_compression()

    def _folder(self):
        if self.batch:
            path = flow.batch_root() / self.batch["id"]
            if not path.is_dir():
                path = path.parent
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _export(self):
        if not self.batch:
            return
        name, _ = QFileDialog.getSaveFileName(self, "导出脱敏报告",
                                              f"入库-{self.batch['id'][:8]}.md", "Markdown (*.md)")
        if name:
            try:
                Path(name).write_text(flow.report(self.batch), encoding="utf8")
                self.tell("报告已导出。")
            except OSError as exc:
                self.tell(f"导出失败 · {exc}")

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if (not self.running and (self.batch or self.mode != "resume")
                and urls and all(u.isLocalFile() for u in urls)
                and event.possibleActions() & Qt.CopyAction):
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dropEvent(self, event):
        self.dragEnterEvent(event)
        if event.isAccepted():
            paths = [url.toLocalFile() for url in event.mimeData().urls()]
            QTimer.singleShot(0, self, lambda: self.receive(paths))

    def _pick(self, folder, *, receiver=None):
        if folder:
            name = QFileDialog.getExistingDirectory(self, "选择本次新片目录，仅做只读扫描")
            paths = [name] if name else []
        else:
            paths, _ = QFileDialog.getOpenFileNames(self, "选择视频，仅检查输入", "", "视频 (" +
                " ".join("*." + e.lstrip(".") for e in self.cfg.video_extensions) + ")")
        if paths:
            (receiver or self.receive)(paths)

    @property
    def mode(self):
        return tuple(MODES)[self.modes.currentIndex()]

    def focus_mode(self, query):
        """Search selects a workspace only. Never start processing from navigation."""
        if self.running:
            return
        for term, mode in (("校验", "filecheck"), ("盘点", "inventory"), ("压缩", "direct"),
                           ("批次", "resume"), ("收尾", "resume"), ("清理", "resume"), ("续办", "resume")):
            if term in query:
                if self.batch:
                    self.reset()
                self.modes.setCurrentIndex(tuple(MODES).index(mode))
                if mode == "resume":
                    stage = "paused" if "续办" in query else "finish" if "收尾" in query or "清理" in query else ""
                    self.resume_stage.setCurrentIndex(self.resume_stage.findData(stage))
                return
        if not self.batch:
            self.modes.setCurrentIndex(0)

    def receive(self, paths, *, from_library=False):
        if self.running or not paths:
            return False
        mode, route = self.mode, self.route.currentData()
        if from_library:
            mode, route = "scan", "full"
        elif self.batch:
            if self.batch.get("workflow"):
                return self.start_recipe(paths, self.batch["workflow"])
            phase = self.batch["phase"]
            mode = phase if phase in flow.CHECKS else "direct" if self.batch["direct"] else "scan"
            route = self.batch.get("route", "full")
        if mode not in flow.STARTS:
            return False
        return self._launch(mode, inputs=list(dict.fromkeys(map(str, paths))), route=route)

    def start_recipe(self, paths, recipe, *, dropped=True):
        inputs = list(dict.fromkeys(map(str, paths)))
        if dropped:
            try:
                key = flow.Store().unfinished(inputs, recipe)
            except (ValueError, OSError, sqlite3.Error) as exc:
                self.tell(f"核对原批次失败 · {exc}")
                return False
            if key:
                return self.open_batch(key)
        return self._launch("workflow", inputs=inputs, workflow=recipe)

    def _change_route(self, index):
        b = self.batch
        if b and not self.running and b["phase"] == "paired" and not b["direct"]:
            route = self.review_route.itemData(index)
            if route != b.get("route", "full"):
                self._launch("route", route=route)

    def _resume_list(self):
        self.resume_batch.clear()
        try:
            for key, date, phase, title in flow.Store().recent(self.resume_stage.currentData()):
                text = f"{date[5:16].replace('T', ' ')} · {flow.PHASES[phase]} · {title}"
                self.resume_batch.addItem(text, key)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.tell(f"读取批次失败 · {exc}")
        found = self.resume_batch.count() > 0
        self.resume_button.setEnabled(found)
        if not found:
            self.resume_batch.addItem("暂无符合该步骤的批次")
        self.resume_batch.setEnabled(found)

    def _history(self, index):
        key = self.history.itemData(index)
        if key:
            self.open_batch(key)

    def open_batch(self, key):
        if self.running:
            return self.worker.intake_id == key
        return self._launch("load", key=key)

    def _refresh_history(self):
        with QSignalBlocker(self.history):
            self.history.clear()
            self.history.addItem("继续之前的批次…")
            try:
                for key, date, phase, title in flow.Store().recent():
                    self.history.addItem(f"{date[5:16].replace('T',' ')} · {flow.PHASES[phase]} · {title}", key)
            except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as exc:
                self.tell(f"无法读取批次历史 · {exc}")
            self.history.setEnabled(self.history.count() > 1 and not self.running)
            self.history.setVisible(self.history.count() > 1)

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_history()
        self.sync()

    def reset(self, *, open_editor=False):
        if self.running:
            return
        back_to_editor = self.batch and self.batch.get("workflow")
        self.batch = None
        self.search.clear()
        self.log.clear()
        self.modes.setCurrentIndex(0)
        self.route.setCurrentIndex(0)
        self.body.setCurrentIndex(0)
        self.sync()
        if open_editor and back_to_editor:
            self.parent_page.sections.setCurrentIndex(2)

    def _current(self):
        i = self.table.currentIndex().row()
        if 0 <= i < len(self.model.visible):
            return self.model.rows[self.model.visible[i]]
        return {}

    def _select(self):
        rows = [self.model.rows[i] for i in self.model.visible if self.model.rows[i]["eligible"]]
        value = not all(r["selected"] for r in rows)
        for row in rows:
            row["selected"] = value
        self.table.viewport().update()
        self.sync()
        self.save_selection()

    def save_selection(self):
        b = self.batch
        if b and b["phase"] == "paired" and not self.running:
            b["selection"] = [r["id"] for r in b["rows"] if r["selected"]]
            try:
                flow.Store().save(b, [])
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
                self.tell(f"选择没有保存，请重新打开批次核对。{exc}")

    def _render(self):
        if not self.batch:
            return
        b = self.batch
        cleaning = b["phase"] == "cleanup"
        paired = b["phase"] == "paired"
        rows = b["cleanup_entries"] if cleaning else b["rows"]
        self.model.reset(rows, editable=paired, cleaning=cleaning, query=self.search.text())
        header = self.table.horizontalHeader()
        header.setStretchLastSection(True)
        header.setMinimumSectionSize(54)
        widths = ((210, 98) if cleaning else (164, 110, 140) if paired else
                  (196, 112, 94, 86) if b["phase"] in flow.CHECKS else (170, 103, 105, 106))
        for i, width in enumerate(widths):
            self.table.setColumnWidth(i, width)
        if self.model.visible:
            self.table.selectRow(0)
        self._detail()

    def _detail(self, *_):
        row = self._current()
        self.pick_candidate.setVisible(bool(row.get("candidates") and len(row["candidates"]) > 1
                                            and self.model.editable and not self.running))
        sub = row.get("subtitle") or {}
        self.approve.setVisible(bool(self.batch and self.batch["phase"] == "subtitles"
                                     and _reviewable(row) and not self.running))
        if not row:
            self.detail.setPlainText("没有符合筛选条件的文件。")
        elif self.model.cleaning:
            self.detail.setPlainText(f"{row['path']}    {size(row.get('size'))}\n{row['reason']}")
        else:
            fields = [flow.describe(row)]
            for track in sub.get("tracks", ()):
                fields.append(f"{track.get('language', 'und')} · {track.get('cue_count', 0)} 条 · {track['path']}")
            if sub.get("path"):
                fields.append(f"字幕  {sub['path']}")
            if sub.get("preview"):
                fields.append(str(sub["preview"]).replace("\n", "  ")[:240])
            if row.get("compression", {}).get("state") == "verified":
                fields.append("压缩  " + str(row["compression"].get("reason") or "已核验"))
            fields.append(f"新片  {row['src']}")
            if row["dst"] != row["src"]:
                fields.append(f"原位  {row['dst']}")
            if row.get("item_id"):
                fields.append(f"条目  {row['item_id']}")
            if row.get("src_duration"):
                fields.append(f"新片 {row['src_codec']}  {row['src_duration']:.1f} 秒    "
                              f"原片 {row.get('old_codec') or '—'}  {row.get('old_duration', 0):.1f} 秒")
            self.detail.setPlainText("\n".join(fields))
        self.sync()

    def tell(self, text):
        self.notice.setText(str(text))
        self.notice.setToolTip(str(text))
        self.notice.setVisible(bool(text))

    def sync(self, *_):
        if not hasattr(self, "footer"):
            return
        b = self.batch
        phase = b["phase"] if b else ""
        recipe = b.get("workflow") if b else None
        pending = b.get("pending") if b else None
        direct = b["direct"] if b else self.mode == "direct"
        route = b.get("route", "full") if b else self.route.currentData()
        self.modes.setVisible(not b)
        self.strip.setVisible(bool(b) and phase not in flow.CHECKS and phase != "paused")
        if b and phase not in flow.CHECKS and phase != "paused":
            self.strip.set_stage("apply" if self.running and self.worker.action == "apply" else phase,
                                 direct, route, recipe)
        self.review_route.setVisible(phase == "paired" and not direct and not recipe)
        if b:
            self.review_route.setCurrentIndex(self.review_route.findData(route))
        self.new.setVisible(bool(b) and not self.running)
        self.open_dir.setEnabled(bool(b))
        self.export.setEnabled(bool(b))
        self.undo.setEnabled(bool(b and phase not in ("monitor", "paired", "rolled_back", "paused") and
                                  not b.get("inflight")
                                  and any(r.get("library_undo") or r.get("compression", {}).get("operation_id")
                                          for r in b["rows"])))
        if not b:
            self.heading.setText("选择本次任务")
        elif recipe:
            self.heading.setText((recipe["name"] or "自定义流程") + "  ·  " + flow.PHASES[phase])
            self.heading.setToolTip(" → ".join(recipes.STEPS[k] for k in recipe["steps"]))
        elif phase in flow.CHECKS:
            self.heading.setText(flow.PHASES[phase] + "  ·  检查结果")
        else:
            self.heading.setText(("单独压缩" if direct else "新片入库") + "  ·  " + flow.PHASES[phase])
        self.footer.setVisible(bool(b) or self.running)
        self.primary.setVisible(not self.running)
        self.alt.hide()
        self.keep.hide()
        if self.running:
            return
        self.progress.hide()
        if not b:
            mode = self.mode
            _, title, explanation = MODES[mode]
            resume = mode == "resume"
            self.prompt.setText(title)
            self.explanation.setText(explanation)
            self.route.setVisible(mode == "scan")
            tips = {
                "direct": "本地 FFmpeg  ·  映简",
                "filecheck": "视频流  /  时长  /  六点抽样",
                "inventory": "SRT  ·  ASS  ·  SSA  ·  VTT",
            }
            self.mode_tip.setText(tips.get(mode, ""))
            self.mode_tip.setVisible(mode in tips)
            self.files_button.setVisible(not resume)
            self.folder_button.setVisible(not resume)
            for widget in (self.resume_stage, self.resume_batch, self.resume_button):
                widget.setVisible(resume)
            self.history.setVisible(self.history.count() > 1 and not resume)
            if resume:
                self._resume_list()
            if mode == "scan" and (not self.cfg.jellyfin_db_path or self.cfg.library_source == "api"):
                self.tell("在「设置 → 连接」指定本地 Jellyfin 数据库和范围。单独压缩、文件校验和字幕盘点可直接选片。")
            else:
                self.tell({
                    "scan": "扫描只读取文件和库记录。入库前可在清单上调整步骤。" if route != "pair" else
                            "只列出配对结果，可导出脱敏报告。原件和媒体库保持原样。",
                    "direct": "预检后可以查看预计处理范围。实际节省不足 10% 时保留原件。",
                    "filecheck": "使用 ffprobe 检查本地文件。核对库内条目、标签和播放记录，请从「继续批次」打开入库记录。",
                    "inventory": "盘点只读。转交前再次检查视频和字幕，生成任务由你在下一页启动。",
                    "resume": "清理只处理已核验批次中的副本。隔离前会再次核对文件、库记录与字幕。",
                }[mode])
            if flow.monitor_owner():
                self.tell("映简仍有任务未核对。请从上方批次列表打开「重连映简」，确认状态。")
            return
        rows = b["rows"]
        eligible = [r for r in rows if r.get("eligible")]
        chosen = [r for r in eligible if r.get("selected")]
        shown = [rows[i] for i in self.model.visible if i < len(rows) and rows[i].get("eligible")]
        self.select_all.setVisible(phase == "paired" and bool(shown))
        self.select_all.setText("取消可见勾选" if shown and all(r["selected"] for r in shown) else "勾选可见项")
        self.backend.setVisible(not recipe and (phase == "ready" or phase == "paired" and direct))
        if recipe:
            with QSignalBlocker(self.backend):
                self.backend.setCurrentIndex(self.backend.findData(b["backend"]))
        yj = self.backend.currentData() == "yingjian"
        self.keep.setVisible(phase in ("subtitles", "verify", "checked", "attention", "cleanup") and not b.get("inflight"))
        self.count.setText(f"共 {len(rows)} 项 · 已勾选 {len(chosen)} 项" if phase == "paired"
                           else "　".join(f"{k} {v}" for k, v in flow.summary(b).items() if v))
        self.next_action, self.alternative = "", ""
        self.primary.setEnabled(True)
        def main(text, action):
            self.primary.setText(text)
            self.next_action = action
        def alt(text, action):
            self.alt.setText(text)
            self.alternative = action
            self.alt.show()

        if flow.finished_monitor(b):
            main("核对结束回执", "release_monitor")
            self.keep.hide()
            self.tell("映简已返回终态。核对原任务回执后解除监看，无需重新压缩。")
            return
        if phase == "paused" and pending:
            self.keep.hide()
            done, total = pending["done"], pending["total"]
            task = flow.ACTIONS[pending["action"]]
            if cursor.resumable(b):
                main("继续" + task + ("…" if pending["action"] in flow.WRITES else ""), "resume")
                alt("导出报告…", "export")
                count = f"已处理 {done} / {total} 项" if total else "已保存输入范围"
                self.count.setText(count)
                self.tell(f"{task} · {count}。续办时校对文件和剩余范围，原批次记录保留。")
            else:
                main("核对批次目录", "folder")
                self.tell("上次写入结果不明确。请检查操作日志和备份，已阻止重复执行。")
            return
        if phase in flow.CHECKS:
            if phase == "inventory":
                count = len(self._to_generate())
                if count:
                    main(f"转交 {count} 个缺失项", "send_missing")
                else:
                    main("导出报告…", "export")
                hint = "仅转交当前筛选内已确认缺字幕的文件，核对生成清单后再开始。"
            else:
                count = len(self._checked_paths())
                if count:
                    main(f"盘点 {count} 项字幕", "scan_subs")
                else:
                    main("导出报告…", "export")
                hint = "当前为本地文件检查。可继续盘点筛选范围内通过校验的视频。"
            if direct:
                alt("导出报告…", "export")
            else:
                alt("重新检查", "rescan")
        elif phase == "paired":
            if direct:
                main("准备映简计划…" if yj else "预检压缩", "prepare")
                hint = "仅压缩已勾选文件，不改播放记录，不自动清理备份。"
            else:
                main("审阅并入库…", "apply")
                hint = "同号只是候选。核对路径和时长，写入前停止本机 Jellyfin 服务。"
                if any(len(r.get("candidates", [])) > 1 and not r.get("eligible") for r in rows):
                    hint = "同号有多个候选。选择对应行，点「核对旧版」明确目标。"
            self.primary.setEnabled(bool(chosen))
            if not direct and self.batch["context"] != flow.context(self.cfg):
                main("按当前设置重新扫描", "rescan")
                self.primary.setEnabled(True)
                hint = "媒体库设置已改变，请重新核对本批输入。"
            elif not direct and not (self.cfg.library_scope_confirmed or self.cfg.library_scope_paths
                                     or self.cfg.library_scope_ids):
                main("选择库范围…", "scope")
                self.primary.setEnabled(True)
                hint = "选择旧片所在的媒体库范围后，再重新核对清单。"
            elif route == "pair" and not direct:
                main("导出配对报告…", "export")
                self.primary.setEnabled(True)
                alt("重新扫描", "rescan")
                hint = ("已按模板完成配对，当前清单只读。" if recipe else
                        "只做配对。可调整上方步骤，核对勾选项后再决定是否入库。")
            elif not eligible:
                alt("重新扫描", "rescan")
                if any(r["kind"] == "blocked" for r in rows) and not direct:
                    main("检查连接", "connection")
                else:
                    main("新建批次", "new")
                self.primary.setEnabled(True)
                hint = "本批没有可直接处理的文件。选择一行查看原因，调整后重新扫描。"
            elif self.search.text():
                hint = "筛选仅改变显示，已勾选的隐藏项也会列入确认清单。"
        elif phase == "ready":
            main("准备映简计划…" if yj else "预检压缩", "prepare")
            alt("不压缩，直接校验", "verify")
            hint = ("映简将核对配置和队列，启动前请重新打开 Jellyfin。" if yj else
                    "本地 CPU 压缩，实际节省不足 10% 时保留新版原片。也可保留原画质直接校验。")
        elif phase == "planned":
            main("核对并开始压缩…", "compress")
            if not direct and b["backend"] == "local":
                alt("不压缩，直接校验", "verify")
            hint = b["plan"].get("reason") or "已生成计划，核对后开始。"
        elif phase == "monitor":
            main("重连映简", "reconnect")
            hint = "映简可能还在运行。重连原有任务，不会重复启动。"
        elif phase == "checked" and not any(r.get("error") for r in rows):
            self.keep.hide()
            main("保留备份并结束", "finish")
            alt("重新校验", "verify")
            hint = "已完成所选步骤。核对结果后结束本批，字幕与备份保留原样。"
        elif phase in ("verify", "checked"):
            label = "校验并查字幕" if flow.ROUTES[route][2] else "校验成片"
            main("重新校验" if any(r.get("verification") for r in rows) else label, "verify")
            hint = ("部分项目需要核对，请查看异常行，处理后再校验。" if phase == "checked" else
                    "请等待 Jellyfin 重扫成片，再核对文件、条目 ID、播放记录和标签。未通过项保留备份。")
        elif phase == "subtitles":
            n = len(self._missing()) if recipes.includes(b, "generate") else 0
            reviews = [r for r in rows if _reviewable(r)]
            if n:
                main(f"生成 {n} 份待审字幕…", "generate")
            elif reviews:
                if _reviewable(self._current()):
                    self.approve.hide()
                    main("审阅字幕…", "approve")
                else:
                    main("定位待审字幕", "locate")
            elif flow.clearance(b):
                main("查看清理计划", "preview")
            elif recipe:
                self.keep.hide()
                main("保留备份并结束", "finish")
            else:
                main("重新校验", "verify")
            if self.next_action != "verify":
                alt("重新校验", "verify")
            if flow.clearance(b) and (n or reviews):
                alt("仅清理已通过项", "preview")
            hint = ("选择待审行查看字幕。候选未确认前只在批次内保存。" if reviews else
                    "只为缺失项生成候选，不会覆盖现有字幕。" if n else
                    "复核不确定或未压缩的项目保留原件。无需清理可直接结束。")
        elif phase == "cleanup":
            safe = [e for e in b["cleanup_entries"] if e.get("safe")]
            main(("继续隔离 " if b.get("cleanup_pending") else "隔离 ") + f"{len(safe)} 项…", "clean")
            self.primary.setEnabled(bool(safe))
            alt("重新校验", "verify")
            hint = ("仅把清单中通过的副本移到可恢复隔离区，未释放空间。" if safe else
                    "没有可安全隔离的副本。请保留备份并结束。")
        elif phase == "attention":
            main("查看处理日志", "logs")
            hint = "本批未全部完成，请核对各行和备份。不会重跑已执行的步骤。"
        else:
            main("新建批次", "new")
            alt("导出报告…", "export")
            hint = "本批已撤回。" if phase == "rolled_back" else "已收尾。未通过或跳过的项目仍保留原件及备份。"
            if b.get("cleanup_result"):
                hint = f"已隔离 {b['cleanup_result']['deleted_files']} 项，实际释放 0 B。可在任务中心恢复。"
        if b.get("inflight") and phase not in ("monitor", "done"):
            main("核对批次目录", "folder")
            self.primary.setEnabled(True)
            self.alt.hide()
            self.keep.hide()
            self.pick_candidate.hide()
            self.approve.hide()
            hint = "上次操作中断，未自动重试。请核对批次目录和备份。"
        self.tell(hint)

    def _checked_paths(self):
        return [self.model.rows[i]["src"] for i in self.model.visible
                if self.model.rows[i].get("stage") == "checked"]

    def _to_generate(self):
        return [self.model.rows[i] for i in self.model.visible
                if self.model.rows[i].get("stage") == "checked"
                and self.model.rows[i].get("subtitle", {}).get("state") == "missing"]

    def _missing(self):
        return [r for r in self.batch["rows"] if r["stage"] == "verified" and
                r.get("subtitle", {}).get("state") in ("missing", "failed")
                and not r["subtitle"].get("candidate")]

    def _candidate(self):
        from PySide6.QtWidgets import QInputDialog
        row = self._current()
        names = [f"{i + 1}  {c['path']}  ·  {size(c['size'])}" for i, c in enumerate(row["candidates"])]
        choice, ok = QInputDialog.getItem(self, "核对库内版本", "只读对比所选旧版，尚不执行替换", names, 0, False)
        if ok:
            self._launch("choose", ids=[row["id"]], index=names.index(choice))

    def _act(self, action):
        if self.running or not self.batch:
            return
        b = self.batch
        rows = b["rows"]
        if action == "new":
            return self.reset()
        if action == "settings":
            return self._settings()
        if action == "connection":
            return self.connection.click()
        if action == "scope":
            return self.window().scope_bar.open_selector()
        if action == "rescan":
            if b.get("workflow"):
                return self._launch("workflow", inputs=b["inputs"], workflow=b["workflow"])
            mode = b["phase"] if b["phase"] in flow.CHECKS else "direct" if b["direct"] else "scan"
            return self._launch(mode, inputs=b["inputs"], route=b.get("route", "full"))
        if action == "scan_subs":
            paths = self._checked_paths()
            return bool(paths) and self._launch("inventory", inputs=paths)
        if action == "send_missing":
            targets = self._to_generate()
            if targets:
                self._launch("handoff", ids=[r["id"] for r in targets])
            return
        if action == "logs":
            self.tabs.setCurrentIndex(1)
            return
        if action == "folder":
            return self._folder()
        if action == "export":
            return self._export()
        if action == "locate":
            self.search.clear()
            self.tabs.setCurrentIndex(0)
            index = next(i for i, r in enumerate(rows) if _reviewable(r))
            self.table.selectRow(index)
            return
        chosen = [r for r in rows if r.get("selected") and r["eligible"]]
        backend = self.backend.currentData()
        ids, confirm = [], None
        if action == "resume":
            if not cursor.resumable(b):
                return self.tell("请先核对上次操作记录。")
            target = b["pending"]["action"]
            remaining = cursor.pending_rows(b)
            ids = [r["id"] for r in remaining]
            if target in flow.WRITES:
                if target == "compress":
                    remaining = [r for r in rows if r["stage"] in ("applied", "direct")
                                 and r.get("compression", {}).get("state") not in ("verified", "skipped")]
                notes = {
                    "apply": "请先停服。逐项核对原批次快照和目标，保留原文件与用户数据备份。",
                    "compress": "先核对原计划、已完成文件和备份，再从未完成的文件开始。进行中的单个文件会重新编码。",
                    "generate": "仅为剩余文件生成私有候选，安装时逐项确认。",
                    "rollback": "请先停止 Jellyfin。按原顺序逆向恢复剩余项目。",
                }[target]
                lines = [f"{r['src']} → {r['dst']}" if target == "apply" else r["dst"] for r in remaining]
                confirm = ("继续" + flow.ACTIONS[target], lines or ["复核已完成项目的回执"], notes)
        elif action == "apply":
            ids = [r["id"] for r in chosen]
            confirm = ("入库", [f"{flow.KINDS[r['kind']]} · {r['src']} → {r['dst']} · ID {r['item_id']}" for r in chosen],
                       "请先停止本机 Jellyfin。将备份数据库、原视频和相关 NFO，按原路径替换或添加 LTX破解 标签。下载原片保留。")
        elif action == "prepare":
            if backend == "yingjian" and not (self.cfg.yj_cli and self.cfg.yj_catalogue):
                self._settings()
                return
            ids = [r["id"] for r in chosen] if b["direct"] else []
            if backend == "yingjian":
                targets = chosen if b["direct"] else [r for r in rows if r["stage"] == "applied"]
                confirm = ("准备映简计划", [r["dst"] for r in targets],
                           "备份映简数据并写入本批队列。不覆盖正在使用的队列，不启动压缩。")
        elif action == "compress":
            plan = b["plan"]
            if b["backend"] == "yingjian":
                lines = list(plan["paths"])
                notes = "通过映简原位压缩，保留 .vsm-work 备份。停止监看不会取消映简。"
            else:
                lines = [f"{x['path']} · {x.get('reason') or '按计划压缩'}" for x in plan["items"]]
                notes = "本机 FFmpeg 使用 CPU 编码。通过完整解码且节省达到 10% 才原位替换，保留备份。"
            confirm = ("开始压缩", lines, notes)
        elif action == "generate":
            if not self.cfg.whisper_tool_path:
                self.subtools.click()
                return
            targets = self._missing()
            ids = [r["id"] for r in targets]
            confirm = ("生成待审字幕", [r["dst"] for r in targets],
                       "调用已配置的本地字幕工具。候选仅保存在批次目录，需要人工确认才能安装。")
        elif action == "approve":
            row = self._current()
            sub = row["subtitle"]
            ids = [row["id"]]
            cov = sub.get("coverage")
            details = f"语言 {sub.get('language', '未知')} · {sub.get('cue_count', 0)} 条"
            if isinstance(cov, (float, int)):
                details += f" · 末时间覆盖 {cov:.1%}"
            from automation._subtitle_inventory import read_track
            from automation._subtitle_formats import parse_subtitle
            try:
                path = Path(sub["path"])
                raw, identity = read_track(path)
                if identity != sub["subtitle_identity"]:
                    return self.tell("字幕已变化，请重新校验。")
                cues = parse_subtitle(raw, path.suffix).cues
                lines = [f"{c.start_ms/1000:.2f}–{c.end_ms/1000:.2f} 秒  {c.text}" for c in cues]
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                return self.tell(f"无法核对字幕，请重新校验。{exc}")
            confirm = ("安装字幕" if sub.get("candidate") else "确认已有字幕",
                       [row["dst"], sub.get("path", ""), details, sub.get("reason", ""), *lines],
                       "请核对字幕内容与时间轴。末时间覆盖不代表内容完整。保留已有文件，不覆盖。")
        elif action == "clean":
            confirm = ("移入隔离区", [f"{e['path']} · {e['reason']}" for e in b["cleanup_entries"] if e["safe"]],
                       "仅移动核验通过的副本，原位置将不再显示这些文件。隔离后可在任务中心恢复。")
        elif action == "rollback":
            confirm = ("撤回变更", [r["dst"] for r in reversed(rows) if r["stage"] != "rolled_back" and
                                    (r.get("library_undo") or r.get("compression", {}).get("operation_id"))],
                       "请先停止 Jellyfin。逆序核对并恢复本批新增字幕、压缩和入库变更，遇到其他修改将拒绝覆盖。")
        if confirm:
            label, lines, notes = confirm
            if not lines or not ScrollableListDialog.ask(self, title="确认" + label, headline=label,
                                                          lines=lines, notes=notes, ok_text=label):
                return
        if self.batch is b:
            self._launch(action, ids=ids, backend=backend)

    def _launch(self, action, *, key=None, **args):
        if self.running or busy(self):
            return False
        if action in flow.STARTS:
            key = uuid.uuid4().hex
        elif action != "load":
            key = self.batch["id"]
            args["revision"] = self.batch["rev"]
        worker = IntakeWorker(self.cfg, action, key, **args)
        self.worker = worker
        worker.log.connect(self.log.log)
        worker.result.connect(self._finished)
        self.running = True
        self.sync()
        target = self.batch["pending"]["action"] if action == "resume" else action
        title = ("续办 · " + flow.ACTIONS[target]) if action == "resume" else flow.ACTIONS[action]
        if action == "workflow":
            title = args["workflow"]["name"] or "自定义流程"
        if not start_task(self, worker, title, mutating=target in flow.WRITES):
            self.running = False
            self.sync()
            self.tell("当前有写入任务或待重连的映简批次，操作未开始。")
            return False
        if action in flow.STARTS or action == "load":
            self.log.clear()
        self.footer.show()
        self.stop.setEnabled(True)
        compress = target in ("compress", "reconnect")
        remote = compress and self.batch["backend"] == "yingjian"
        self.stop.setText("停止监看" if remote else "停止")
        self.pause.setEnabled(compress)
        self.cancel_remote.setEnabled(remote)
        self.progress.setRange(0, 0)
        self.progress.show()
        self.tell(flow.ACTIONS[action] + "…")
        return True

    def _task(self):
        if not self.running:
            return
        for e in TaskManager.instance()._active.values():
            if e["owner"] is self:
                r = e["record"]
                scan = r.get("scan", {})
                self.tell(task_summary(r) + ("  ·  " + str(r["detail"]) if r.get("detail") else ""))
                if not r.get("indeterminate"):
                    self.progress.setRange(0, 100)
                    self.progress.setValue(r["progress"])
                self.pause.setText("继续" if scan.get("paused") else "暂停")
                break

    def _pause(self):
        if self.running:
            self.worker.command("resume" if self.pause.text() == "继续" else "pause")
            self.tell("请求已发送，正在等待当前操作响应。")

    def _cancel(self):
        if self.running and ScrollableListDialog.ask(self, title="取消映简任务", headline="发送取消指令",
                lines=[self.batch["plan"]["id"]], notes="可能有部分文件已完成，取消不会还原这些文件。", ok_text="取消压缩"):
            self.worker.command("cancel")

    def _stop(self):
        if self.running:
            stop_page(self)
            self.tell("正在停止本地操作…")

    def _finished(self, outcome):
        worker = self.worker
        epoch = getattr(self, "_task_epoch", 0)

        def settle():
            if worker is not self.worker:
                return
            action = worker.action
            can_continue = (outcome.get("status") == "succeeded" and not worker._stopped
                            and epoch == getattr(self, "_task_epoch", 0))
            self.running = False
            self.stop.setEnabled(False)
            self.pause.setEnabled(False)
            self.cancel_remote.setEnabled(False)
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            if outcome.get("batch") and self.worker.action != "handoff":
                self.batch = outcome["batch"]
                with QSignalBlocker(self.search):
                    self.search.clear()
                self.body.setCurrentIndex(1)
                self.tabs.setCurrentIndex(0)
                self._render()
            self._refresh_history()
            self.sync()
            if outcome.get("error"):
                self.tell(outcome["error"])
            if can_continue and outcome.get("handoff"):
                if not self.window().open_queue("批量生成字幕", outcome["handoff"]):
                    self.tell("批量字幕页正在处理任务，请稍后再转交。")
            if outcome.get("changed"):
                if action == "approve":
                    events.subtitles_changed.emit([])
                else:
                    events.media_changed.emit([])
            if can_continue and action not in ("load", "handoff", "release_monitor"):
                self._advance_recipe(action)
        after_stopped(self, settle, finalize=True)

    def _advance_recipe(self, action):
        """Only read-only follow-ups are automatic. Leave all reviews in the UI."""
        b = self.batch
        if not b or not b.get("workflow") or b.get("inflight") or self.running:
            return
        phase = b["phase"]
        if (phase == "ready" or phase == "paired" and b["direct"]) and b["backend"] == "local":
            if phase == "ready" or any(r.get("selected") and r["eligible"] for r in b["rows"]):
                self._act("prepare")
        elif phase == "verify" and action != "verify":
            self._act("verify")
        elif (phase == "subtitles" and flow.clearance(b) and self.next_action == "preview"
              and not any(_reviewable(r) for r in b["rows"])):
            self._act("preview")
