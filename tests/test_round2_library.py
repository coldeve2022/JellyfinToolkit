"""Exercise actual Qt actions against synthetic items, with no server or library."""

from importlib import import_module

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QMessageBox, QPushButton

from config import ToolkitConfig
from ui.main_window import MainWindow
from ui.services import busy, invalidate_snapshots
from utils import scoring
from utils.library import Item


def click(button):
    assert button.isVisible() and button.isEnabled(), button.text()
    QTest.mouseClick(button, Qt.LeftButton)


def choose(menu_button, button):
    click(menu_button)
    menu = menu_button.menu()
    action = menu_button.action_for(button)
    assert menu.isVisible() and action.isEnabled(), action.text()
    QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(action).center())
    assert not menu.isVisible()


def select_tab(tabs, index):
    bar = tabs.tabBar()
    QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(index).center())
    assert tabs.currentIndex() == index


@pytest.fixture
def open_page(qtbot, tmp_path, monkeypatch):
    invalidate_snapshots()
    monkeypatch.setattr("utils.library_source.describe", lambda *_: "测试媒体库")
    monkeypatch.setattr("utils.tools.resolve_tool", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: pytest.fail(str(a[1:])))
    monkeypatch.setattr(QMessageBox, "information", lambda *a: pytest.fail(str(a[1:])))
    items = []
    for i, name in enumerate(("First", "Second", "Alpha", "Beta", "Gamma", "Delta")):
        path = tmp_path / f"{name}.mp4"
        path.write_bytes(b"synthetic")
        items.append(
            Item(
                str(i),
                name,
                str(path),
                "Movie",
                1987 if not i else 2023,
                genres=["Travel"],
                tags=["Ocean" if i % 2 else "Forest"],
                actors=["Actor"],
                studios=["Studio"],
                is_favorite=i < 2,
                num="DEMO-123" if i >= 4 else f"MOCK-10{i}",
                bucket="jav",
                size=(i + 1) * 100_000_000,
            )
        )
    monkeypatch.setattr("utils.library_source.collect", lambda *a, **kw: list(items))

    def scores(rows, cfg, labels, **kwargs):
        decisions = ("keep", "keep", "review", "like", "delete", "delete")
        results = [
            scoring.Scored(row, s_content=0.6, reason="fixture", decision=decisions[i])
            for i, row in enumerate(rows)
        ]
        return dict(
            items=rows,
            results=results,
            labels=labels,
            warnings=[],
            counts=scoring.decision_counts(results),
        )

    monkeypatch.setattr("workers.scorer.score_snapshot", scores)
    cfg = ToolkitConfig(
        library_source="api",
        library_scope_confirmed=True,
        reduce_motion=True,
        ai_enabled=False,
        release_enabled=False,
    )
    window = MainWindow(cfg)
    qtbot.addWidget(window)

    def build(module, cls):
        page = getattr(import_module("ui.pages." + module), cls)(cfg)
        window.register_page(page)
        window.resize(1100, 720)
        window.show()
        qtbot.waitUntil(page.isVisible)
        return page

    yield build
    invalidate_snapshots()


def test_overview_scan_filter_includes_older_years(open_page, qtbot):
    page = open_page("insight", "InsightPage")
    assert page.chart_group.isHidden()
    assert page.guide.isVisible() and not page.log.isVisible()
    click(page.btn_scan)
    qtbot.waitUntil(lambda: hasattr(page, "_capability_worker") and not busy(page), timeout=10000)
    assert page.metric_row.count() == 6 and page.chart_group.isVisible()
    assert not page.guide.isVisible()
    select_tab(page.tabs, 2)
    assert page.log.isVisible() and page.log.toPlainText()
    select_tab(page.tabs, 1)
    QTest.keyClick(page.filter_combo, Qt.Key_Down)
    QTest.keyClick(page.filter_combo, Qt.Key_Down)
    assert page.filter_combo.currentText() == "年份"
    QTest.keyClicks(page.table_search.input, "1987")
    assert "1 / 2" in page.table_search.count.text()
    QTest.keyClicks(page.table_search.input, "0")
    assert "0 / 2" in page.table_search.count.text()


def test_profile_search_filters_only_visible_details_and_exports(
    open_page, qtbot, tmp_path, monkeypatch
):
    page = open_page("profile", "ProfilePage")
    assert page.guide.isVisible() and not page.log.isVisible()
    assert page.tabs.isHidden() and not page.btn_export.isEnabled()
    click(page.btn_analyze)
    qtbot.waitUntil(lambda: bool(page.profile) and not busy(page), timeout=10000)
    assert not page.guide.isVisible()
    click(page.logs.toggle)
    assert page.log.isVisible() and page.log.toPlainText()
    click(page.logs.toggle)
    assert not page.table_search.isVisible()
    select_tab(page.tabs, page.tabs.indexOf(page.tab_tags))
    assert page.table_search.isVisible()
    QTest.keyClicks(page.table_search.input, "Ocean")
    assert "1 / 2" in page.table_search.count.text()
    select_tab(page.tabs, 0)
    assert not page.table_search.isVisible()
    output = tmp_path / "report.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a: (str(output), ""))
    click(page.btn_export)
    assert "Ocean" in output.read_text(encoding="utf-8-sig")


