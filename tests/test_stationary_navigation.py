"""Navigation feedback must never reposition, composite or intercept the content."""

import pytest
from PySide6.QtCore import QAbstractAnimation, QPoint, QRectF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QScrollArea, QVBoxLayout, QWidget

from config import ToolkitConfig
from main import _register_pages
from ui.glass import GlassTabWidget
from ui.main_window import MainWindow
from ui.navigation import PageStack
from ui.services import TaskManager
from ui.styles import SIDEBAR_WIDTH


@pytest.fixture
def host(qtbot, monkeypatch):
    from utils import library_source

    monkeypatch.setattr(library_source, "discover_scopes", lambda *a, **kw: [])
    window = MainWindow(
        ToolkitConfig(
            library_source="api",
            jellyfin_server="",
            jellyfin_api_key="",
            release_enabled=False,
            ai_enabled=False,
            censor_sync_jellyfin=False,
            censor_sync_nfo=False,
            reduce_motion=False,
        )
    )
    qtbot.addWidget(window)
    _register_pages(window, window.cfg)
    window.resize(900, 600)
    window.show()
    window.activateWindow()
    qtbot.waitUntil(lambda: not TaskManager.instance().running())
    QApplication.processEvents()
    yield window
    window.close()


def _position(widget):
    point = widget.mapTo(widget.window(), QPoint())
    return point.x(), point.y(), widget.width(), widget.height()


def _click_tab(tabs, index):
    bar = tabs.tabBar()
    QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(index).center())
    assert tabs.currentIndex() == index


def test_stack_is_stationary_on_every_frame_and_keeps_native_focus(qtbot):
    stack = PageStack()
    qtbot.addWidget(stack)
    stack.resize(520, 220)
    stack.setContentsMargins(5, 4, 6, 7)
    editors = []
    for _ in range(3):
        page = QWidget()
        editors.append(QLineEdit())
        QVBoxLayout(page).addWidget(editors[-1])
        stack.addWidget(page)
    stack.show()
    stack.activateWindow()
    editors[0].setFocus()
    qtbot.waitUntil(editors[0].hasFocus)
    QTest.keyClicks(editors[0], "draft")
    for i in (1, 2, 0, 2, 1, 0):
        stack.setCurrentIndex(i)
        target = stack.currentWidget()
        assert target.geometry() == stack.contentsRect()
        assert target.graphicsEffect() is None
        assert editors[i].hasFocus()
        assert not target.testAttribute(Qt.WA_TransparentForMouseEvents)
        QTest.qWait(22)
        assert target.geometry() == stack.contentsRect()
    assert editors[0].text() == "draft"
    assert not stack.findChildren(QAbstractAnimation)


def test_lazy_routes_and_inline_scope_use_final_geometry_before_first_frame(host, qtbot):
    for i in (1, 17, 9, 2, 18, 0, 0):
        QTest.mouseClick(host._nav_buttons[i], Qt.LeftButton)
        panel = host.stack.currentWidget()
        assert host.stack.currentIndex() == i
        assert panel.geometry() == host.stack.contentsRect()
        initial = _position(panel)
        for delay in (0, 31):
            QTest.qWait(delay)
            assert _position(panel) == initial
            assert host._pages[i].mapTo(host, QPoint()).x() == initial[0]
    guide = host._pages[0]
    for i in (1, 4, 0):
        QTest.mouseClick(guide._dots[i], Qt.LeftButton)
        assert guide.stack.currentIndex() == i
        assert guide.stack.currentWidget().geometry() == guide.stack.contentsRect()
    host._navigate(1)
    QTest.mouseClick(host.scope_bar.choose_button, Qt.LeftButton)
    assert host.work_area.currentIndex() == 1
    assert host.work_area.currentWidget().geometry() == host.work_area.contentsRect()
    qtbot.waitUntil(lambda: not TaskManager.instance().running())
    QTest.mouseClick(host.scope_bar.choose_button, Qt.LeftButton)
    assert host.work_area.currentWidget() is host.stack
    assert host.stack.geometry() == host.work_area.contentsRect()


def test_keyboard_search_history_and_immediate_repeat_keep_selection(host):
    QTest.keyClick(host, Qt.Key_K, Qt.ControlModifier)
    assert host.nav_search.hasFocus()
    QTest.keyClicks(host.nav_search, "whisper")
    QTest.keyClick(host.nav_search, Qt.Key_Return)
    assert host.stack.currentIndex() == 9 and host._nav_buttons[9].hasFocus()
    QTest.keyClick(host, Qt.Key_J, Qt.ControlModifier)
    assert host.stack.currentIndex() == 18
    QTest.keyClick(host, Qt.Key_Left, Qt.AltModifier)
    assert host.stack.currentIndex() == 9
    # A pinned item has no scrolling-rail highlight. Start a real transition
    # between two ordinary entries before repeating the click.
    host._navigate(8)
    spring = host.nav_content._spring
    assert spring.state() == QAbstractAnimation.Running
    spring.setCurrentTime(38)
    current = spring.currentTime()
    for _ in range(3):
        QTest.mouseClick(host._nav_buttons[8], Qt.LeftButton)
        assert host.stack.currentWidget().geometry() == host.stack.contentsRect()
        assert spring.currentTime() >= current
    assert [i for i, b in enumerate(host._nav_buttons) if b.isChecked()] == [8]


