"""Deterministic frame checks. Synthetic controls and an offline, temporary profile."""

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QAbstractAnimation, QEvent, QRectF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton, QVBoxLayout, QWidget

from config import ToolkitConfig
from ui.disclosure import Disclosure
from ui.glass import GlassTabs
from ui.main_window import MainWindow
from ui.navigation import NavigationRail, SidebarButton
from ui.services import TaskManager


@pytest.fixture
def window(qtbot):
    cfg = ToolkitConfig(
        library_source="api",
        jellyfin_server="",
        jellyfin_api_key="",
        release_enabled=False,
        ai_enabled=False,
        censor_sync_jellyfin=False,
        censor_sync_nfo=False,
        reduce_motion=False,
    )
    host = MainWindow(cfg)
    qtbot.addWidget(host)
    page = QWidget()
    layout = QVBoxLayout(page)
    bar = GlassTabs()
    bar.setExpanding(False)
    for text in ("短", "需要进一步核对的项目", "处理中", "历史"):
        bar.addTab(text)
    body = QWidget()
    form = QVBoxLayout(body)
    for _ in range(6):
        form.addWidget(QLineEdit())
    group = Disclosure("更多选项", body)
    button = QPushButton("核对")
    for widget in (bar, group, button):
        layout.addWidget(widget)
    layout.addStretch()
    host.register_page(page)
    host.resize(960, 680)
    host.show()
    host.activateWindow()
    QApplication.processEvents()
    yield SimpleNamespace(host=host, bar=bar, group=group, button=button)
    host.close()


def test_tab_lens_interpolates_width_and_preserves_shape_on_reversal(window):
    bar = window.bar
    spring = bar._spring
    small = bar._lens_rect()
    large = bar.tabRect(1).width() - 6
    assert small.width() < large
    bar.setCurrentIndex(1)
    assert bar._lens_rect().width() == pytest.approx(small.width())
    spring.setCurrentTime(55)
    moving = bar._lens_rect()
    assert small.width() < moving.width() < large
    bar.setCurrentIndex(0)
    assert bar._lens_rect().getRect() == pytest.approx(moving.getRect())
    spring.setCurrentTime(spring.duration())
    assert bar._lens_rect() == small
    assert not spring.stretch and not spring.velocity


def test_width_only_animation_can_reverse_and_settle_at_the_same_centre(window):
    spring = window.bar._spring
    spring.move_to(100, True, 70)
    spring.move_to(100, False, 120)
    spring.setCurrentTime(55)
    midway = spring.span
    assert 70 < midway < 120
    assert spring.x == 100 and not spring.velocity and not spring.stretch
    spring.move_to(100, False, 60)
    assert spring.span == pytest.approx(midway)
    spring.setCurrentTime(55)
    assert 60 < spring.span < midway and spring.x == 100
    spring.settle()
    assert spring.state() == QAbstractAnimation.Stopped
    assert spring.x == 100 and spring.span == 60 and not spring.velocity


def test_retargeting_at_current_position_drops_only_horizontal_momentum(window):
    spring = window.bar._spring
    spring.move_to(100, True, 70)
    spring.move_to(220, False, 90)
    spring.setCurrentTime(45)
    assert spring.velocity > 0 and spring.stretch > 0
    centre, span, stretch = spring.x, spring.span, spring.stretch
    spring.move_to(centre, False, 130)
    assert (spring.x, spring.span, spring.stretch) == pytest.approx((centre, span, stretch))
    spring.setCurrentTime(80)
    assert spring.x == centre and not spring.velocity
    assert span < spring.span < 130 and 0 < spring.stretch < stretch
    spring.setCurrentTime(spring.duration())
    assert spring.x == centre and spring.span == 130 and not spring.stretch


def test_active_highlight_tracks_layout_changes_without_an_index_change(window):
    bar = window.bar
    bar.setCurrentIndex(2)
    bar._spring.setCurrentTime(68)
    bar.setTabVisible(1, False)
    bar.setTabText(2, "正在处理的条目 124")
    QApplication.processEvents()
    assert bar.currentIndex() == 2
    target = QRectF(bar.tabRect(2))
    assert bar._spring.target == target.center().x()
    assert bar._spring.target_span == target.width()
    bar._spring.setCurrentTime(bar._spring.duration())
    assert bar._lens_rect().center() == target.center()
    assert bar._lens_rect().width() == target.width() - 6


def test_disclosure_reversal_emits_no_stale_heights_or_form_resize(window):
    group = window.group
    field = group.body.findChild(QLineEdit)
    field.setText("draft")
    group.toggle.click()
    animation = group._reveal
    animation.setCurrentTime(80)
    QApplication.processEvents()
    before = group._clip.height()
    assert 0 < before < animation.endValue()
    geometry = field.geometry()
    heights = []
    animation.valueChanged.connect(heights.append)
    group.toggle.click()
    assert not heights and group._clip.height() == before
    animation.setCurrentTime(35)
    QApplication.processEvents()
    assert 0 < group._clip.height() < before
    assert geometry == field.geometry()
    before = group._clip.height()
    heights.clear()
    group.toggle.click()
    assert not heights and group._clip.height() == before
    animation.setCurrentTime(animation.duration())
    assert group.body.isVisible() and group._clip.layout().isEnabled()
    assert field.text() == "draft"


