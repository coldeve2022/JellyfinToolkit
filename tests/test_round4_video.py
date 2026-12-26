"""Bounded local preflight and handoffs, using Qt controls and isolated files."""

import sqlite3
import subprocess

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QMessageBox, QPushButton

from config import ToolkitConfig
from main import _register_pages
from ui.main_window import MainWindow
from ui.services import TaskManager, busy
from ui.widgets import ScrollableListDialog
from utils.tools import resolve_tool


@pytest.fixture
def window(qtbot, monkeypatch):
    monkeypatch.setenv("JELLYFIN_TOOLKIT_OFFLINE", "1")
    cfg = ToolkitConfig(library_source="api", release_enabled=False, censor_sync_nfo=False,
                        censor_sync_jellyfin=False, sync_uncensored_tags=False, reduce_motion=True)
    win = MainWindow(cfg)
    qtbot.addWidget(win)
    _register_pages(win, cfg)
    win.resize(900, 600)
    win.show()
    yield win
    win.close()
    qtbot.waitUntil(lambda: not TaskManager.instance().running())


def click(button):
    assert button.isVisible() and button.isEnabled()
    QTest.mouseClick(button, Qt.LeftButton)


def visit(window, idx):
    window.navigation.ensureWidgetVisible(window._nav_buttons[idx])
    click(window._nav_buttons[idx])
    QTest.qWait(35)
    assert window.stack.currentIndex() == idx
    return window._pages[idx]


def pick_files(page, monkeypatch, *paths, side="main"):
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a: (list(map(str, paths)), ""))
    click(page.findChild(QPushButton, "input-files-" + side))


def test_review_to_local_pairing_no_network_or_snapshot_until_review(window, qtbot, tmp_path, monkeypatch):
    from censor.models import VideoVerdict
    import config

    page = visit(window, 6)
    qtbot.waitUntil(lambda: page._history_worker is not None and not busy(page))
    original, candidate = tmp_path / "ABC-123.mp4", tmp_path / "ABC-123-better.mp4"
    original.write_bytes(b"original")
    candidate.write_bytes(b"new")
    page._on_item(VideoVerdict(path=str(original)))
    rect = page.table.visualItemRect(page.table.item(0, 0))
    QTest.mouseClick(page.table.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())
    click(page.btn_pair_local)
    assert window.stack.currentIndex() == 10
    pairs = window._pages[10]
    assert pairs.list_library.get_all_paths() == [str(original)]
    pick_files(pairs, monkeypatch, candidate, side="restored")
    qtbot.waitUntil(lambda: pairs._plan is not None and not busy(pairs))
    assert pairs.btn_start.isEnabled() and pairs._plan["hashes_deferred"]
    assert pairs.pairs.item(0, 0).text() == candidate.name
    assert str(candidate) in pairs.pairs.item(0, 0).toolTip()
    assert not (config.DATA_DIR / "media_upgrades" / "latest.json").exists()
    assert pairs._prepared is None
    same = pairs._plan
    assert pairs.receive_originals([str(original)])
    assert pairs._plan is same
    reviews = []
    monkeypatch.setattr(ScrollableListDialog, "ask", lambda *a, **kw: reviews.append(kw) or False)
    click(pairs.btn_start)
    qtbot.waitUntil(lambda: bool(reviews))
    assert original.read_bytes() == b"original" and candidate.read_bytes() == b"new"
    assert not pairs._executed


def test_selected_releases_feed_a_single_batch(window, qtbot, tmp_path, monkeypatch):
    from ui.pages.censor_replace import NumberRow

    page = visit(window, 7)
    qtbot.waitUntil(lambda: not busy(page._refresh_owner))
    candidates = []
    for code in ["ABC-123", "DEF-456"]:
        source, target = tmp_path / (code + "-new.mp4"), tmp_path / (code + ".mp4")
        source.write_bytes(b"new")
        target.write_bytes(b"old")
        candidates.append(str(source))
        row = NumberRow(code, [str(target)])
        page._rows[row.key] = row
    page._fill_table()
    page.table.setFocus()
    QTest.keyClick(page.table, Qt.Key_A, Qt.ControlModifier)
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a: (candidates, ""))
    click(page.btn_import_local)
    assert window.stack.currentIndex() == 10
    pairs = window._pages[10]
    qtbot.waitUntil(lambda: pairs._plan is not None and not busy(pairs))
    assert pairs.pairs.rowCount() == 2
    assert all(row["status"] == "ready" for row in pairs._plan["rows"])