def test_tab_click_arrow_and_reversal_animate_lens_only(qtbot):
    tabs = GlassTabWidget()
    qtbot.addWidget(tabs)
    for name in ("当前", "操作历史", "备份与恢复", "核对"):
        tabs.addTab(QLineEdit(name), name)
    tabs.resize(520, 250)
    tabs.show()
    tabs.activateWindow()
    bar = tabs.tabBar()
    bar.setFocus()
    qtbot.waitUntil(bar.hasFocus)
    initial = _position(tabs.currentWidget())
    _click_tab(tabs, 3)
    spring = bar._spring
    assert spring.state() == QAbstractAnimation.Running
    spring.setCurrentTime(44)
    previous = spring.x
    _click_tab(tabs, 0)
    assert spring.x == pytest.approx(previous, abs=0.01)
    for ms in (10, 50, 110, 180, spring.duration()):
        spring.setCurrentTime(ms)
        assert spring.target <= spring.x <= previous
        assert _position(tabs.currentWidget()) == initial
        assert tabs.currentWidget().graphicsEffect() is None
        previous = spring.x
    tabs.setTabVisible(1, False)
    bar.setFocus()
    QTest.keyClick(bar, Qt.Key_Right)
    assert tabs.currentIndex() == 2 and bar.hasFocus()
    assert _position(tabs.currentWidget()) == initial
    tabs.hide()
    assert spring.state() == QAbstractAnimation.Stopped and not spring.velocity


def test_live_reduce_motion_finishes_feedback_and_rail_without_reflow(host):
    host._navigate(3)
    page = host._pages[3]
    tabs = page.main_tabs
    _click_tab(tabs, 1)
    assert tabs.tabBar()._spring.state() == QAbstractAnimation.Running
    button = page.filter_toggle
    QTest.mousePress(button, Qt.LeftButton)
    light = button._glass_light
    assert light.isVisible()
    QTest.mouseRelease(button, Qt.LeftButton)
    QTest.mouseClick(host.rail_toggle, Qt.LeftButton)
    animation = host._rail_width
    animation.setCurrentTime(58)
    width = host.sidebar.width()
    assert 68 < width < SIDEBAR_WIDTH
    QTest.mouseClick(host.rail_toggle, Qt.LeftButton)
    assert host.sidebar.width() == width
    host.setProperty("reduceMotion", True)
    assert host.sidebar.width() == SIDEBAR_WIDTH
    assert not light.isVisible()
    for anim in (
        animation,
        light._fade,
        light._pulse,
        host.nav_content._spring,
        tabs.tabBar()._spring,
    ):
        assert anim.state() == QAbstractAnimation.Stopped
    _click_tab(tabs, 0)
    assert tabs.tabBar()._spring.x == QRectF(tabs.tabBar().tabRect(0)).center().x()
    assert tabs.tabBar()._spring.state() == QAbstractAnimation.Stopped
    host._navigate(17)
    assert host.stack.currentWidget().geometry() == host.stack.contentsRect()
    assert all(b._animation.state() == QAbstractAnimation.Stopped for b in host._nav_buttons)


@pytest.mark.parametrize("size", [(900, 600), (1190, 760)])
@pytest.mark.parametrize("index", [4, 15])
def test_tabbed_operations_keep_origin_height_and_actions(host, index, size):
    host.resize(*size)
    host._navigate(index)
    page = host._pages[index]
    tabs = page.tabs
    for active in (False, True) if index == 15 else (False,):
        if index == 15:
            page._set_stop_enabled(active)
        QTest.qWait(75)
        baseline = (_position(tabs), _position(page._action_stack))
        for current in (1, 2, 0, 2, 1, 0):
            _click_tab(tabs, current)
            QTest.qWait(33)
            assert (_position(tabs), _position(page._action_stack)) == baseline
            assert page._action_footer.isVisible() == (current == 0)
            assert (
                page._action_stack.currentWidget().geometry() == page._action_stack.contentsRect()
            )
            if index == 15:
                assert page.maintenance_stop.isVisible() == (active and current != 0)
                assert page.btn_rollback.isVisible() == (current == 2)
                assert page.btn_repair_start.isVisible() == (current == 1)
            else:
                assert page.journal_search.isVisible() == (current == 2)
                assert page.selection_bar.isVisible() == (current != 2)
                outer = host.stack.currentWidget().findChild(QScrollArea)
                assert outer.horizontalScrollBar().maximum() == 0