def test_live_motion_setting_settles_fold_hover_and_status(window):
    host, bar, group = window.host, window.bar, window.group
    QTest.mouseMove(bar, bar.tabRect(1).center())
    group.toggle.click()
    group._reveal.setCurrentTime(55)
    host._task_button.set_activity(True)
    host.setProperty("reduceMotion", True)
    assert group._reveal.state() == QAbstractAnimation.Stopped
    assert group.body.isVisible() and group._clip.layout().isEnabled()
    assert bar._hover.state() == QAbstractAnimation.Stopped and not bar._glow
    task = host._task_button
    assert task._activity_animation.state() == QAbstractAnimation.Stopped
    assert task._activity_level == 1
    task.set_activity(False)
    assert task._activity_level == 0
    group.toggle.click()
    assert group.body.isHidden()
    QTest.mouseMove(bar, bar.tabRect(2).center())
    assert not bar._glow and bar._hover.state() == QAbstractAnimation.Stopped


def test_pressed_overlay_resizes_and_cancels_on_disable(window):
    b = window.button
    QTest.mousePress(b, Qt.LeftButton)
    light = b._glass_light
    light._pulse.setCurrentTime(45)
    level = light._pressure
    changes = []
    light._pulse.valueChanged.connect(changes.append)
    QTest.mouseRelease(b, Qt.LeftButton)
    assert changes == [] and light._pressure == level
    window.host.resize(1170, 720)
    QApplication.processEvents()
    assert light.geometry() == b.rect()
    b.setEnabled(False)
    assert light.isHidden() and not light._pressure and not light._level
    assert all(a.state() == QAbstractAnimation.Stopped for a in (light._pulse, light._fade))


def test_keyboard_press_feedback_is_centered_and_does_not_intercept_clicks(window):
    button = window.button
    button.setFocus()
    clicks = []
    button.clicked.connect(lambda: clicks.append(1))
    QTest.keyPress(button, Qt.Key_Space)
    light = button._glass_light
    assert light._point == QRectF(button.rect()).center()
    assert light.isVisible() and light._pressure > 0
    assert light.testAttribute(Qt.WA_TransparentForMouseEvents)
    QTest.keyRelease(button, Qt.Key_Space)
    light._fade.setCurrentTime(light._fade.duration())
    assert clicks == [1] and light.isHidden()
    assert light._pulse.state() == QAbstractAnimation.Stopped


def test_hover_fades_from_live_value_and_stops_when_hidden(window):
    bar = window.bar
    QTest.mouseMove(bar, bar.tabRect(2).center())
    bar._hover.setCurrentTime(40)
    level = bar._glow
    assert 0 < level < 1
    QApplication.sendEvent(bar, QEvent(QEvent.Leave))
    assert bar._glow == level
    bar._hover.setCurrentTime(48)
    assert 0 < bar._glow < level
    bar.hide()
    assert not bar._glow and bar._hover.state() == QAbstractAnimation.Stopped


def test_neighbouring_navigation_only_invalidates_a_short_band(qtbot, monkeypatch):
    rail = NavigationRail()
    qtbot.addWidget(rail)
    layout = QVBoxLayout(rail)
    buttons = [SidebarButton("home", str(i)) for i in range(12)]
    for b in buttons:
        layout.addWidget(b)
    rail.resize(240, 650)
    rail.show()
    QApplication.processEvents()
    rail.select(buttons[3], snap=True)
    regions = []
    monkeypatch.setattr(rail, "update", lambda *area: regions.append(area))
    rail.select(buttons[4])
    for t in range(16, 310, 16):
        rail._spring.setCurrentTime(t)
    assert len(regions) >= 19
    assert all(
        len(r) == 4 and r[2] == rail.width() and 0 < r[3] < rail.height() / 4 for r in regions
    )


def test_task_status_dot_animates_on_transitions_not_progress_ticks(window, monkeypatch):
    host = window.host
    fake = SimpleNamespace(
        _active={"id": {"record": dict(title="模拟任务", status="running", progress=12)}},
        records=[],
    )
    with monkeypatch.context() as patch:
        patch.setattr(TaskManager, "instance", staticmethod(lambda: fake))
        task = host._task_button
        host._task_summary()
        anim = task._activity_animation
        anim.setCurrentTime(63)
        level = task._activity_level
        assert 0 < level < 1
        fake._active["id"]["record"]["progress"] = 52
        host._task_summary()
        assert anim.currentTime() == 63 and task._activity_level == level
        fake._active.clear()
        host._task_summary()
        assert task._activity_level == level
        anim.setCurrentTime(anim.duration())
        assert not task._activity_level and anim.state() == QAbstractAnimation.Stopped
