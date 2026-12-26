"""Run GUI + urllib + real temporary files against a disposable loopback library."""

from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from PySide6.QtWidgets import QMessageBox

import config
from main import _register_pages
from tests.test_round2_shell import nav, click
from ui.main_window import MainWindow
from ui.services import TaskManager, busy
from utils import jellyfin_api, library_api
from workers.jellyfin_sync import latest_backup_path


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    folder = tmp_path / "试验片库 A"
    folder.mkdir()
    items = {}
    for index in range(3):
        name = f"REG-{200+index}"
        path = folder / (name + ".mp4")
        path.write_bytes(b"fixture")
        item_id = "item-" + str(index)
        items[item_id] = dict(Id=item_id, Path=str(path), Type="Movie", Name=name,
                              Tags=["keep", "发行:fixture"], Genres=["系列:sample", "real"],
                              UserData={"PlayCount": 0, "IsFavorite": False, "Played": False})
    state = SimpleNamespace(items=items, posts=[], reads=[], cap=1, ignore=False, bad_page=None,
                            product="Jellyfin Server")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, data, status=200):
            raw = json.dumps(data, ensure_ascii=False).encode() if data is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            parts = urlsplit(self.path)
            path = parts.path
            if path != "/System/Info/Public" and self.headers.get("X-Emby-Token") != "demo":
                return self.reply(None, 401)
            if path in ("/System/Info/Public", "/System/Info"):
                return self.reply({"ProductName": state.product, "ServerName": "Fixture", "Version": "1"})
            if path == "/Users":
                return self.reply([dict(Id="u", Name="Test", Policy=dict(IsAdministrator=True))])
            if path == "/Library/VirtualFolders":
                return self.reply([dict(ItemId="movies", Name="Demo", Locations=[str(folder)])])
            if path in ("/Items", "/Users/u/Items"):
                start = int(parse_qs(parts.query)["startIndex"][0])
                state.reads.append((path, start))
                page = list(items.values())[start:start+state.cap]
                if start and state.bad_page:
                    page = [] if state.bad_page == "empty" else [next(iter(items.values()))]
                return self.reply(dict(Items=page, TotalRecordCount=len(items)))
            if path.startswith("/Users/u/Items/"):
                return self.reply(items[path.rsplit("/", 1)[1]])
            self.reply(None, 404)

        def do_POST(self):
            if self.headers.get("X-Emby-Token") != "demo":
                return self.reply(None, 401)
            if self.path == "/Library/Refresh":
                return self.reply(None, 202)
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            body = json.loads(raw)
            state.posts.append(body)
            if not state.ignore:
                items[self.path.rsplit("/", 1)[1]].update(body)
            self.reply(None, 204)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=httpd.serve_forever, kwargs=dict(poll_interval=.01), daemon=True)
    thread.start()
    try:
        state.url = f"http://127.0.0.1:{httpd.server_port}"
        yield state
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)


@pytest.fixture
def host(local, monkeypatch, qtbot):
    cfg = config.ToolkitConfig(library_source="api", ai_enabled=False, reduce_motion=True,
        censor_sync_jellyfin=False, censor_sync_nfo=False, release_enabled=False)
    w = MainWindow(cfg)
    qtbot.addWidget(w)
    _register_pages(w, cfg)
    w.resize(1100, 720)
    w.show()
    messages = []
    for kind in ("warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, kind, lambda _, title, text, *a: messages.append((title, text)))
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.Yes)
    monkeypatch.setattr("ui.widgets.ScrollableListDialog.ask", lambda *a, **kw: True)
    page = nav(w, 17)
    page.input_jf_server.setText(local.url)
    page.input_jf_key.setText("demo")

    def run(control, owner=page):
        click(control)
        qtbot.waitUntil(lambda: not busy(owner), timeout=8000)

    yield w, page, run, messages
    w.close()


