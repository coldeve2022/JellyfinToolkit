"""Keyboard-searchable navigation. Only the small active control animates."""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QPointF, QRectF, Qt, QVariantAnimation, Signal, QTimer
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import QLineEdit, QPushButton, QSizePolicy, QStackedWidget, QWidget

from ui import theme
from ui.glass import _Spring, animate_value, tint as _tint


# Simple 24-unit line icons, drawn at device resolution without SVG plugins/fonts.
_STROKES = {
    "home": [(3, 11, 12, 3, 21, 11), (5, 10, 5, 21, 10, 21, 10, 15, 14, 15, 14, 21, 19, 21, 19, 10)],
    "chart": [(4, 3, 4, 20, 21, 20), (9, 15, 9, 11), (14, 15, 14, 5), (19, 15, 19, 8)],
    "tag": [(3, 4, 12, 4, 21, 13, 13, 21, 3, 11, 3, 4), (8, 8, 8.5, 8)],
    "bin": [(3, 6, 21, 6), (9, 3, 15, 3), (6, 6, 7, 21, 17, 21, 18, 6),
            (10, 10, 10, 16), (14, 10, 14, 16)],
    "copies": [(7, 16, 4, 16, 4, 3, 16, 3, 16, 6)],
    "search": [(16, 16, 21, 21)],
    "sub": [(6, 12, 8, 12), (12, 12, 18, 12), (6, 16, 17, 16)],
    "wave": [(4, 10, 4, 14), (8, 6, 8, 18), (12, 2, 12, 22), (16, 7, 16, 17), (20, 10, 20, 14)],
    "layers": [(2, 8, 12, 3, 22, 8, 12, 13, 2, 8), (2, 12, 12, 17, 22, 12), (2, 16, 12, 21, 22, 16)],
    "spark": [(10, 4, 12, 11, 19, 13, 12, 15, 10, 22, 8, 15, 1, 13, 8, 11, 10, 4),
              (18, 2, 18, 8), (15, 5, 21, 5)],
    "play": [(10, 8, 16, 12, 10, 16, 10, 8)],
    "file": [(5, 2, 14, 2, 19, 7, 19, 22, 5, 22, 5, 2), (14, 3, 14, 8, 19, 8),
             (9, 12, 15, 12), (9, 16, 13, 16)],
    "merge": [(4, 21, 4, 17, 12, 10, 12, 3), (20, 21, 20, 17, 12, 10), (8, 7, 12, 3, 16, 7)],
    "flow": [(14, 2, 4, 14, 11, 14, 10, 22, 20, 10, 13, 10, 14, 2)],
    "settings": [(3, 7, 6, 7), (12, 7, 21, 7), (3, 17, 12, 17), (18, 17, 21, 17)],
    "tasks": [(4, 6, 6, 8, 9, 4), (13, 6, 21, 6), (4, 16, 6, 18, 9, 14), (13, 16, 21, 16)],
}


def _draw_icon(p, icon):
    for coords in _STROKES.get(icon, ()):
        for i in range(0, len(coords) - 2, 2):
            p.drawLine(QPointF(*coords[i:i + 2]), QPointF(*coords[i + 2:i + 4]))
    if icon == "user":
        p.drawEllipse(QRectF(8, 3, 8, 8))
        p.drawArc(QRectF(4, 14, 16, 14), 0, 180 * 16)
    elif icon == "copies":
        p.drawRoundedRect(QRectF(8, 8, 12, 13), 2, 2)
    elif icon == "grid":
        for x in (3, 14):
            for y in (3, 14):
                p.drawRoundedRect(QRectF(x, y, 7, 7), 1, 1)
    elif icon == "search":
        p.drawEllipse(QRectF(3, 3, 15, 15))
    elif icon == "sub":
        p.drawRoundedRect(QRectF(2, 5, 20, 15), 3, 3)
    elif icon == "play":
        p.drawEllipse(QRectF(2, 2, 20, 20))
    elif icon == "settings":
        for x, y in ((6, 4), (12, 14)):
            p.drawEllipse(QRectF(x, y, 6, 6))
    elif icon == "db":
        p.drawEllipse(QRectF(4, 3, 16, 6))
        for y in (9, 15):
            p.drawArc(QRectF(4, y, 16, 6), 180 * 16, 180 * 16)
        for x in (4, 20):
            p.drawLine(x, 6, x, 18)


class NavigationSearch(QLineEdit):
    step = Signal(int)

    def keyPressEvent(self, event):
        if self.text().strip() and event.key() in (Qt.Key_Down, Qt.Key_Up) and not event.modifiers():
            self.step.emit(1 if event.key() == Qt.Key_Down else -1)
            event.accept()
            return
        super().keyPressEvent(event)