def test_review_skip_undo_and_independent_views(open_page, qtbot):
    page = open_page("review", "ReviewPage")
    assert not page.btn_view.isVisible() and not page.btn_undo.isEnabled()
    click(page.btn_analyze)
    qtbot.waitUntil(lambda: bool(page.deck_ids) and not busy(page), timeout=10000)
    qtbot.waitUntil(
        lambda: any(b.isVisible() for b in page.card.findChildren(QPushButton)), timeout=1500
    )
    skip = next(
        b
        for b in page.card.findChildren(QPushButton)
        if b.text().startswith("跳过") and b.isVisible()
    )
    click(skip)
    assert not page.deck_ids and "跳过 1" in page.counts_label.text()
    click(page.btn_undo)
    qtbot.waitUntil(lambda: page.deck_ids == ["2"] and not busy(page), timeout=10000)
    select_tab(page.main_tabs, 1)
    click(page.btn_view)
    assert page.btn_view.text() == "表格视图"
    select_tab(page.main_tabs, 2)
    assert page.btn_view.text() == "卡片视图"
    select_tab(page.main_tabs, 1)
    assert page.btn_view.text() == "表格视图"
    select_tab(page.main_tabs, 4)
    assert not page.btn_view.isVisible()
    assert not page.btn_adopt.isEnabled() and not page.btn_undo_ai.isEnabled()


def test_delete_visible_plan_and_tab_scoping(open_page, qtbot, tmp_path, monkeypatch):
    page = open_page("delete", "DeletePage")
    click(page.btn_load)
    qtbot.waitUntil(lambda: page.table.rowCount() == 2 and not busy(page), timeout=10000)
    QTest.keyClicks(page.table_search.input, "Gamma")
    plans = []
    monkeypatch.setattr(
        "ui.pages.delete.ScrollableListDialog.ask",
        lambda *a, **kw: plans.append(kw["lines"]) or False,
    )
    choose(page.selection_menu, page.btn_del_all)
    assert plans == [[str(tmp_path / "Gamma.mp4")]]
    assert page.trash_worker is None and (tmp_path / "Gamma.mp4").exists()
    select_tab(page.tabs, 1)
    monkeypatch.setattr(
        QFileDialog, "getOpenFileNames", lambda *a: ([str(tmp_path / "Beta.mp4")], "")
    )
    manual_actions = page._action_stack.currentWidget()
    assert manual_actions.primary.text() == "添加文件"
    click(manual_actions.primary)
    assert "手动添加 1 项" in page.summary.text() and "约 ）" not in page.summary.text()
    choose(page.selection_menu, page.btn_sel_all)
    assert page.manual_list.selectedItems()
    choose(page.selection_menu, page.btn_sel_clear)
    assert not page.manual_list.selectedItems()
    select_tab(page.tabs, 2)
    assert not page.selection_menu.isVisible() and not page._action_footer.isVisible()
    select_tab(page.tabs, 0)
    assert page.btn_load.isVisible() and page.selection_menu.isVisible()


def test_duplicate_group_default_reset_and_review_cancel(open_page, qtbot, monkeypatch):
    page = open_page("dedup", "DedupPage")
    assert not page.adopt_ai.isVisible()
    click(page.btn_load)
    qtbot.waitUntil(lambda: bool(page.groups) and not busy(page), timeout=10000)
    top = page.tree.topLevelItem(0)
    assert top.checkState(0) == Qt.PartiallyChecked
    page.tree.setCurrentItem(top)
    QTest.keyClick(page.tree, Qt.Key_Space)
    qtbot.waitUntil(lambda: len(page._collect_checked()) == 2)
    assert page._planned_targets() == []
    assert not page.btn_all.isEnabled() and "全选组" in page.selection_note.text()
    choose(page._action_footer.more, page.btn_reset)
    assert top.checkState(0) == Qt.PartiallyChecked
    assert len(page._planned_targets()) == 1
    dialogs = []
    monkeypatch.setattr(
        "ui.pages.dedup.ScrollableListDialog.ask",
        lambda *a, **kw: dialogs.append(kw["lines"]) or False,
    )
    click(page.btn_all)
    assert len(dialogs[0]) == 1 and page.trash_worker is None
