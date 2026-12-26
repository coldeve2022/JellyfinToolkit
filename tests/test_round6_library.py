"""Structural performance regressions; no time thresholds or live media."""

from contextlib import closing
from pathlib import Path
import sqlite3

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QTableWidget, QTableWidgetItem

from config import ToolkitConfig
from tests.test_round2_library import click, select_tab
from ui.pages.delete import DeletePage
from ui.pages.review import CARD_PAGE_SIZE, ReviewPage
from ui.table_tools import TableSearch
from utils import library, tag_norm
from utils.library import Item
from utils.scoring import Scored


@pytest.mark.parametrize("legacy", [False, True])
def test_large_collection_only_publishes_distinct_percentages_and_indexes_folder_once(
    tmp_path, monkeypatch, legacy
):
    folder = tmp_path / "fixtures"
    folder.mkdir()
    names = [f"DEMO-{i + 10000} Story" for i in range(5000)]
    files = [name + ".mp4" for name in names]
    pictures = [f"DEMO-{i + 10000}-poster.jpg" for i in range(5000)]
    db = tmp_path / "library.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        if legacy:
            conn.execute(
                "CREATE TABLE TypedBaseItems(guid TEXT,type TEXT,Path TEXT,Name TEXT,Data TEXT)"
            )
            conn.executemany(
                """INSERT INTO TypedBaseItems VALUES (?, 'Movie', ?, ?, '{"Genres":["Travel"]}')""",
                ((str(i), str(folder / files[i]), name) for i, name in enumerate(names)),
            )
        else:
            conn.executescript("""
                CREATE TABLE BaseItems(Id TEXT,Name TEXT,Path TEXT,ProductionYear INT,Genres TEXT,
                    Tags TEXT,Studios TEXT,Size INT,Type TEXT,IsFolder INT,MediaType TEXT);
                CREATE TABLE Peoples(Id TEXT,Name TEXT);
                CREATE TABLE PeopleBaseItemMap(ItemId TEXT,PeopleId TEXT);
                CREATE TABLE UserData(ItemId TEXT,IsFavorite INT,PlayCount INT,Played INT,
                    PlaybackPositionTicks INT,LastPlayedDate TEXT,Rating REAL,UserId TEXT);
                CREATE TABLE BaseItemImageInfos(ItemId TEXT,Path TEXT,ImageType INTEGER);
            """)
            conn.executemany(
                "INSERT INTO BaseItems VALUES(?,?,?,2022,'Travel','','',123456789,'Movie',0,'Video')",
                ((str(i), name, str(folder / files[i])) for i, name in enumerate(names)),
            )

    listings, builds, progress = [], [], []
    listdir, build = library.os.listdir, library._cover_index

    def list_folder(path):
        if Path(path) == folder:
            listings.append(path)
            return files + pictures
        return listdir(path)

    def counted(files):
        builds.append(len(files))
        return build(files)

    monkeypatch.setattr(library.os, "listdir", list_folder)
    monkeypatch.setattr(library, "_cover_index", counted)
    rows = library.collect_library(str(db), progress=progress.append)
    assert len(rows) == len(names)
    assert [row.cover for row in rows] == [str(folder / name) for name in pictures]
    assert len(listings) == 1 and builds == [10000]
    assert progress == list(range(1, 101))


def test_tag_lookup_does_not_renormalize_the_dictionary(monkeypatch):
    calls = []
    normalize = tag_norm.norm_key
    monkeypatch.setattr(tag_norm, "norm_key", lambda name: calls.append(name) or normalize(name))
    assert tag_norm.is_non_content_tag("ＦＨＤ")
    assert not tag_norm.is_non_content_tag("Travel")
    assert calls == ["ＦＨＤ", "Travel"]


def test_large_cards_have_bounded_widgets_and_transfer_only_the_visible_page(qtbot):
    page = ReviewPage(ToolkitConfig(ai_enabled=False, library_source="api"))
    qtbot.addWidget(page)
    page.resize(960, 680)
    page.show()
    page.items = [
        Item(str(i), f"Story {i:04}", f"fixture-{i}.mp4", "Movie", 2022, tags=["Travel"])
        for i in range(2501)
    ]
    page.results = [Scored(it, decision="delete", reason="metadata") for it in page.items]
    page._fill_tables()
    assert page.tab_del.rowCount() == 2501
    select_tab(page.main_tabs, 2)
    click(page.btn_view)
    cards = page._list_cardlay["del"]
    view = page._card_views["del"]
    assert cards.count() == CARD_PAGE_SIZE + 1
    assert page._archive_ids()[0] == [str(i) for i in range(CARD_PAGE_SIZE)]
    click(view["forward"])
    assert page._archive_ids()[0][0] == str(CARD_PAGE_SIZE)
    click(view["last"])
    assert not view["forward"].isEnabled()
    assert page._archive_ids()[0][-1] == "2500"
    assert cards.count() == 1 + 2501 % CARD_PAGE_SIZE
    click(view["first"])
    QTest.keyClicks(page.filter_text, "story 2500")
    assert not view["pager"].isVisible()
    assert cards.count() == 2
    assert any(
        "Story 2500" in label.text() for label in cards.itemAt(0).widget().findChildren(QLabel)
    )
    assert page._archive_ids() == (["2500"], False)
    click(page.btn_view)
    assert sum(not page.tab_del.isRowHidden(row) for row in range(2501)) == 1


def test_bulk_archive_uses_current_visible_rows_after_selection_and_sort(qtbot):
    page = DeletePage(ToolkitConfig(library_source="api"))
    qtbot.addWidget(page)
    page._delete_rows = [
        dict(
            path=f"/test/{i}.mp4",
            size=i,
            name=f"media {i:04}",
            hit="10%",
            num="",
            reason="first-ten" if i < 10 else "other",
        )
        for i in range(2000)
    ]
    inserted = []
    page.table.model().rowsInserted.connect(lambda *args: inserted.append(args))
    page._render_table()
    assert len(inserted) == 1
    page.table.selectAll()
    assert len(page._planned_targets(True)) == 2000
    page.table_search.input.setText("first-ten")
    assert len(page._planned_targets(True)) == 10
    page.table.sortItems(5, Qt.DescendingOrder)
    # Do not wait for the deferred filtering callback; even an immediate
    # archive request must resolve to the original ten selected files.
    assert set(page._planned_targets(False)) == {(f"/test/{i}.mp4", i) for i in range(10)}
    assert not page.table.isRowHidden(1999)
    page.table_search.input.clear()
    assert len(page._planned_targets(False)) == 2000
    assert len(page._planned_targets(True)) == 10


def test_search_cache_invalidates_after_cell_changes(qtbot):
    table = QTableWidget(2, 1)
    search = TableSearch([table])
    qtbot.addWidget(table)
    qtbot.addWidget(search)
    table.setItem(0, 0, QTableWidgetItem("Alpha"))
    table.setItem(1, 0, QTableWidgetItem("Beta"))
    search.input.setText("Alpha")
    assert table.isRowHidden(1)
    table.item(1, 0).setToolTip("Alpha")
    qtbot.waitUntil(lambda: not table.isRowHidden(1))
    table.removeRow(0)
    search.input.setText("Beta")
    assert search.count.text() == "显示 1 / 1 行"