class NavigationRail(QWidget):
    """Single lens for the scrolling list. Retarget without restarting at the old button."""

    def __init__(self):
        super().__init__()
        self.selected = None
        self.suggestion = None
        # 37 px rows, up to 11 px of stretch plus anti-aliasing. Restrict
        # repaints to the swept band instead of waking every sidebar button.
        self._spring = _Spring(self, vertical_margin=32)

    def suggest(self, button):
        if self.suggestion is not None:
            self.suggestion.setProperty("suggested", False)
            self.suggestion.update()
        self.suggestion = button
        if button is not None:
            button.setProperty("suggested", True)
            button.update()

    def select(self, button, *, snap=False):
        old, self.selected = self.selected, button
        if not button or button.isHidden():
            self._spring.stop()
            self.update()
            return
        center = QRectF(button.geometry()).center().y()
        snap = snap or old is None or not self.isVisible() or self.window().property("reduceMotion")
        self._spring.move_to(center, snap)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.select(self.selected, snap=True)

    def hideEvent(self, event):
        self._spring.settle()
        super().hideEvent(event)

    def paintEvent(self, event):
        button = self.selected
        if not button or button.isHidden():
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(button.geometry()).adjusted(2, 1, -2, -1)
        stretch = min(11., self._spring.stretch)
        if self._spring.state() == self._spring.State.Running:
            rect.moveCenter(QPointF(rect.center().x(), self._spring.x))
        rect.adjust(stretch * .35, -stretch, -stretch * .35, stretch)
        light = theme.get_theme_name() == "light"
        glass = QLinearGradient(rect.topLeft(), rect.bottomRight())
        glass.setColorAt(0, _tint("lens", .25))
        glass.setColorAt(.5, _tint("glass_edge", .64))
        glass.setColorAt(1, _tint("iris", .24))
        rim = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        rim.setColorAt(0, QColor(255, 255, 255, 235 if light else 140))
        rim.setColorAt(.45, _tint("lens", .3))
        rim.setColorAt(1, _tint("iris", .58))
        p.setPen(QPen(rim, 1.25))
        p.setBrush(glass)
        p.drawRoundedRect(rect, 16, 16)
        p.end()


class RailToggle(QPushButton):
    def __init__(self):
        super().__init__()
        self.setObjectName("rail-toggle")
        self.setCheckable(True)
        self.setFixedSize(32, 32)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName("收起或展开导航")
        self.setToolTip("收起或展开导航    Ctrl+B")

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(_tint("accent" if self.hasFocus() else "border", .95), 1.2))
        p.setBrush(_tint("lens", .23) if self.underMouse() else _tint("bg_card", .5))
        p.drawRoundedRect(QRectF(1, 1, 30, 30), 10, 10)
        p.setPen(QPen(_tint("text_primary", .84), 1.5))
        p.drawRoundedRect(QRectF(7.5, 9, 17, 14), 3, 3)
        p.drawLine(13, 9, 13, 23)
        p.setPen(QPen(_tint("accent", .95), 1.5))
        x = 20 if self.isChecked() else 17
        tip = 17 if self.isChecked() else 20
        p.drawLine(tip, 13, x, 16)
        p.drawLine(x, 16, tip, 19)
        p.end()


class PageStack(QStackedWidget):
    """Qt owns page geometry and focus. Animate only the selecting control.

    In particular, moving a page after QStackedLayout has placed it fights
    subsequent layout requests from scroll areas, footers and lazy children.
    """


