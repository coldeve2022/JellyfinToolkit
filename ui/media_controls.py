"""Shared media defaults. A form's unsaved fields belong to that form."""

from PySide6.QtWidgets import QComboBox, QLineEdit

from utils.tools import ENCODER_CANDIDATES as ENCODERS, HWACCEL_CANDIDATES as ACCELERATORS

__all__ = ["ENCODERS", "ACCELERATORS", "MediaDefaults", "combo_value", "set_combo_value", "fill_combo"]


def set_combo_value(combo, value):
    index = combo.findData(value)
    if index < 0 and not combo.isEditable():
        combo.addItem(value, value)
        index = combo.count() - 1
    if index < 0:
        combo.setEditText(value)
    else:
        combo.setCurrentIndex(index)
        if combo.isEditable():
            combo.setEditText(combo.itemText(index))


def combo_value(combo):
    if combo.currentText() == combo.itemText(combo.currentIndex()):
        return combo.currentData() or ""
    return combo.currentText().strip()


def fill_combo(combo, choices, value):
    combo.clear()
    combo.setEditable(True)
    combo.addItem("自动（推荐）", "")
    for name in choices:
        combo.addItem(name, name)
    set_combo_value(combo, value or "")


class MediaDefaults:
    """Only follow a changed default if the local field still shows its previous value."""

    def __init__(self, cfg, **fields):
        self.cfg = cfg
        self.fields = fields
        self.saved = {}
        self.remember()

    def remember(self, *names):
        for name in names or self.fields:
            self.saved[name] = getattr(self.cfg, name)

    def refresh(self):
        changed = set()
        for name, control in self.fields.items():
            new, old = getattr(self.cfg, name), self.saved[name]
            if old == new:
                continue
            self.saved[name] = new
            if isinstance(control, QComboBox):
                if combo_value(control) != old:
                    continue
                set_combo_value(control, new)
            elif isinstance(control, QLineEdit):
                if control.text() != old:
                    continue
                control.setText(new)
            else:
                if control.value() != old:
                    continue
                control.setValue(new)
            changed.add(name)
        return changed
