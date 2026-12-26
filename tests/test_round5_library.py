"""Qt end-to-end test of actual SQLite collection, scoring, feedback and file recovery.

Every source, destination and journal is inside this test's private directory.
No server, media collector, scoring, filesystem operation or dialog is mocked.
"""

from contextlib import closing
from importlib import import_module
from pathlib import Path
import sqlite3
import subprocess

import pytest
from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QDialogButtonBox,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QWidget,
)

import config
from config import ToolkitConfig
from tests.qt_confirmation import reviewed_title
from ui.main_window import MainWindow
from ui.routes import ROUTES
from ui.services import TaskManager, busy, invalidate_snapshots, state_context
from ui.widgets import ScrollableListDialog
from utils import library, library_source, tools
from utils.file_ops import OperationJournal, file_hash
from utils.labels import LabelStore
from utils.scoring import LABEL_LIKE
from utils.trash import list_quarantine


def make_catalog(root, *, binary_id=False, special=False):
    """Two viewers, one favorite, one metadata-free card and a real duplicate group."""
    media = root / "media"
    media.mkdir()
    db = root / ("library #1.db" if special else "jellyfin.db")
    paths = {}
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript("""
            CREATE TABLE BaseItems(Id TEXT, Name TEXT, Path TEXT, ProductionYear INTEGER,
                Genres TEXT, Tags TEXT, Studios TEXT, Size INTEGER, Type TEXT,
                IsFolder INTEGER, MediaType TEXT);
            CREATE TABLE Peoples(Id TEXT, Name TEXT);
            CREATE TABLE PeopleBaseItemMap(ItemId TEXT, PeopleId TEXT);
            CREATE TABLE BaseItemImageInfos(ItemId TEXT, Path TEXT, ImageType INTEGER);
            CREATE TABLE UserData(ItemId TEXT, IsFavorite INTEGER, PlayCount INTEGER, Played INTEGER,
                PlaybackPositionTicks INTEGER, LastPlayedDate TEXT, Rating REAL, UserId TEXT);
        """)
        conn.execute("INSERT INTO Peoples VALUES ('actor', 'Test Actor')")
        for i, (key, title) in enumerate(
            (
                ("seed", "HILL-101 Sunrise"),
                ("review", "Quiet Valley"),
                ("low", "DUO-303 Standard"),
                ("high", "DUO-303 Remaster"),
            )
        ):
            iid = bytes([i + 1]) * 16 if binary_id else key
            path = media / (title + ".mp4")
            paths[key] = path
            path.write_bytes(b"fixture " + key.encode())
            # Library excludes placeholder files <10 MiB. Use sparse synthetic payloads.
            with path.open("r+b") as stream:
                stream.truncate(10 * 1024 * 1024 + i * 4096)
            tags = "" if key == "review" else "Travel"
            conn.execute(
                "INSERT INTO BaseItems VALUES (?,?,?,?,?,?,?,?,?,0,'Video')",
                (iid, title, str(path), 2024, "", tags, "", path.stat().st_size, "Movie"),
            )
            if tags:
                conn.execute("INSERT INTO PeopleBaseItemMap VALUES (?, 'actor')", (iid,))
            for user, favorite in (("viewer", "seed"), ("other", "review")):
                conn.execute(
                    "INSERT INTO UserData VALUES (?,?,0,0,0,NULL,NULL,?)",
                    (iid, int(key == favorite), user),
                )
    cfg = ToolkitConfig(
        library_source="db",
        jellyfin_db_path=str(db),
        jellyfin_server="",
        jellyfin_user_id="viewer",
        library_scope_paths=[str(media)],
        library_scope_confirmed=True,
        reduce_motion=True,
        release_enabled=False,
        ai_enabled=False,
    )
    return cfg, paths


