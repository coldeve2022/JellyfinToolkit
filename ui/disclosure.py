"""Inline advanced controls. Keep the draft and tab order when folding a group."""
from PySide6.QtCore import QEasingCurve, Qt, QVariantAnimation
from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget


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
        panel.setSpacing(4)
        panel.addWidget(self.toggle)
        panel.addWidget(body)
        self._reveal = QVariantAnimation(self)
        self._reveal.setEasingCurve(QEasingCurve.OutCubic)
        self._reveal.setDuration(235)
        self._reveal.valueChanged.connect(body.setMaximumHeight)
        self._reveal.finished.connect(self._settle)
        self.toggle.toggled.connect(self._change)
        self._settle()

    def _label(self):
        self.toggle.setText(("－  " if self.toggle.isChecked() else "＋  ") + self._title)

    def _change(self, expanded):
        self._reveal.stop()
        self._label()
        if not self.isVisible() or self.window().property("reduceMotion"):
            self._settle()
            return
        start = 0 if self.body.isHidden() else self.body.height()
        self.body.setMaximumHeight(start)
        self.body.show()
        target = self.body.sizeHint().height()
        if self.body.hasHeightForWidth():
            target = max(target, self.body.heightForWidth(self.width()))
        self._reveal.setStartValue(start)
        self._reveal.setEndValue(max(0, target) if expanded else 0)
        self._reveal.start()

    def _settle(self):
        self._label()
        self.body.setVisible(self.toggle.isChecked())
        self.body.setMaximumHeight(16777215)