def test_nfo_bounded_preview_never_approves_partial_plan(window, qtbot, tmp_path, monkeypatch):
    page = visit(window, 13)
    first = tmp_path / "first"
    first.mkdir()
    (first / "a.ts.nfo").write_text("a.ts", encoding="utf8")
    second = tmp_path / "second"
    second.mkdir()
    original = second / "b.ts.nfo"
    original.write_text("b.ts", encoding="utf8")
    picker = page.findChild(QPushButton, "input-folders-main")
    for folder in (first, second):
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(folder))
        click(picker)
    qtbot.waitUntil(lambda: page._plan is not None and not busy(page))
    assert [row["source"] for row in page._plan] == [str(original)]
    assert page.btn_start.isEnabled()
    (second / "child").mkdir()
    click(picker)
    qtbot.waitUntil(lambda: "包含子目录" in page.status.text() and not busy(page))
    assert page._plan is None and not page.btn_start.isEnabled()
    click(page.btn_preview)
    qtbot.waitUntil(lambda: not busy(page))
    assert page.btn_start.isEnabled() and original.read_text(encoding="utf8") == "b.ts"


def test_database_browse_previews_schema_but_not_watch_history(window, qtbot, tmp_path, monkeypatch):
    page = visit(window, 14)
    db = tmp_path / "fixture.db"
    conn = sqlite3.connect(db)
    conn.executescript("CREATE TABLE Movie(id INTEGER); INSERT INTO Movie VALUES(1);")
    conn.close()
    before = db.read_bytes()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(db), ""))
    click(next(b for b in page.findChildren(QPushButton) if b.text() == "浏览"))
    qtbot.waitUntil(lambda: not busy(page))
    output = page.inspect_output.toPlainText()
    assert "Movie: 1 行" in output and "抽查" not in output
    assert db.read_bytes() == before and list(tmp_path.glob("fixture.db-*")) == []


def test_auto_cd_check_requires_review_before_merge(window, qtbot, tmp_path, monkeypatch):
    from utils.proc import creation_flags

    ffmpeg = resolve_tool("ffmpeg")
    if not ffmpeg or not resolve_tool("ffprobe"):
        pytest.skip("Requires the local FFmpeg tools")
    clips = [tmp_path / f"ABC-123-cd{n}.mp4" for n in (1, 2)]
    for path, color in zip(clips, ("blue", "yellow")):
        subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                        f"color=c={color}:s=96x64:d=4:r=5", "-c:v", "libx264", str(path)],
                       capture_output=True, check=True, timeout=15, creationflags=creation_flags())
    before = [path.read_bytes() for path in clips]
    page = visit(window, 15)
    pick_files(page, monkeypatch, *clips)
    qtbot.waitUntil(lambda: page._plan is not None and not busy(page), timeout=10000)
    assert page.btn_merge_checked.isEnabled()
    reviews = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: reviews.append(args) or QMessageBox.No)
    click(page.btn_merge_checked)
    assert reviews and "mp4" in reviews[0][2]
    assert [path.read_bytes() for path in clips] == before
    assert not list(tmp_path.glob("*合并*"))


def test_network_paths_are_rejected_without_traversal_and_large_nfo_is_manual(tmp_path):
    from utils.video_preflight import ManualPreview, direct_files
    from utils.nfo import preview_nfo_fixes

    with pytest.raises(ManualPreview, match="网络"):
        direct_files([r"\\server.invalid\share\ABC-123.mp4"], 64)
    with pytest.raises(ManualPreview, match="上限"):
        direct_files(["unused"] * 65, 64)
    for n in range(257):
        (tmp_path / str(n)).touch()
    with pytest.raises(ManualPreview, match="上限"):
        preview_nfo_fixes([tmp_path], automatic=True)
