"""Small native glass surfaces. Keep the data layer opaque and paint no idle frames."""

from __future__ import annotations

import math
from PySide6.QtCore import (
    QAbstractAnimation, QEvent, QObject, QPointF, QRectF, QSignalBlocker, Qt, QVariantAnimation, QEasingCurve,
)
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import QPushButton, QTabBar, QTabWidget, QWidget
from ui import theme


def tint(token, opacity=1.0):
    color = QColor(theme.color(token))
    color.setAlphaF(opacity)
    return color


def animate_value(channel, start, end, duration):
    """Rebase from the displayed value, never emit the old timeline's samples."""
    channel.stop()
    # Changing the endpoints on a stopped QVariantAnimation still evaluates
    # them at its previous time, synchronously resizing or flashing controls.
    with QSignalBlocker(channel):
        channel.setCurrentTime(0)
        channel.setDuration(duration)
        channel.setStartValue(start)
        channel.setEndValue(end)
    if start != end:
        channel.start()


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

    def __init__(self, owner, *, vertical_margin=0):
        super().__init__(owner)
        self._vertical_margin = vertical_margin
        self.x = self.velocity = self.target = 0.0
        self._start = self._speed = 0.0
        self.span = self.target_span = self._start_span = 0.0
        self.stretch = self._start_stretch = 0.0

    def duration(self):
        return 310

    def settle(self):
        self.stop()
        old = self.x
        self.x, self.velocity = self.target, 0.0
        self.span, self.stretch = self.target_span, 0.0
        self._redraw(old)

    def _redraw(self, old):
        if self._vertical_margin:
            top = math.floor(min(old, self.x)) - self._vertical_margin
            bottom = math.ceil(max(old, self.x)) + self._vertical_margin
            self.parent().update(0, top, self.parent().width(), bottom - top)
        else:
            self.parent().update()

    def move_to(self, target, snap, span=0.0):
        if (not snap and target == self.target and span == self.target_span
                and self.state() == self.State.Running):
            return
        self.target, self.target_span = target, span
        distance = target - self.x
        if snap or (abs(distance) < .25 and abs(span - self.span) < .25):
            self.settle()
            return
        self.stop()
        self._start = self.x
        self._start_span, self._start_stretch = self.span, self.stretch
        # A tab can change width without moving its centre. Keep only momentum
        # toward a new centre and cap it without dividing by the distance.
        self._speed = 0.0
        if distance * self.velocity > 0:
            self._speed = math.copysign(min(abs(self.velocity), 28.0 * abs(distance)), distance)
        self.start()

    def updateCurrentTime(self, ms):
        old = self.x
        t = ms / 1000.0
        a = self._start - self.target
        b = self._speed + 34 * a
        decay = math.exp(-34 * t)
        self.x = self.target + (a + b * t) * decay
        self.velocity = (self._speed - 34 * b * t) * decay
        self.span = self.target_span + (self._start_span - self.target_span) * (1 + 34 * t) * decay
        # One clock for centre, width and glass deformation. Preserve the
        # current shape even if the user reverses at peak stretch.
        self.stretch = (self._start_stretch + min(11., abs(a) * .045) * 34 * t * math.e) * decay
        if ms >= self.duration():
            self.x, self.velocity = self.target, 0.0
            self.span, self.stretch = self.target_span, 0.0
        self._redraw(old)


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
        self._hover = QVariantAnimation(self)
        self._hover.setEasingCurve(QEasingCurve.OutCubic)
        self._hover.valueChanged.connect(self._hover_frame)
        self._glow = 0.0
        self.currentChanged.connect(self._retarget)

    def _retarget(self, index, snap=False):
        if index >= 0:
            rect = QRectF(self.tabRect(index))
            self._spring.move_to(rect.center().x(), snap or not self.isVisible()
                                 or self.window().property("reduceMotion"), rect.width())
        else:
            self._spring.settle()

    def tabLayoutChange(self):
        super().tabLayoutChange()
        # A neighbouring tab can disappear, or a count can change width,
        # without currentChanged or a resize of this strip.
        if hasattr(self, "_spring") and self.currentIndex() >= 0:
            self._retarget(self.currentIndex())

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
        self.cancel_hover()
        super().hideEvent(event)

    def _hover_frame(self, value):
        self._glow = value
        self.update()

    def cancel_hover(self):
        self._hover.stop()
        self._hover_frame(0.0)

    def enterEvent(self, event):
        super().enterEvent(event)
        if not self.window().property("reduceMotion"):
            self._pointer = event.position()
            animate_value(self._hover, self._glow, 1.0, 115)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        if self.window().property("reduceMotion"):
            return
        self._pointer = event.position()
        self.update()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        if self.window().property("reduceMotion"):
            self.cancel_hover()
        else:
            animate_value(self._hover, self._glow, 0.0, 145)

    def _lens_rect(self):
        selected = QRectF(self.tabRect(self.currentIndex()))
        spring = self._spring
        moving = spring.state() == QAbstractAnimation.Running
        stretch = min(14., spring.stretch) if moving else 0.
        x = spring.x if moving else selected.center().x()
        width = (spring.span if moving else selected.width()) - 6 + stretch
        width = min(width, 2 * min(x, self.width() - x) - 4)
        return QRectF(x - width / 2, 4 + stretch * .1, width, self.height() - 8 - stretch * .2)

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
        lens = self._lens_rect()
        p.setClipRect(surface)
        material = QLinearGradient(lens.topLeft(), lens.bottomRight())
        material.setColorAt(0, tint("lens", .30))
        material.setColorAt(.57, tint("lens", .11))
        material.setColorAt(1, tint("iris", .27))
        p.setBrush(material)
        p.setPen(QPen(tint("accent", .65 if self.hasFocus() else .33), 1.4))
        p.drawRoundedRect(lens, 16, 16)
        if self._glow and not self.window().property("reduceMotion"):
            light = QRadialGradient(self._pointer, 65)
            light.setColorAt(0, tint("lens", .22 * self._glow))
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

    def react(self, event):
        kind = event.type()
        if kind == QEvent.Leave:
            animate_value(self._fade, self._level, 0.0, 185)
            animate_value(self._pulse, self._pressure, 0.0, 170)
            if not self._level:
                self.cancel()
            return
        if not self.isVisible():
            self.setGeometry(self.parentWidget().rect())
            self.show()
            animate_value(self._fade, self._level, 1.0, 145)
        elif kind == QEvent.Enter:
            animate_value(self._fade, self._level, 1.0, 145)
        keyboard = kind in (QEvent.KeyPress, QEvent.KeyRelease)
        self._point = QRectF(self.rect()).center() if keyboard else event.position()
        if kind in (QEvent.MouseButtonPress, QEvent.KeyPress):
            # Give feedback on the press event itself, even before Qt's first
            # animation tick on a busy GUI thread.
            self._set_pressure(max(.28, self._pressure))
            self._set_level(max(.54, self._level))
            animate_value(self._fade, self._level, 1.0, 72)
            animate_value(self._pulse, self._pressure, 1.0, 72)
        elif kind in (QEvent.MouseButtonRelease, QEvent.KeyRelease):
            animate_value(self._pulse, self._pressure, 0.0, 245)
            if keyboard or not self.rect().contains(self._point.toPoint()):
                animate_value(self._fade, self._level, 0.0, 205)
        self.update()

    def _rest(self):
        if self._level == 0:
            self.cancel()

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
        if kind not in (QEvent.Enter, QEvent.MouseMove, QEvent.Leave, QEvent.Resize,
                        QEvent.KeyPress, QEvent.KeyRelease, QEvent.EnabledChange,
                        QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.Hide):
            return False
        surface = getattr(button, "_glass_light", None)
        if kind == QEvent.Resize:
            if surface is not None and surface.isVisible():
                surface.setGeometry(button.rect())
            return False
        if kind in (QEvent.Hide, QEvent.EnabledChange) or button.window().property("reduceMotion"):
            if surface is not None:
                surface.cancel()
            return False
        if not button.isEnabled() or (kind in (QEvent.KeyPress, QEvent.KeyRelease)
                                     and (event.key() != Qt.Key_Space or event.isAutoRepeat())):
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
    for bar in container.findChildren(GlassTabs):
        bar.cancel_hover()
    for light in container.findChildren(_Highlight):
        light.cancel()
