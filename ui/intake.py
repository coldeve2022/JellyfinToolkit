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

from automation import intake as flow
from ui.forms import button, message
from ui.glass import GlassTabWidget, tint
from ui.services import TaskManager, after_stopped, busy, events, start_task, stop_page
from ui.widgets import LogPanel, ScrollableListDialog
from ui.workflow import ActionBar, ActionMenu
from utils.task_progress import task_summary
from workers.intake import IntakeWorker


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

    def set_stage(self, phase, direct=False):
        labels = ("选片", "压缩", "结果") if direct else ("配对", "入库", "压缩", "校验", "字幕", "收尾")
        step = ({"paired": 0, "planned": 1, "monitor": 1}.get(phase, 2) if direct else
                {"paired": 0, "apply": 1, "ready": 2, "planned": 2, "monitor": 2, "verify": 3,
                 "subtitles": 4}.get(phase, 5))
        if self._labels == labels and step == self._step:
            return
        self._anim.stop()
        snap = self._labels != labels or self.window().property("reduceMotion") or not self.isVisible()
        self._labels, self._step = labels, step
        self.setAccessibleName(f"当前步骤 {step + 1} / {len(labels)}，{labels[step]}")
        if snap:
            self._move(float(step))
        else:
            self._anim.setStartValue(self._x)
            self._anim.setEndValue(float(step))
            self._anim.start()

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
        self.headers = (("文件", "安全检查", "处理依据") if cleaning else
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
        if self.cleaning:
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
        self.new = button("新建", self.reset)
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
        title = QLabel("拖入下载好的视频或文件夹")
        title.setProperty("cssClass", "page-title")
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)
        self.explanation = message()
        self.explanation.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.explanation)
        pick = QHBoxLayout()
        pick.addStretch()
        self.folder_button = button("选择文件夹…", lambda: self._pick(True))
        self.folder_button.setProperty("cssClass", "accent")
        self.files_button = button("选择视频…", lambda: self._pick(False))
        pick.addWidget(self.folder_button)
        pick.addWidget(self.files_button)
        pick.addStretch()
        layout.addLayout(pick)
        from ui.forms import check
        self.direct = check("只压缩这些文件，保留原件备份")
        self.direct.toggled.connect(self.sync)
        layout.addWidget(self.direct, 0, Qt.AlignCenter)
        layout.addStretch(2)
        self.body.addWidget(landing)
        panel = QWidget()
        inner = QVBoxLayout(panel)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(5)
        tools = QHBoxLayout()
        self.count = message()
        tools.addWidget(self.count, 1)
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
        if (not self.running and urls and all(u.isLocalFile() for u in urls)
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

    def _pick(self, folder):
        if folder:
            name = QFileDialog.getExistingDirectory(self, "选择本次新片目录，仅做只读扫描")
            paths = [name] if name else []
        else:
            paths, _ = QFileDialog.getOpenFileNames(self, "选择视频，仅检查输入", "", "视频 (" +
                " ".join("*." + e.lstrip(".") for e in self.cfg.video_extensions) + ")")
        if paths:
            self.receive(paths)

    def receive(self, paths):
        if self.running or not paths:
            return False
        mode = "direct" if self.direct.isChecked() else "scan"
        return self._launch(mode, inputs=list(dict.fromkeys(map(str, paths))))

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

    def reset(self):
        if self.running:
            return
        self.batch = None
        self.search.clear()
        self.log.clear()
        self.direct.setChecked(False)
        self.body.setCurrentIndex(0)
        self.sync()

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
        widths = (210, 98) if cleaning else (164, 110, 140) if paired else (170, 103, 105, 106)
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
                                     and sub.get("can_review") and not self.running))
        if not row:
            self.detail.setPlainText("没有符合筛选条件的文件。")
        elif self.model.cleaning:
            self.detail.setPlainText(f"{row['path']}    {size(row.get('size'))}\n{row['reason']}")
        else:
            fields = [flow.describe(row)]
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
        direct = b["direct"] if b else self.direct.isChecked()
        self.strip.set_stage(phase or "paired", direct)
        self.new.setVisible(bool(b) and not self.running)
        self.open_dir.setEnabled(bool(b))
        self.export.setEnabled(bool(b))
        self.undo.setEnabled(bool(b and phase not in ("monitor", "paired", "rolled_back") and
                                  not b.get("inflight")
                                  and any(r.get("library_undo") or r.get("compression", {}).get("operation_id")
                                          for r in b["rows"])))
        self.heading.setText(("单独压缩" if direct else "新片入库") +
                             ("  ·  " + flow.PHASES[phase] if b else "  ·  选择来源"))
        self.footer.setVisible(bool(b) or self.running)
        self.primary.setVisible(not self.running)
        self.alt.hide()
        self.keep.hide()
        if self.running:
            if self.worker.action == "apply":
                self.strip.set_stage("apply")
            return
        self.progress.hide()
        if not b:
            self.explanation.setText(
                "只处理选中的 MP4 和 MKV，不改媒体库或标签。先看压缩计划，确认后才执行。" if direct else
                "先检查同编号旧版和已入库的新片。核对后再替换或打标，原片会保留备份。")
            self.tell("本地压缩使用 FFmpeg，无需映简。" if direct else
                      "首次使用请在「连接」指定本地 Jellyfin 数据库，再选择媒体库范围。"
                      if not self.cfg.jellyfin_db_path or self.cfg.library_source == "api" else
                      "选择输入只会读取文件和库记录。上次未完成的工作可从「继续之前的批次」打开。")
            if flow.monitor_owner():
                self.tell("映简仍有任务未核对。请从上方批次列表打开「重连映简」，确认状态。")
            return
        rows = b["rows"]
        eligible = [r for r in rows if r.get("eligible")]
        chosen = [r for r in eligible if r.get("selected")]
        shown = [rows[i] for i in self.model.visible if i < len(rows) and rows[i].get("eligible")]
        self.select_all.setVisible(phase == "paired" and bool(shown))
        self.select_all.setText("取消可见勾选" if shown and all(r["selected"] for r in shown) else "勾选可见项")
        self.backend.setVisible(phase == "ready" or phase == "paired" and direct)
        yj = self.backend.currentData() == "yingjian"
        self.keep.setVisible(phase in ("subtitles", "verify", "attention", "cleanup"))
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

        if phase == "paired":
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
        elif phase == "verify":
            main("重新校验" if any(r.get("verification") for r in rows) else "校验并查字幕", "verify")
            hint = "请等待 Jellyfin 重扫成片，再核对文件、条目 ID、播放记录和字幕。未通过项保留备份。"
        elif phase == "subtitles":
            n = len(self._missing())
            reviews = [r for r in rows if r.get("subtitle", {}).get("can_review")]
            if n:
                main(f"生成 {n} 份待审字幕…", "generate")
            elif reviews:
                if self._current().get("subtitle", {}).get("can_review"):
                    self.approve.hide()
                    main("审阅字幕…", "approve")
                else:
                    main("定位待审字幕", "locate")
            elif flow.clearance(b):
                main("查看清理计划", "preview")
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
            main(f"隔离 {len(safe)} 项…", "clean")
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
            self.alt.hide()
            hint = "上次操作中断，未自动重试。请核对批次目录和备份。"
        self.tell(hint)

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
            return self._launch("direct" if b["direct"] else "scan", inputs=b["inputs"])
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
            index = next(i for i, r in enumerate(rows) if r.get("subtitle", {}).get("can_review"))
            self.table.selectRow(index)
            return
        chosen = [r for r in rows if r.get("selected") and r["eligible"]]
        backend = self.backend.currentData()
        ids, confirm = [], None
        if action == "apply":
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
        if action in ("scan", "direct"):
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
        if not start_task(self, worker, flow.ACTIONS[action], mutating=action in flow.WRITES):
            self.running = False
            self.sync()
            self.tell("当前有写入任务或待重连的映简批次，操作未开始。")
            return False
        if action in ("scan", "direct", "load"):
            self.log.clear()
        self.footer.show()
        self.stop.setEnabled(True)
        compress = action in ("compress", "reconnect")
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
        def settle():
            self.running = False
            self.stop.setEnabled(False)
            self.pause.setEnabled(False)
            self.cancel_remote.setEnabled(False)
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            if outcome.get("batch"):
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
            if outcome.get("changed"):
                if self.worker.action == "approve":
                    events.subtitles_changed.emit([])
                else:
                    events.media_changed.emit([])
        after_stopped(self, settle)
