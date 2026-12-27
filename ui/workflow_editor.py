"""Named intake workflows share the active profile, not user paths or approvals."""
from __future__ import annotations

import sqlite3

from PySide6.QtCore import QEasingCurve, QPointF, QRectF, QSize, Qt, QSignalBlocker, QVariantAnimation
from PySide6.QtGui import QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel, QMessageBox, QScrollArea, QSizePolicy,
    QVBoxLayout, QWidget,
)

from automation.intake_workflow import STEPS, Templates, make_workflow
from ui.forms import Section, button, choice, message
from ui.glass import animate_value, tint
from ui.widgets import accept_url_drag, receive_url_drop


class WorkflowStep(QCheckBox):
    """Retain native checkbox focus, keyboard and accessibility; paint inside a fixed row."""
    def __init__(self, label):
        super().__init__(label)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._level = 0.0
        self._target = False
        self._fade = QVariantAnimation(self)
        self._fade.setEasingCurve(QEasingCurve.OutCubic)
        self._fade.valueChanged.connect(self._frame)

    def sizeHint(self):
        return QSize(self.fontMetrics().horizontalAdvance(self.text()) + 50,
                     max(31, self.fontMetrics().height() + 11))

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def _frame(self, level):
        self._level = float(level)
        self.update()

    def sync(self, snap=False):
        if self._target == self.isChecked() and not snap:
            return
        self._target = self.isChecked()
        if snap or not self.isVisible() or self.window().property("reduceMotion"):
            self._fade.stop()
            self._frame(self._target)
        else:
            animate_value(self._fade, self._level, float(self._target), 155)

    def hideEvent(self, event):
        self.sync(True)
        super().hideEvent(event)

    def paintEvent(self, event):
        if self.window().property("reduceMotion") and self._fade.state() == QVariantAnimation.Running:
            self.sync(True)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        row = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        hover = self.underMouse() and self.isEnabled()
        p.setPen(QPen(tint("accent", .88), 1.4) if self.hasFocus() else Qt.NoPen)
        p.setBrush(tint("accent", .10 * self._level + (.10 if self.isDown() else .05 if hover else 0)))
        p.drawRoundedRect(row, 9, 9)
        y = row.center().y()
        p.setPen(QPen(tint("accent" if self.isChecked() else "text_secondary", .82), 1.3))
        p.setBrush(tint("accent", self._level))
        p.drawRoundedRect(QRectF(10, y - 8, 16, 16), 5, 5)
        if self._level:
            checkmark = QPainterPath(QPointF(13.5, y))
            checkmark.lineTo(17.1, y + 3.3)
            checkmark.lineTo(22.8, y - 3.2)
            p.setPen(QPen(tint("selection_text", self._level), 1.9, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPath(checkmark)
        p.setPen(tint("text_primary" if self.isEnabled() else "text_secondary"))
        p.drawText(row.adjusted(35, 0, -6, 0), Qt.AlignVCenter | Qt.AlignLeft, self.text())
        if self.isChecked() and not self.isEnabled():
            p.drawText(row.adjusted(0, 0, -10, 0), Qt.AlignVCenter | Qt.AlignRight, "必需")
        p.end()


class WorkflowEditor(QWidget):
    def __init__(self, launch, pick):
        super().__init__()
        self.launch, self.store = launch, Templates()
        self.setAcceptDrops(True)
        root = QVBoxLayout(self)
        root.setContentsMargins(2, 3, 2, 3)
        root.setSpacing(6)
        toolbar = QHBoxLayout()
        self.saved = QComboBox()
        self.saved.setEditable(True)
        self.saved.setCompleter(None)
        self.saved.setInsertPolicy(QComboBox.NoInsert)
        self.saved.setAcceptDrops(False)
        self.saved.setAccessibleName("已保存的流程")
        self.saved.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.saved.setMinimumWidth(120)
        self.saved.activated.connect(self.load)
        caption = QLabel("流程模板")
        caption.setBuddy(self.saved)
        toolbar.addWidget(caption)
        toolbar.addWidget(self.saved, 1)
        self.name = self.saved.lineEdit()
        self.name.setAcceptDrops(False)
        self.name.setPlaceholderText("输入名称，或从右侧下拉列表选用模板")
        self.name.setAccessibleName("流程名称")
        self.name.setMaxLength(36)
        self.name.textChanged.connect(self._preview)
        self.save_button = button("保存模板", self.save)
        self.remove_button = button("删除…", self.remove, "只删除选中的模板，保留批次和文件")
        toolbar.addWidget(self.save_button)
        toolbar.addWidget(self.remove_button)
        root.addLayout(toolbar)
        self.default = WorkflowStep("用作侧栏拖入默认流程")
        self.default.setMaximumWidth(194)
        self.default.toggled.connect(lambda _: self.default.sync())
        self.default.setToolTip("保存后，拖到侧栏的自动化工作台就会使用这套步骤。取消勾选并保存可解除默认。")
        self.pinned = message()
        bar = QHBoxLayout()
        bar.addWidget(self.default)
        self.pinned.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.pinned.setFixedHeight(25)
        bar.addWidget(self.pinned, 1)
        root.addLayout(bar)

        scroll = QScrollArea()
        scroll.setMaximumHeight(277)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        root.addWidget(scroll, 1)
        body = QWidget()
        scroll.setWidget(body)
        columns = QHBoxLayout(body)
        columns.setContentsMargins(0, 0, 2, 0)
        columns.setSpacing(10)
        self.boxes = {}
        for title, keys in (("片源与版本", ("pair", "apply", "compress", "verify")),
                            ("字幕与收尾", ("subtitles", "generate", "cleanup"))):
            section = Section(title)
            section.content.setSpacing(5)
            columns.addWidget(section, 1)
            for key in keys:
                box = WorkflowStep(STEPS[key])
                box.setAccessibleName(STEPS[key])
                box.toggled.connect(lambda checked, k=key: self._toggle(k, checked))
                section.add(box)
                self.boxes[key] = box
            if "compress" in keys:
                self.backend = choice((("local", "本地 FFmpeg · 保留备份"),
                                       ("yingjian", "映简 · 保留备份")), "local")
                self.backend.setAccessibleName("流程压缩方式")
                self.backend.currentIndexChanged.connect(self._preview)
                section.add(self.backend)
            else:
                section.add(message("本地盘点可把缺失项送到批量生成。入库流程还可生成待审候选，确认后再安装。"))
            section.content.addStretch(1)
        self.path = QLabel()
        self.path.setTextFormat(Qt.PlainText)
        self.path.setProperty("cssClass", "section-title")
        self.path.setWordWrap(True)
        self.path.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        root.addWidget(self.path)
        self.notice = message()
        self.notice.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        root.addWidget(self.notice)
        self.drop_area = QFrame()
        self.drop_area.setProperty("cssClass", "panel-card")
        self.drop_area.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        bottom = QHBoxLayout(self.drop_area)
        bottom.setContentsMargins(15, 8, 15, 8)
        from ui.intake import InboxMark
        self.drop_mark = InboxMark()
        bottom.addWidget(self.drop_mark)
        self.drop_title = label = message("把视频或文件夹拖到这里")
        label.setProperty("cssClass", "section-title")
        bottom.addWidget(label, 1)
        self.folders = button("选文件夹…", lambda: pick(True))
        self.files = button("选择视频…", lambda: pick(False))
        self.files.setProperty("cssClass", "accent")
        for control in (self.folders, self.files):
            bottom.addWidget(control)
        root.addWidget(self.drop_area)
        self._refresh()

    def resizeEvent(self, event):
        self.drop_mark.setVisible(self.height() >= 532)
        super().resizeEvent(event)

    def _refresh(self, select=None):
        try:
            pinned = self.store.get()
            names = self.store.list()
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.notice.setText(f"读取模板失败，请核对资料库。{exc}")
            self.files.setEnabled(False)
            self.folders.setEnabled(False)
            return
        self.pinned_name = pinned["name"] if pinned else ""
        title = self.pinned_name or "新片配对"
        self.pinned.setText("侧栏默认 · " + (title[:17] + "…" if len(title) > 18 else title))
        self.pinned.setToolTip(title)
        self.pinned.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        with QSignalBlocker(self.saved):
            self.saved.clear()
            self.saved.addItem("＋ 新建流程", "")
            for name in names:
                self.saved.addItem(name, name)
            key = self.pinned_name if select is None else select
            self.saved.setCurrentIndex(max(0, self.saved.findData(key)))
        self.load(self.saved.currentIndex())

    def load(self, index):
        name = self.saved.itemData(index)
        self.remove_button.setEnabled(bool(name))
        try:
            recipe = self.store.get(name) if name else {"name": "", "steps": [], "backend": "local"}
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.notice.setText(f"读取模板失败 · {exc}")
            self.files.setEnabled(False)
            self.folders.setEnabled(False)
            return
        for key, box in self.boxes.items():
            with QSignalBlocker(box):
                box.setChecked(key in recipe["steps"])
        self.name.setText(recipe["name"])
        self.backend.setCurrentIndex(self.backend.findData(recipe["backend"]))
        self.default.setChecked(not name or name == self.pinned_name)
        self._preview()

    def _toggle(self, key, checked):
        def set_step(k, value):
            with QSignalBlocker(self.boxes[k]):
                self.boxes[k].setChecked(value)
        if checked:
            if key == "apply":
                set_step("pair", True)
            if key in ("apply", "compress", "subtitles"):
                set_step("verify", True)
        else:
            if key == "pair":
                set_step("apply", False)
            if key in ("pair", "apply", "subtitles"):
                set_step("generate", False)
            if key in ("pair", "apply", "compress", "subtitles"):
                set_step("cleanup", False)
        self._preview()

    def current(self):
        return make_workflow([k for k, box in self.boxes.items() if box.isChecked()],
                             name=self.name.text(), backend=self.backend.currentData())

    def _preview(self, *_):
        chosen = {key for key, box in self.boxes.items() if box.isChecked()}
        self.backend.setEnabled("compress" in chosen)
        self.boxes["verify"].setEnabled(not chosen.intersection({"apply", "compress", "subtitles"}))
        self.boxes["generate"].setEnabled({"apply", "subtitles"} <= chosen)
        self.boxes["cleanup"].setEnabled({"apply", "compress", "subtitles"} <= chosen)
        for box in self.boxes.values():
            box.sync()
        self.boxes["verify"].setToolTip("入库、压缩或字幕盘点需要校验文件。")
        self.boxes["generate"].setToolTip("先选入库打标和字幕盘点。")
        self.boxes["cleanup"].setToolTip("先选入库打标、压缩和字幕盘点。仅预览可隔离的副本。")
        valid = True
        try:
            self.current()
            hint = ("先配对，确认后入库。压缩、生成、安装和隔离各自需要确认。" if "apply" in chosen else
                    "会先预检压缩计划，确认后开始。保留原件备份。" if "compress" in chosen else
                    "只读检查，完成后查看清单或导出报告。")
        except ValueError as exc:
            hint, valid = str(exc), False
        self.notice.setText(hint)
        self.path.setText("  →  ".join(v for k, v in STEPS.items() if k in chosen) or "勾选本次要做的步骤")
        self.save_button.setEnabled(valid and bool(self.name.text().strip()))
        selected = self.saved.currentData()
        self.remove_button.setEnabled(bool(selected) and self.name.text().strip() == selected)
        self.save_button.setText("另存模板" if selected and self.name.text().strip() != selected else "保存模板")
        self.files.setEnabled(valid)
        self.folders.setEnabled(valid)

    def save(self):
        try:
            recipe = self.current()
            name = recipe["name"]
            exists = name in self.store.list()
            if exists and QMessageBox.question(
                    self, "更新模板", f"更新「{name}」？已创建的批次继续使用原来的步骤。",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            self.store.save(recipe, replace=exists, default=self.default.isChecked())
            self._refresh(name)
            self.notice.setText("模板已保存。" + ("下次可直接拖到侧栏「自动化工作台」。"
                                                   if self.pinned_name == name else "随时可从模板列表选用。"))
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.notice.setText(f"保存失败 · {exc}")

    def remove(self):
        name = self.saved.currentData()
        if name and QMessageBox.question(self, "删除流程模板", f"删除「{name}」？保留所有批次和备份。",
                                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            try:
                self.store.delete(name)
                self._refresh()
            except (ValueError, OSError, sqlite3.Error) as exc:
                self.notice.setText(f"删除失败 · {exc}")

    def dragEnterEvent(self, event):
        if self.files.isEnabled():
            accept_url_drag(self, event)
            if event.isAccepted():
                self.drop_title.setText("松开后按当前流程检查")
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self.drop_title.setText("把视频或文件夹拖到这里")
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self.drop_title.setText("把视频或文件夹拖到这里")
        if self.files.isEnabled():
            receive_url_drop(self, event, self.launch)
        else:
            event.ignore()
