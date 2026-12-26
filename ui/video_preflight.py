"""Coalesce queue changes; never race a manual action or revive a closed page."""
from PySide6.QtCore import QTimer

from ui.services import busy


def preview_timer(owner, callback):
    timer = QTimer(owner)
    timer.setSingleShot(True)
    timer.setInterval(350)

    def run():
        if owner.isVisible() and not getattr(owner.window(), "_closing", False) and not busy(owner):
            callback()

    timer.timeout.connect(run)
    return timer
