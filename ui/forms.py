"""Small native form rows. A field keeps its label, units and related tools together."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSizePolicy, QSpinBox, QVBoxLayout, QWidget,
)


def button(title, callback, hint=""):
    control = QPushButton(title)
    control.setToolTip(hint)
    control.clicked.connect(callback)
    return control


def check(title, selected=False):
    control = QCheckBox(title)
    control.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
    control.setChecked(bool(selected))
    return control


def message(text=""):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setTextFormat(Qt.PlainText)
    label.setProperty("cssClass", "subtitle")
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


def choice(options, current):
    box = QComboBox()
    for name, label, *tips in options:
        box.addItem(label, name)
        if tips:
            box.setItemData(box.count() - 1, tips[0], Qt.ToolTipRole)
    box.setCurrentIndex(max(0, box.findData(current)))
    return box


def number(value, low, high, unit="", *, step=1):
    box = QDoubleSpinBox() if isinstance(step, float) else QSpinBox()
    box.setRange(low, high)
    box.setSingleStep(step)
    box.setSuffix(unit)
    box.setValue(value)
    box.setMinimumWidth(106)
    return box


class FieldRow(QWidget):
    """Do not detach a label from its editor when a section collapses."""

    def __init__(self, caption, control, *actions):
        super().__init__()
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(7)
        label = QLabel(caption)
        label.setBuddy(control)
        label.setWordWrap(True)
        label.setFixedWidth(122)
        control.setAccessibleName(caption)
        row.addWidget(label)
        fill = isinstance(control, (QLineEdit, QComboBox))
        if fill:
            control.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        row.addWidget(control, 1 if fill else 0)
        for action in actions:
            row.addWidget(action)
        if not fill:
            row.addStretch(1)


class Section(QFrame):
    def __init__(self, title, description=""):
        super().__init__()
        self.setProperty("cssClass", "panel-card")
        self.setAccessibleName(title)
        self.content = QVBoxLayout(self)
        self.content.setContentsMargins(16, 12, 16, 14)
        self.content.setSpacing(9)
        label = QLabel(title)
        label.setProperty("cssClass", "section-title")
        self.add(label)
        if description:
            self.add(message(description))

    def add(self, component):
        self.content.addWidget(component)
        return component

    def field(self, caption, control, *actions):
        return self.add(FieldRow(caption, control, *actions))

    def actions(self, *controls):
        group = QHBoxLayout()
        for control in controls:
            group.addWidget(control)
        group.addStretch(1)
        self.content.addLayout(group)
