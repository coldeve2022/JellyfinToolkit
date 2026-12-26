"""Small native glass surfaces. Keep the data layer opaque and paint no idle frames."""

from __future__ import annotations

import math
from PySide6.QtCore import (
    QAbstractAnimation, QEvent, QObject, QPointF, QRectF, Qt, QVariantAnimation, QEasingCurve,
)
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import QPushButton, QTabBar, QTabWidget, QWidget
from ui import theme


def tint(token, opacity=1.0):
    color = QColor(theme.color(token))
    color.setAlphaF(opacity)
    return color


class Workspace(QWidget):
    """Ambient colour behind the floating rail, active controls and panels."""

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(event.rect(), tint("bg_dark"))
        opacity = .105 if theme.get_theme_name() == "light" else .085
        for u, v, token in ((.03, .06, "lens"), (.86, -.1, "iris"), (.68, 1.16, "lens")):
            gradient = QRadialGradient(self.width() * u, self.height() * v, self.width() * .54)
            gradient.setColorAt(0, tint(token, opacity))
            gradient.setColorAt(1, tint(token, 0))
            p.fillRect(event.rect(), gradient)
        p.end()


class _Spring(QAbstractAnimation):
    """A critically damped highlight. Reversing direction never overshoots."""

    def __init__(self, owner):
        super().__init__(owner)
        self.x = self.velocity = self.target = 0.0
        self._start = self._speed = 0.0

    def duration(self):
        return 310

    def settle(self):
        self.stop()
        self.x, self.velocity = self.target, 0.0
        self.parent().update()

    def move_to(self, target, snap):
        if not snap and target == self.target and self.state() == self.State.Running:
            return
        self.target = target
        distance = target - self.x
        if snap or abs(distance) < .25:
            self.settle()
            return
        self.stop()
        self._start = self.x
        # Retain velocity only while moving toward the new destination.
        self._speed = distance * max(0.0, min(28.0, self.velocity / distance))
        self.start()

    def updateCurrentTime(self, ms):
        t = ms / 1000.0
        a = self._start - self.target
        b = self._speed + 28 * a
        decay = math.exp(-28 * t)
        self.x = self.target + (a + b * t) * decay
        self.velocity = (self._speed - 28 * b * t) * decay
        if ms >= self.duration():
            self.x, self.velocity = self.target, 0.0
        self.parent().update()


class GlassTabs(QTabBar):
    """A single stretchable lens over native tabs. Qt keeps keyboard and hit testing."""

    def __init__(self):
        super().__init__()
        self.setObjectName("glass-tabs")
        self._spring = _Spring(self)
        self.setMouseTracking(True)
        self.setExpanding(True)
        self.setFixedHeight(42)
        self._pointer = QPointF(-1, -1)
        self.currentChanged.connect(self._retarget)

    def _retarget(self, index, snap=False):
        if index >= 0:
            center = QRectF(self.tabRect(index)).center().x()
            self._spring.move_to(center, snap or not self.isVisible()
                                 or self.window().property("reduceMotion"))
        else:
            self._spring.settle()

    def tabSizeHint(self, index):
        size = super().tabSizeHint(index)
        size.setHeight(42)
        return size

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._retarget(self.currentIndex(), True)

    def showEvent(self, event):
        super().showEvent(event)
        self._retarget(self.currentIndex(), True)

    def hideEvent(self, event):
        self._spring.settle()
        super().hideEvent(event)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        if self.window().property("reduceMotion"):
            return
        self._pointer = event.position()
        self.update()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._pointer = QPointF(-1, -1)
        self.update()

    def paintEvent(self, event):
        # With scroll buttons let Qt handle partially visible tabs and offsets.
        if (self.currentIndex() < 0 or self.tabRect(0).left() < 0
                or self.tabRect(self.count() - 1).right() >= self.width()):
            super().paintEvent(event)
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        surface = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.setBrush(tint("bg_card", .72))
        p.setPen(QPen(tint("border", .9), 1))
        p.drawRoundedRect(surface, 20, 20)
        spring = self._spring
        moving = spring.state() == QAbstractAnimation.Running
        selected = QRectF(self.tabRect(self.currentIndex()))
        stretch = min(14, abs(spring.velocity) * .0035) if moving else 0
        width = selected.width() - 6 + stretch
        x = spring.x if moving else selected.center().x()
        lens = QRectF(x - width / 2, 4 + stretch * .1, width, self.height() - 8 - stretch * .2)
        p.setClipRect(surface)
        material = QLinearGradient(lens.topLeft(), lens.bottomRight())
        material.setColorAt(0, tint("lens", .30))
        material.setColorAt(.57, tint("lens", .11))
        material.setColorAt(1, tint("iris", .27))
        p.setBrush(material)
        p.setPen(QPen(tint("accent", .65 if self.hasFocus() else .33), 1.4))
        p.drawRoundedRect(lens, 16, 16)
        if not self.window().property("reduceMotion"):
            point = self._pointer if self.underMouse() else lens.topLeft()
            light = QRadialGradient(point, 65)
            light.setColorAt(0, tint("lens", .22))
            light.setColorAt(1, tint("lens", 0))
            p.setPen(Qt.NoPen)
            p.setBrush(light)
            p.drawRoundedRect(surface, 20, 20)
        for i in range(self.count()):
            if not self.isTabVisible(i):
                continue
            font = self.font()
            font.setBold(i == self.currentIndex())
            p.setFont(font)
            token = "text_primary" if i == self.currentIndex() else "text_secondary"
            p.setPen(tint(token) if self.isTabEnabled(i) else tint("text_muted", .72))
            bounds = QRectF(self.tabRect(i))
            bounds.setTop(0)
            bounds.setHeight(self.height())
            p.drawText(bounds, Qt.AlignCenter, self.tabText(i))
        p.end()