def encode_duplicates(paths):
    ffmpeg = tools.resolve_tool("ffmpeg")
    if not ffmpeg or not tools.resolve_tool("ffprobe"):
        pytest.skip("This genuine video probe test needs ffmpeg and ffprobe")
    for key, width in (("low", 96), ("high", 192)):
        path = paths[key]
        size = path.stat().st_size
        path.unlink()
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "yuv420p",
                "-video_size",
                f"{width}x64",
                "-i",
                "pipe:0",
                "-frames:v",
                "2",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                str(path),
            ],
            input=bytes(width * 64 * 3),
            capture_output=True,
            check=True,
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        # Valid MP4 free-space atom, keeping the declared size equal to the real size.
        with path.open("r+b") as stream:
            pad = size - stream.seek(0, 2)
            stream.write(pad.to_bytes(4, "big") + b"free")
            stream.truncate(size)


@pytest.fixture
def workspace(qtbot, tmp_path):
    assert config.DATA_DIR.resolve().is_relative_to(tmp_path.resolve())
    invalidate_snapshots()
    cfg, paths = make_catalog(tmp_path)
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    for route in ROUTES:
        if route.module in {"insight", "profile", "review", "delete", "dedup", "tasks"}:
            cls = getattr(import_module("ui.pages." + route.module), route.page)
            window.register_factory(lambda cls=cls: cls(cfg))
        else:
            window.register_factory(QWidget)
    window.resize(1050, 720)
    window.show()
    yield window, paths
    invalidate_snapshots()


def click(control):
    assert control.isEnabled() and control.isVisible(), control.text()
    QTest.mouseClick(control, Qt.LeftButton)


def tab(widget, index):
    bar = widget.tabBar()
    QTest.mouseClick(bar, Qt.LeftButton, pos=bar.tabRect(index).center())
    assert widget.currentIndex() == index


def page(window, module):
    index = next(i for i, route in enumerate(ROUTES) if route.module == module)
    assert window.stack.currentIndex() == index
    return window._pages[index]


def scan_library(window, qtbot):
    assert window.goto_label("库概览")
    scan = page(window, "insight")
    click(scan.btn_scan)
    qtbot.waitUntil(lambda: hasattr(scan, "_capability_worker") and not busy(scan), timeout=10000)
    assert scan._summary["total"] == 4 and scan._summary["favorite"] == 1
    assert scan._summary["dup_groups"] == 1
    return scan


def answer_dialog(control, *, expected=None, proceed=True):
    """Inspect the actual modal contents before clicking Qt's explicit OK / Yes button."""
    observed = []

    def choose():
        dialog = QApplication.activeModalWidget()
        if isinstance(dialog, ScrollableListDialog):
            lines = dialog.findChild(QPlainTextEdit).toPlainText().splitlines()
            observed.append(lines)
            box = dialog.findChild(QDialogButtonBox)
            allow = proceed and lines == [str(expected)]
            click(box.button(QDialogButtonBox.Ok if allow else QDialogButtonBox.Cancel))
        elif isinstance(dialog, QMessageBox):
            observed.append(reviewed_title(dialog))
            if expected is None and observed[-1] == "审核恢复计划":
                click(dialog.button(QMessageBox.Yes if proceed else QMessageBox.No))
            else:
                dialog.reject()

    QTimer.singleShot(0, choose)
    click(control)
    assert observed == ([[str(expected)]] if expected is not None else ["审核恢复计划"])


def restore(window, qtbot, path):
    assert window.goto_label("任务中心")
    center = page(window, "tasks")
    tab(center.tabs, 1)
    qtbot.waitUntil(lambda: not busy(center) and center.backups.rowCount() == 1, timeout=10000)
    assert center.backups.item(0, 2).text() == str(path)
    rect = center.backups.visualItemRect(center.backups.item(0, 0))
    QTest.mouseClick(center.backups.viewport(), Qt.LeftButton, pos=rect.center())
    answer_dialog(center.btn_restore)
    qtbot.waitUntil(lambda: not busy(center), timeout=10000)
    return center


def check_quarantine(path, expected_hash):
    assert not path.exists()
    (entry,) = list_quarantine()
    assert entry["source"] == str(path) and entry["state"] == "succeeded"
    assert file_hash(entry["target"]) == expected_hash
    assert Path(entry["target"]).is_relative_to(config.DATA_DIR / "quarantine")
    return entry["id"]


