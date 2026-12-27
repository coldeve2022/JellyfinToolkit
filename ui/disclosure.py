"""Inline advanced controls. Keep the draft and tab order when folding a group."""
from PySide6.QtCore import QEasingCurve, Qt, QVariantAnimation
from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget
from ui.glass import animate_value


class Disclosure(QWidget):
    def __init__(self, title, body, *, expanded=False):
        super().__init__()
        self.body = body
        self.toggle = QPushButton()
        self.toggle.setProperty("cssClass", "disclosure")
        self.toggle.setCheckable(True)
        self.toggle.setChecked(expanded)
        self.toggle.setAccessibleName(title)
        self.toggle.setCursor(Qt.PointingHandCursor)
        self._title = title
        panel = QVBoxLayout(self)
        panel.setContentsMargins(0, 0, 0, 0)
        panel.setSpacing(0)
        panel.addWidget(self.toggle)
        # Only resize the viewport. Laying out the form at every intermediate
        # height collapses editors and moves their labels across one another.
        self._clip = QWidget()
        content = QVBoxLayout(self._clip)
        content.setContentsMargins(0, 4, 0, 0)
        content.addWidget(body)
        panel.addWidget(self._clip)
        self._reveal = QVariantAnimation(self)
        self._reveal.setEasingCurve(QEasingCurve.OutCubic)
        self._reveal.valueChanged.connect(self._clip.setMaximumHeight)
        self._reveal.finished.connect(self._settle)
        self.toggle.toggled.connect(self._change)
        self._settle()

    def _label(self):
        self.toggle.setText(("－  " if self.toggle.isChecked() else "＋  ") + self._title)

    def expanded_height(self):
        """Target height for scrolling, even when the body is still clipped."""
        if self._reveal.state() == QVariantAnimation.Running:
            return self.toggle.sizeHint().height() + self._reveal.endValue()
        return self.sizeHint().height()

    def _change(self, expanded):
        self._reveal.stop()
        self._label()
        if not self.isVisible() or self.window().property("reduceMotion"):
            self._settle()
            return
        start = 0 if self._clip.isHidden() else self._clip.height()
        self._clip.setMaximumHeight(start)
        self.body.show()
        self._clip.show()
        height = self.body.heightForWidth(self.width()) if self.body.hasHeightForWidth() else -1
        if height < 0:
            height = self.body.sizeHint().height()
        height = max(self.body.minimumHeight(), min(height, self.body.maximumHeight()))
        self._clip.layout().setEnabled(False)
        self.body.setGeometry(0, 4, self.width(), height)
        target = height + 4 if expanded else 0
        if start == target:
            self._settle()
            return
        duration = max(85, min(235, 235 * abs(target - start) // (height + 4)))
        animate_value(self._reveal, start, target, duration)

    def finish_motion(self):
        if self._reveal.state() == QVariantAnimation.Running:
            self._settle()

    def hideEvent(self, event):
        self.finish_motion()
        super().hideEvent(event)

    def _settle(self):
        self._reveal.stop()
        self._label()
        self._clip.setVisible(self.toggle.isChecked())
        self.body.setVisible(self.toggle.isChecked())
        self._clip.layout().setEnabled(True)
        self._clip.setMaximumHeight(16777215)
        self._clip.layout().activate()