class GlassTabWidget(QTabWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDocumentMode(True)
        self.setTabBar(GlassTabs())


class _Highlight(QWidget):
    """A mouse-transparent glint and pressure ripple. Lives only on a touched button."""

    def __init__(self, button):
        super().__init__(button)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.NoFocus)
        self._point = QPointF()
        self._level = self._pressure = 0.0
        self._fade = self._channel(self._set_level)
        self._pulse = self._channel(self._set_pressure)
        self._fade.finished.connect(self._rest)

    def _channel(self, callback):
        animation = QVariantAnimation(self)
        animation.setEasingCurve(QEasingCurve.OutCubic)
        animation.valueChanged.connect(callback)
        return animation

    def _set_level(self, value):
        self._level = value
        self.update()

    def _set_pressure(self, value):
        self._pressure = value
        self.update()

    @staticmethod
    def _run(animation, start, end, duration):
        animation.stop()
        animation.setStartValue(start)
        animation.setEndValue(end)
        animation.setDuration(duration)
        animation.start()

    def react(self, event):
        kind = event.type()
        if kind == QEvent.Leave:
            self._run(self._fade, self._level, 0.0, 185)
            self._run(self._pulse, self._pressure, 0.0, 170)
            return
        if kind == QEvent.Enter or not self.isVisible():
            self.setGeometry(self.parentWidget().rect())
            self.show()
            self._run(self._fade, self._level, 1.0, 145)
        self._point = event.position()
        if kind == QEvent.MouseButtonPress:
            # Give feedback on the press event itself, even before Qt's first
            # animation tick on a busy GUI thread.
            self._set_pressure(max(.28, self._pressure))
            self._set_level(max(.54, self._level))
            self._run(self._fade, self._level, 1.0, 72)
            self._run(self._pulse, self._pressure, 1.0, 72)
        elif kind == QEvent.MouseButtonRelease:
            self._run(self._pulse, max(self._pressure, .5), 0.0, 325)
        self.update()

    def _rest(self):
        if self._level == 0:
            self.hide()

    def cancel(self):
        self._fade.stop()
        self._pulse.stop()
        self._level = self._pressure = 0.0
        self.hide()

    def paintEvent(self, event):
        if self.window().property("reduceMotion") or not self.parentWidget().isEnabled():
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        press = self._pressure
        box = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(box, 9 + press * 4, 9 + press * 4)
        p.setClipPath(path)
        glow = QRadialGradient(self._point, 60 + press * 48)
        glow.setColorAt(0, tint("lens", (.15 + press * .09) * self._level))
        glow.setColorAt(1, tint("lens", 0))
        p.fillPath(path, glow)
        rim = QRadialGradient(self._point, 65 + press * 50)
        rim.setColorAt(0, tint("accent", .74 * self._level))
        rim.setColorAt(.7, tint("iris", .36 * self._level))
        rim.setColorAt(1, tint("lens", 0))
        p.setPen(QPen(rim, 2.8 + press * 1.8))
        p.drawPath(path)
        p.end()


class ButtonFeedback(QObject):
    """Local event filters, never a global paint hook. Unused buttons allocate no effects."""

    def __init__(self, container):
        super().__init__(container)
        for button in container.findChildren(QPushButton):
            if button.property("cssClass") != "step-button":
                button.setMouseTracking(True)
                button.installEventFilter(self)

    def eventFilter(self, button, event):
        kind = event.type()
        if kind not in (QEvent.Enter, QEvent.MouseMove, QEvent.Leave,
                        QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.Hide):
            return False
        surface = getattr(button, "_glass_light", None)
        if kind == QEvent.Hide or button.window().property("reduceMotion"):
            if surface is not None:
                surface.cancel()
            return False
        if surface is None and kind != QEvent.Leave:
            surface = button._glass_light = _Highlight(button)
        if surface is not None:
            surface.react(event)
        return False


def settle_feedback(container):
    """Finish live control feedback immediately when Reduce Motion is enabled."""
    for spring in container.findChildren(_Spring):
        spring.settle()
    for light in container.findChildren(_Highlight):
        light.cancel()