def test_sqlite_feedback_quarantine_and_recovery(workspace, qtbot):
    window, paths = workspace
    original = file_hash(window.cfg.jellyfin_db_path)
    digest = file_hash(paths["review"])
    scan = scan_library(window, qtbot)
    click(scan.btn_profile)
    profile = page(window, "profile")
    qtbot.waitUntil(lambda: not busy(profile), timeout=10000)
    assert profile.profile["n_pos"] == 1
    click(profile.review_button)
    review = page(window, "review")
    qtbot.waitUntil(lambda: not busy(review) and bool(review.deck_ids), timeout=10000)
    assert review.deck_ids == ["review"]
    click(next(b for b in review.decisions.findChildren(QPushButton) if "删除" in b.text()))
    qtbot.waitUntil(lambda: not busy(review) and review.tab_done.rowCount() == 1)
    saved = LabelStore(config.DATA_DIR / "smart.db", context=state_context(window.cfg))
    assert saved.all() == {"review": "DELETE"}
    tab(review.main_tabs, 3)
    click(review.btn_archive_review)
    archive = page(window, "delete")
    qtbot.waitUntil(lambda: not busy(archive) and archive.table.rowCount() == 1)
    answer_dialog(archive.btn_del_sel, expected=paths["review"], proceed=False)
    assert file_hash(paths["review"]) == digest and not list_quarantine()
    answer_dialog(archive.btn_del_sel, expected=paths["review"])
    qtbot.waitUntil(lambda: not busy(archive))
    operation = check_quarantine(paths["review"], digest)
    assert archive.journal.count() == 1 and archive.table.rowCount() == 0
    assert not archive.btn_del_sel.isEnabled()
    center = restore(window, qtbot, paths["review"])
    assert "已恢复" in center.backup_details.toPlainText()
    assert center.backups.rowCount() == 0
    assert file_hash(paths["review"]) == digest and not list_quarantine()
    assert OperationJournal().get(operation)["state"] == "rolled_back"
    assert saved.all() == {"review": "DELETE"}
    assert file_hash(window.cfg.jellyfin_db_path) == original
    assert all(path.exists() for path in paths.values())


def test_sqlite_duplicate_probe_archive_and_restore(workspace, qtbot):
    window, paths = workspace
    encode_duplicates(paths)
    before = {name: file_hash(path) for name, path in paths.items()}
    scan = scan_library(window, qtbot)
    click(scan.btn_duplicates)
    duplicate = page(window, "dedup")
    qtbot.waitUntil(lambda: not busy(duplicate), timeout=10000)
    (group,) = duplicate.groups
    assert {item.width for item in group["items"]} == {96, 192}
    assert group["losers"] == {"low"}
    answer_dialog(duplicate.btn_all, expected=paths["low"])
    qtbot.waitUntil(lambda: not busy(duplicate) and not duplicate.groups, timeout=15000)
    operation = check_quarantine(paths["low"], before["low"])
    assert duplicate.journal.count() == 1
    assert file_hash(paths["high"]) == before["high"]
    qtbot.waitUntil(
        lambda: not duplicate.btn_all.isEnabled() and not duplicate.btn_reset.isEnabled()
    )
    restore(window, qtbot, paths["low"])
    assert OperationJournal().get(operation)["state"] == "rolled_back"
    assert {name: file_hash(path) for name, path in paths.items()} == before


def test_special_database_uri_and_guid_ids(tmp_path):
    cfg, _ = make_catalog(tmp_path, binary_id=True, special=True)
    assert library.detect_db_schema(cfg.jellyfin_db_path) == library.SCHEMA_JELLYFIN_EF
    items = library_source.collect(cfg)
    assert len(items) == 4 and all(isinstance(item.id, str) for item in items)
    assert sum(item.is_favorite for item in items) == 1
    assert not (tmp_path / "library ").exists()
    assert not (tmp_path / "library").exists()


