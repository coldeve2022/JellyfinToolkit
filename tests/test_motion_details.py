"""Offscreen layout regressions. All values and paths are synthetic."""

from PySide6.QtCore import QPoint, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QPainter
from PySide6.QtTest import QTest
import pytest

from config import ToolkitConfig
from ui import theme, widgets
from ui.pages.insight import InsightPage
from ui.pages.settings import SettingsPage
from ui.styles import build_stylesheet
from utils.library import summarize


@pytest.fixture
def settings(qtbot):
    cfg = ToolkitConfig(
        library_source="api",
        jellyfin_server="",
        jellyfin_api_key="",
        ai_enabled=False,
        release_enabled=False,
        censor_sync_nfo=False,
        censor_sync_jellyfin=False,
    )
    page = SettingsPage(cfg)
    qtbot.addWidget(page)
    page.setStyleSheet(build_stylesheet("light"))
    page.setProperty("reduceMotion", False)
    page.resize(724, 466)
    page.show()
    qtbot.waitUntil(lambda: page.isVisible() and page._settings_scroll.viewport().width() > 200)
    return page


def test_category_gutter_and_unchanged_search_results_keep_position(settings, qtbot):
    page = settings
    area = page._settings_scroll
    widths = set()
    for i in range(page.sections.count()):
        QTest.mouseClick(page.sections, Qt.LeftButton, pos=page.sections.tabRect(i).center())
        qtbot.wait(15)
        widths.add(area.viewport().width())
    assert len(widths) == 1
    page.search.setText("媒体工具")
    bar = area.verticalScrollBar()
    qtbot.waitUntil(lambda: bar.maximum() > 30)
    bar.setValue(30)
    QTest.keyClick(page.search, Qt.Key_Space)
    assert bar.value() == 30
    page.open_section("外观")
    assert bar.value() == 0


def test_stale_jump_cancelled_on_navigation_and_manual_scroll(settings, qtbot):
    page = settings
    bar = page._settings_scroll.verticalScrollBar()
    page.open_compression()
    page.open_section("全部")
    qtbot.wait(320)
    assert bar.value() == 0
    page.open_compression()
    qtbot.waitUntil(lambda: bar.value() > 20)
    bar.setValue(9)
    qtbot.wait(300)
    assert bar.value() == 9
    page.open_compression()
    page.open_section("版本检索")
    qtbot.wait(300)
    assert bar.value() == 0


def test_scroll_targets_full_form_when_header_already_visible(settings, qtbot):
    page = settings
    page.resize(780, 660)
    area = page._settings_scroll
    page.open_compression()
    qtbot.waitUntil(
        lambda: (
            page._location.state() == QVariantAnimation.Stopped
            and page.yj_section._reveal.state() == QVariantAnimation.Stopped
            and not page._location_timer.isActive()
        )
    )
    last = page.yj_init
    assert last.mapTo(area.viewport(), QPoint(0, last.height())).y() <= area.viewport().height()


def test_disclosure_clips_instead_of_squeezing_fields_and_preserves_draft(settings, qtbot):
    page = settings
    page.open_section("媒体工具")
    group = page.yj_section
    field = page.input_yj_cli
    field.setText("fixture-only.exe")
    QTest.mouseClick(group.toggle, Qt.LeftButton)
    animation = group._reveal
    assert animation.state() == QVariantAnimation.Running
    animation.setCurrentTime(40)
    first = field.geometry()
    assert first.height() > 10 and group._clip.maximumHeight() < group.body.height()
    animation.setCurrentTime(140)
    assert first == field.geometry()
    QTest.mouseClick(group.toggle, Qt.LeftButton)
    page.open_section("外观")
    assert animation.state() == QVariantAnimation.Stopped
    assert group.body.isHidden()
    page.setProperty("reduceMotion", True)
    page.open_compression()
    assert animation.state() == QVariantAnimation.Stopped and field.isVisible()
    assert field.text() == "fixture-only.exe"
    area = page._settings_scroll
    qtbot.waitUntil(
        lambda: 0 <= field.mapTo(area.viewport(), QPoint()).y() < area.viewport().height()
    )
    assert page._location.state() == QVariantAnimation.Stopped


def test_annual_values_clear_the_bars_grid_and_align_years(qtbot, monkeypatch):
    # The highest 2025 count used to be painted over its own bar.
    series = [31, 39, 28, 80, 53, 86, 113, 85, 120, 167, 108, 183, 198, 95]
    chart = widgets.VBarChart(max_bars=14)
    qtbot.addWidget(chart)
    chart.resize(551, 290)
    chart.set_data([(str(2013 + i), v, "accent") for i, v in enumerate(series)])
    texts = {}
    bars = []
    lines = []

    class Painter(QPainter):
        def drawText(self, rect, flags, text):
            texts[str(text)] = rect
            return super().drawText(rect, flags, text)

        def drawRoundedRect(self, rect, *args):
            bars.append(rect)
            return super().drawRoundedRect(rect, *args)

        def drawLine(self, x, y, x2, y2):
            lines.append((y, self.clipRegion()))
            return super().drawLine(x, y, x2, y2)

    monkeypatch.setattr(widgets, "QPainter", Painter)
    assert not chart.grab().isNull() and len(bars) >= 14
    for i, v in enumerate(series):
        bar = bars[i]
        value = texts[str(v)]
        assert value.top() >= 0 and value.bottom() < bar.top()
        assert abs(texts[str(2013 + i)].center().x() - bar.center().x()) < 0.01
        for y, clip in lines:
            if value.top() <= y <= value.bottom():
                assert not clip.contains(QPoint(round(value.center().x()), y))


def test_donut_uses_the_displayed_whole_and_separate_colours(qtbot, monkeypatch):
    monkeypatch.setattr(theme, "_current", "light")
    page = InsightPage(
        ToolkitConfig(library_source="api", jellyfin_server="", release_enabled=False)
    )
    qtbot.addWidget(page)
    summary = dict(
        summarize([]),
        total=1386,
        entry_count=1386,
        unwatched=647,
        by_bucket=dict(hentai=139, jav=695, other=274, uncensored=278),
    )
    page._render_summary(summary)
    chart = page.donut
    chart.resize(275, 290)
    assert "1386" in chart._center_text and "647" not in chart._center_text
    assert "695" in chart.accessibleDescription() and "274" in chart.toolTip()
    for mode in ("light", "dark"):
        theme.set_current(mode)
        chart.grab()
        colors = [QColor(theme.color(c)) for _, n, c in chart._segments if n]
        hues = [c.hue() for c in colors]
        assert min(abs(a - b) for i, a in enumerate(hues) for b in hues[i + 1 :]) > 12
    chart.set_data([])
    assert not chart.toolTip() and chart.accessibleDescription() == "暂无数据"