@pytest.mark.parametrize("product", ["Jellyfin Server", "Emby Server"])
def test_settings_to_scanned_scope_with_server_side_page_limit(local, host, qtbot, product):
    local.product = product
    w, page, run, messages = host
    page.input_jf_key.setText("wrong")
    run(page.btn_jf_test)
    assert TaskManager.instance().records[-1]["status"] == "failed"
    assert not page.combo_user.currentData()
    page.input_jf_key.setText("demo")
    run(page.btn_jf_test)
    assert page.combo_user.currentData() == "u"
    click(page.btn_scope)
    bar = w.scope_bar
    qtbot.waitUntil(lambda: bar._dialog is not None and not busy(bar) and bar.library_list.count() == 1)
    click(bar.scan_button)
    qtbot.waitUntil(lambda: w.stack.currentIndex() == 1 and not busy(w._pages[1]))
    assert {item.id for item in w._pages[1].items} == set(local.items)
    assert [i for route, i in local.reads if route == "/Users/u/Items"] == [0, 1, 2]
    assert config.ToolkitConfig.load().jellyfin_user_id == "u" and not local.posts


@pytest.mark.parametrize("failure", ["empty", "repeat"])
def test_incomplete_listing_cannot_become_reviewable(local, failure):
    local.bad_page = failure
    with pytest.raises(library_api.LibraryApiError):
        list(library_api._iter_pages(local.url, "demo", "u"))
    with pytest.raises(jellyfin_api.JellyfinError):
        jellyfin_api.scan_dirty(local.url, "demo")
    assert not local.posts


def test_settings_clean_confirm_read_back_and_restore_preserves_later_metadata(local, host):
    w, page, run, messages = host
    click(page.maintenance.toggle)
    run(page.btn_jf_preview)
    assert not local.posts and len(page._jf_plan) == 3
    run(page.btn_jf_clean)
    assert all(row["Tags"] == ["keep"] and row["Genres"] == ["real"] for row in local.items.values())
    assert all("UserData" not in row for row in local.posts)
    assert messages[-1][0] == "同步完成"
    for row in local.items.values():
        row["Tags"].append("later")
    run(page.btn_jf_restore)
    assert messages[-1][0] == "恢复完成"
    assert len(local.posts) == 6
    assert all(row["Tags"] == ["keep", "later", "发行:fixture"] for row in local.items.values())
    assert all(row["Genres"] == ["real", "系列:sample"] for row in local.items.values())


def test_http_204_without_persistence_reaches_ui_and_task_history_as_failure(local, host):
    local.cap = 3
    local.ignore = True
    w, page, run, messages = host
    click(page.maintenance.toggle)
    run(page.btn_jf_preview)
    before = deepcopy(local.items)
    run(page.btn_jf_clean)
    assert local.posts and local.items == before
    assert messages[-1][0] == "同步失败"
    assert TaskManager.instance().records[-1]["status"] == "failed"
    backup = jellyfin_api.load_dirty_backup(latest_backup_path(local.url), local.url)
    assert all(row["status"] == "uncertain" for row in backup)


def test_automation_review_single_backup_undo_and_failed_apply(local, host, qtbot):
    from utils.library_source import discover_scopes

    local.cap = 3
    w, page, run, messages = host
    run(page.btn_jf_test)
    click(page.btn_scope)
    bar = w.scope_bar
    qtbot.waitUntil(lambda: bar._dialog is not None and not busy(bar) and bar.library_list.count() == 1)
    click(bar.scan_button)
    qtbot.waitUntil(lambda: w.stack.currentIndex() == 1 and not busy(w._pages[1]))
    assert discover_scopes(w.cfg)
    audit = nav(w, 16)
    click(audit.cb_jellyfin)
    assert audit.cb_jellyfin.isChecked()
    run(audit.btn_audit, audit)
    assert audit._preview_plan and not local.posts, audit.report_box.toPlainText()
    assert "REG-200" in audit.report_box.toPlainText() and "发行:fixture" in audit.report_box.toPlainText()
    run(audit.btn_run, audit)
    assert len(local.posts) == 3 and not audit._preview_plan, audit.report_box.toPlainText()
    assert "成功 3" in audit.report_box.toPlainText()
    assert len(jellyfin_api.load_dirty_backup(latest_backup_path(local.url), local.url)) == 3
    nav(w, 17)
    click(page.maintenance.toggle)
    run(page.btn_jf_restore)
    assert all("发行:fixture" in row["Tags"] for row in local.items.values())
    local.ignore = True
    nav(w, 16)
    run(audit.btn_audit, audit)
    run(audit.btn_run, audit)
    applied = next(row for row in reversed(TaskManager.instance().records)
                   if row["title"] == "执行已审核自动化计划")
    assert applied["status"] == "failed"
    assert "失败" in audit.report_box.toPlainText() and not audit._preview_plan
    qtbot.waitUntil(lambda: not TaskManager.instance().running())