def test_archive_collision_preserves_both_versions(workspace, qtbot):
    window, paths = workspace
    assert window.goto_label("删除暂存")
    archive = page(window, "delete")
    tab(archive.tabs, 1)
    target = paths["review"]
    before = file_hash(target)
    archive.manual_list.files_dropped.emit([str(target)])
    archive.manual_list.selectAll()
    answer_dialog(archive.btn_del_sel, expected=target)
    qtbot.waitUntil(lambda: not busy(archive))
    operation = check_quarantine(target, before)
    target.write_bytes(b"newly occupied path")
    center = restore(window, qtbot, target)
    assert "冲突" in center.backup_details.toPlainText()
    assert "已恢复 0 条" in center.backup_details.toPlainText()
    assert target.read_bytes() == b"newly occupied path"
    (entry,) = list_quarantine()
    assert entry["id"] == operation and file_hash(entry["target"]) == before
    assert TaskManager.instance().records[-1]["status"] == "failed"


def test_legacy_binary_feedback_and_viewers_remain_separate(tmp_path):
    from copy import deepcopy
    from utils.state_context import ScopedState
    from utils.scoring_service import score_snapshot
    from utils.deck_state import DeckState

    cfg, _ = make_catalog(tmp_path, binary_id=True)
    items = library_source.collect(cfg)
    item = next(it for it in items if it.name == "Quiet Valley")
    database = config.DATA_DIR / "smart.db"
    context = state_context(cfg)
    legacy = bytes([2]) * 16
    ScopedState(database, "labels", context).set(legacy, {"label": LABEL_LIKE})
    ScopedState(database, "deck_skipped", context).set(legacy, True)
    store = LabelStore(database, context=context)
    assert store.get(item.id) == LABEL_LIKE
    assert store.all() == {item.id: LABEL_LIKE}
    assert item.id in DeckState(database, context=context).skipped()
    assert score_snapshot(items, cfg)["profile"]["n_pos"] == 2
    other = deepcopy(cfg)
    other.jellyfin_user_id = "other"
    assert LabelStore(database, context=state_context(other)).all() == {}
    alternate = library_source.collect(other)
    assert [it.id for it in alternate if it.is_favorite] == [item.id]
    assert score_snapshot(alternate, other)["profile"]["n_pos"] == 1
    # Reading old data never rewrites it.
    assert legacy in ScopedState(database, "labels", context).all()
    store.set(item.id, "KEEP")
    assert store.get(item.id) == "KEEP" and store.count() == 1
    store.remove(item.id)
    assert not store.all()


def test_duplicate_with_partial_playback_cannot_be_archived(workspace, qtbot):
    window, paths = workspace
    with closing(sqlite3.connect(window.cfg.jellyfin_db_path)) as db, db:
        db.execute(
            "UPDATE UserData SET PlaybackPositionTicks=4000 WHERE ItemId='low' AND UserId='viewer'"
        )
    scan = scan_library(window, qtbot)
    click(scan.btn_duplicates)
    duplicate = page(window, "dedup")
    qtbot.waitUntil(lambda: not busy(duplicate))
    top = duplicate.tree.topLevelItem(0)
    item = next(
        top.child(i) for i in range(top.childCount()) if top.child(i).text(3) == str(paths["low"])
    )
    assert item.checkState(0) == Qt.Unchecked
    duplicate.tree.setCurrentItem(item)
    QTest.keyClick(duplicate.tree, Qt.Key_Space)
    qtbot.waitUntil(lambda: item.checkState(0) == Qt.Checked)
    assert not duplicate._planned_targets()


def test_protected_favorite_alias_cannot_be_archived_by_a_second_row(workspace, qtbot):
    window, paths = workspace
    with closing(sqlite3.connect(window.cfg.jellyfin_db_path)) as db, db:
        db.execute("UPDATE BaseItems SET Path = ? WHERE Id = 'review'", (str(paths["seed"]),))
    saved = LabelStore(config.DATA_DIR / "smart.db", context=state_context(window.cfg))
    saved.set("review", "DELETE")
    assert window.goto_label("删除暂存")
    archive = page(window, "delete")
    click(archive.btn_load)
    qtbot.waitUntil(lambda: not busy(archive))
    assert archive.progress.value() == 100
    assert str(paths["seed"]) not in {path for path, _ in archive._planned_targets(False)}
    assert not list_quarantine()
