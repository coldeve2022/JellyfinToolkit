"""Common page headings, command menus and explicit workflow controls.

Each page chooses its own primary action. The shell may dock a whole ActionBar,
but never searches a page for buttons to move out of their original context.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QMenu, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)


class PageHeader(QWidget):
    """Page identity and optional contextual actions. The description may wrap."""

    def __init__(self, title, description="", *, actions=()):
        super().__init__()
        self.setObjectName("page-header")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        row = QHBoxLayout()
        row.setSpacing(7)
        self.title = QLabel(title)
        self.title.setProperty("cssClass", "page-title")
        self.title.setWordWrap(True)
        row.addWidget(self.title, 1)
        for control in actions:
            row.addWidget(control)
        layout.addLayout(row)
        self.description = QLabel(description, self)
        self.description.setTextFormat(Qt.PlainText)
        self.description.setProperty("cssClass", "subtitle")
        self.description.setWordWrap(True)
        layout.addWidget(self.description)
        if not description:
            self.description.hide()


class ActionMenu(QPushButton):
    """Use the original controls as the single source of truth for menu commands."""

    def __init__(self, label, buttons):
        super().__init__(label + "  ▽")
        self.setAccessibleName(label)
        self.setProperty("cssClass", "action-menu")
        self._popup = QMenu(self)
        self._popup.setToolTipsVisible(True)
        self._commands = {}
        for button in buttons:
            if button is None:
                self._popup.addSeparator()
                continue
            button.setParent(self)
            button.hide()
            action = self._popup.addAction(button.text())
            self._commands[button] = action
            action.triggered.connect(button.click)
            button.toggled.connect(action.setChecked)
            button.installEventFilter(self)
        self._popup.aboutToShow.connect(self._sync_all)
        self.clicked.connect(self._open)
        self._sync_all()

    def menu(self):
        return self._popup

    def action_for(self, button):
        return self._commands[button]

    def _sync_all(self):
        for button in self._commands:
            self._sync(button)

    def _sync(self, button):
        action = self._commands[button]
        action.setText(button.text())
        action.setToolTip(button.toolTip() or button.text())
        action.setEnabled(button.isEnabled())
        action.setCheckable(button.isCheckable())
        if button.isCheckable():
            action.setChecked(button.isChecked())

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.EnabledChange, QEvent.ToolTipChange) and watched in self._commands:
            self._sync(watched)
        return False

    def _open(self):
        self._sync_all()
        size = self._popup.sizeHint()
        point = self.mapToGlobal(QPoint(self.width() - size.width(), self.height() + 4))
        area = self.screen().availableGeometry()
        if point.y() + size.height() > area.bottom():
            point.setY(self.mapToGlobal(QPoint(0, 0)).y() - size.height() - 4)
        self._popup.popup(point)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Down, Qt.Key_Return, Qt.Key_Enter):
            self._open()
            event.accept()
            return
        super().keyPressEvent(event)

    def hideEvent(self, event):
        self._popup.close()
        super().hideEvent(event)


class ActionBar(QWidget):
    """One decision row. Task controls and the progress track appear when useful."""

    def __init__(self, primary, *, secondary=(), running=(), status=None, progress=None, more=()):
        super().__init__()
        self.setObjectName("fixed-action-footer")
        self.setAttribute(Qt.WA_StyledBackground)
        self.primary = primary
        self.running = tuple(running)
        self.progress = progress
        self.status = status
        self.more = ActionMenu("更多操作", more) if more else None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(6)
        row = QHBoxLayout()
        row.setSpacing(8)
        if self.more:
            row.addWidget(self.more)
        if status is not None and not self.more:
            status.setWordWrap(True)
            status.setTextFormat(Qt.PlainText)
            row.addWidget(status, 1)
        else:
            row.addStretch(1)
        if not primary.property("cssClass"):
            primary.setProperty("cssClass", "accent")
        for control in self.running:
            control.setProperty("taskInteractive", True)
        for button in (*secondary, *self.running, primary):
            button.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
            row.addWidget(button)
        layout.addLayout(row)
        if status is not None and self.more:
            status.setWordWrap(True)
            status.setTextFormat(Qt.PlainText)
            layout.addWidget(status)
        if progress is not None:
            progress.setMinimumWidth(0)
            progress.setMaximumWidth(16777215)
            progress.setAccessibleName(primary.text() + "进度")
            layout.addWidget(progress)
            progress.valueChanged.connect(self._sync)
        for button in self.running:
            button.installEventFilter(self)
        self._sync()

    def set_leading(self, widget):
        row = self.layout().itemAt(0).layout()
        for idx in range(row.count()):
            if row.itemAt(idx).spacerItem() is not None:
                row.takeAt(idx)
                break
        row.insertWidget(0, widget, 1)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.EnabledChange:
            self._sync()
        return False

    def _sync(self):
        active = False
        for button in self.running:
            button.setVisible(button.isEnabled())
            active |= button.isEnabled()
        if self.progress is not None:
            self.progress.setVisible(active or self.progress.maximum() == 0 or self.progress.value() > 0)