class SidebarButton(QPushButton):
    """A native focusable button with interruptible, bounded glass highlights."""

    files_dropped = Signal(list)

    def __init__(self, icon_text: str, label: str, parent=None):
        super().__init__(label, parent)
        self.icon_key = icon_text
        self.setAccessibleName(label)
        self.setCheckable(True)
        self.setFixedHeight(37)
        self.setMinimumWidth(34)
        self.setToolTip(label)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._mix = 0.0
        self._animation = QVariantAnimation(self)
        self._animation.setEasingCurve(QEasingCurve.OutCubic)
        self._animation.valueChanged.connect(self._frame)
        self._spot = 34.0
        self._activity = False
        self._activity_level = 0.0
        self._activity_animation = None
        self.setMouseTracking(True)
        self._drop_hover = False

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        self._drop_hover = bool(self.acceptDrops() and urls and all(url.isLocalFile() for url in urls)
                                and event.possibleActions() & Qt.CopyAction)
        if self._drop_hover:
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()
        self.update()

    def dragLeaveEvent(self, event):
        self._drop_hover = False
        self.update()
        event.accept()

    def dropEvent(self, event):
        self.dragEnterEvent(event)
        if not self._drop_hover:
            return
        self._drop_hover = False
        self.update()
        paths = [url.toLocalFile() for url in event.mimeData().urls()]
        # Finish the OS drag before resolving a lazy page or enumerating a directory.
        QTimer.singleShot(0, self, lambda: self.files_dropped.emit(paths))

    def _frame(self, value):
        self._mix = value
        self.update()

    def set_active(self, active: bool) -> None:
        self.setChecked(active)
        self._animate()

    def _animate(self):
        target = 1.0 if self.isChecked() else (0.45 if self.underMouse() else 0.0)
        if (self._animation.state() == self._animation.State.Running
                and self._animation.endValue() == target and not self.window().property("reduceMotion")):
            return
        self._animation.stop()
        if not self.isVisible() or self.window().property("reduceMotion") or self._mix == target:
            self._frame(target)
            return
        animate_value(self._animation, self._mix, target, 195 if self.isChecked() else 140)

    def _activity_frame(self, level):
        self._activity_level = level
        self.update(self.width() - 24, 0, 24, self.height())

    def set_activity(self, active):
        """Make running work visible on the compact rail, even without text."""
        if self._activity == active:
            return
        self._activity = active
        if self.window().property("reduceMotion") or not self.isVisible():
            self.finish_activity()
            return
        if self._activity_animation is None:
            self._activity_animation = QVariantAnimation(self)
            self._activity_animation.setEasingCurve(QEasingCurve.OutCubic)
            self._activity_animation.valueChanged.connect(self._activity_frame)
        animate_value(self._activity_animation, self._activity_level, float(active), 190)

    def finish_activity(self):
        if self._activity_animation is not None:
            self._activity_animation.stop()
        self._activity_frame(float(self._activity))

    def hideEvent(self, event):
        self._animation.stop()
        self._mix = float(self.isChecked())
        if self._activity_animation is not None:
            self.finish_activity()
        super().hideEvent(event)

    def enterEvent(self, event):
        super().enterEvent(event)
        self._animate()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._animate()

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        if not self.window().property("reduceMotion"):
            self._spot = event.position().x()
            self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        k = self._mix
        inset = 2 if self.isDown() else 0
        rect = QRectF(self.rect()).adjusted(1 + inset, 1 + inset, -1 - inset, -1 - inset)
        radius = 10 + 6 * k
        if self.isChecked() and isinstance(self.parentWidget(), NavigationRail):
            k = .48 if self.underMouse() else 0
        if k:
            glass = QLinearGradient(rect.topLeft(), rect.bottomRight())
            glass.setColorAt(0, _tint("lens", .23 * k))
            glass.setColorAt(.55, _tint("lens", .08 * k))
            glass.setColorAt(1, _tint("iris", .21 * k))
            p.setBrush(glass)
            p.setPen(QPen(_tint("lens", .34 * k), 1))
            p.drawRoundedRect(rect, radius, radius)
            x = self._spot if self.underMouse() else rect.width() * (1 - .85 * k)
            shine = QRadialGradient(QPointF(x, 0), 62)
            shine.setColorAt(0, _tint("glass_edge" if theme.get_theme_name() == "light" else "lens", .36 * k))
            shine.setColorAt(1, _tint("lens", 0))
            p.setBrush(shine)
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(rect, radius, radius)
        if self.hasFocus() or self.property("suggested") or self._drop_hover:
            p.setPen(QPen(QColor(theme.color("accent")), 1.7))
            p.setBrush(_tint("lens", .25) if self._drop_hover else Qt.NoBrush)
            p.drawRoundedRect(rect, radius, radius)
        p.save()
        # Follow the actual rail width through reversals. A binary switch at
        # 80 px used to send the icon 18 px sideways in a single frame.
        compact = min(1., max(0., (76 - self.width()) / 24)) ** 2
        origin = 12 + ((self.width() - 18) / 2 - 12) * compact
        p.translate(origin, (self.height() - 18) / 2)
        p.scale(.75, .75)
        pen = QPen(QColor(theme.color("accent" if self.isChecked() else "text_secondary")), 2)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        _draw_icon(p, self.icon_key)
        p.restore()
        if self._activity_level:
            level = self._activity_level
            point = QPointF(self.width() - 13 + 4 * compact, self.height() / 2 - 9 * compact)
            p.setPen(Qt.NoPen)
            p.setBrush(_tint("success", .18 * level))
            radius = 5 + 2 * level
            p.drawEllipse(point, radius, radius)
            p.setBrush(_tint("success", level))
            p.drawEllipse(point, 3.6 * level, 3.6 * level)
        if self.width() < 68:
            p.end()
            return
        p.setOpacity(min(1., (self.width() - 68) / 64))
        font = self.font()
        font.setBold(self.isChecked())
        p.setFont(font)
        p.setPen(QColor(theme.color("text_primary")))
        bounds = self.rect().adjusted(41, 0, -24 if self._activity_level else -6, 0)
        p.drawText(bounds, Qt.AlignVCenter | Qt.AlignLeft,
                   p.fontMetrics().elidedText(self.text(), Qt.ElideRight, bounds.width()))
        p.end()
