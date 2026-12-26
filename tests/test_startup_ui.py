"""Offscreen regressions for construction, navigation and tool discovery."""

import pytest
from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QPushButton, QWidget

from config import ToolkitConfig


@pytest.fixture
def cfg(monkeypatch):
    from utils import library_source

    monkeypatch.setattr(library_source, "describe", lambda *_: "测试数据源")
    return ToolkitConfig(library_source="api", censor_sync_nfo=False, censor_sync_jellyfin=False)


def test_file_input_never_shows_standalone_buttons(qapp, qtbot):
    from ui.widgets import FileInputActions

    shown = []

    class Observer(QObject):
        def eventFilter(self, obj, event):
            if event.type() == QEvent.Show and isinstance(obj, QPushButton) and obj.isWindow():
                shown.append(obj.objectName())
            return False

    owner = QWidget()
    qtbot.addWidget(owner)
    observer = Observer()
    qapp.installEventFilter(observer)
    try:
        actions = FileInputActions(owner, lambda paths: None)
        only_dirs = FileInputActions(owner, lambda paths: None, files=False)
        owner.show()
        qapp.processEvents()
        assert actions.files_button.isVisible() and actions.folders_button.isVisible()
        assert not only_dirs.files_button.isVisible() and only_dirs.folders_button.isVisible()
        assert not shown
    finally:
        qapp.removeEventFilter(observer)


def test_no_disk_wide_search_on_page_creation_or_config_refresh(qapp, qtbot, cfg, monkeypatch):
    from ui.pages.lada import LadaPage
    from ui.pages.settings import SettingsPage
    from ui.pages.subtitle_gen import SubtitleGenPage
    from utils import lada_tool, whisper_tool

    calls = []
    monkeypatch.setattr(whisper_tool, "search_infer_exe", lambda *a, **k: calls.append("infer") or {"path": None})
    monkeypatch.setattr(lada_tool, "search_lada_cli", lambda *a, **k: calls.append("lada") or {"path": None})
    for page_type in (LadaPage, SubtitleGenPage, SettingsPage):
        page = page_type(cfg)
        qtbot.addWidget(page)
        if isinstance(page, SettingsPage):
            page._refresh_ext_tools()
        else:
            page._refresh_tool_status()
            page.tool_options = {"--old"}
            page.input_tool.setText("different.exe")
            assert not page.tool_options
    assert not calls


def test_missing_ffmpeg_keeps_window_usable_without_modal(qapp, qtbot, cfg, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from ui.main_window import MainWindow
    from utils import tools

    warnings = []
    monkeypatch.setattr(tools, "resolve_tool", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a))
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    assert not warnings
    assert "FFmpeg" in window.tool_notice.text()
    assert not window.tool_notice.isHidden()


def test_onboarding_does_not_claim_unverified_ffmpeg_ready(qapp, qtbot, cfg, monkeypatch):
    from ui.pages.onboarding import OnboardingPage
    from utils import tools

    monkeypatch.setattr(tools, "resolve_tool", lambda tool: "dummy.exe" if tool == "ffmpeg" else None)
    page = OnboardingPage(cfg)
    qtbot.addWidget(page)
    assert "未验证" in page.connection.text()
    assert "ffprobe" in page.connection.text()
    assert "FFmpeg已就绪" not in page.connection.text()


def test_browser_registration_never_probes_proxy_ports(qapp, monkeypatch, cfg):
    from censor.releases import transport
    from ui import supjav_browser as browser

    calls = []
    monkeypatch.setattr(transport, "detect_proxy", lambda *args: calls.append(args) or "http://localhost:1")
    monkeypatch.setattr(ToolkitConfig, "load", lambda: cfg)
    monkeypatch.setenv("JELLYFIN_TOOLKIT_OFFLINE", "1")
    monkeypatch.delenv("QTWEBENGINE_CHROMIUM_FLAGS", raising=False)
    session = browser.SupjavBrowserSession()
    try:
        browser._configure_webengine()
        monkeypatch.delenv("JELLYFIN_TOOLKIT_OFFLINE")
        assert not calls
        browser._configure_webengine()
        browser._configure_webengine()
        assert len(calls) == 1
    finally:
        session.dispose()


@pytest.mark.parametrize("guided", [False, True])
def test_only_first_page_and_passive_listeners_build_before_first_navigation(qapp, qtbot, cfg, guided):
    from main import _register_pages, PAGE_SPECS
    from ui.main_window import MainWindow
    from PySide6.QtWidgets import QScrollArea

    cfg.onboarding_done = guided
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    _register_pages(window, cfg)
    assert window.stack.currentIndex() == int(guided)
    assert window.stack.count() == len(PAGE_SPECS)
    loaded = set(range(window.stack.count())) - set(window._page_factories)
    assert loaded == {int(guided), 6, 7}
    for index, (_, name) in enumerate(PAGE_SPECS):
        page = window.ensure_page(index)
        assert type(page).__name__ == name
        assert window.ensure_page(index) is page
        if name in {"InsightPage", "SettingsPage", "MergePage"}:
            assert not any(area.widget() is page for area in window.stack.widget(index).findChildren(QScrollArea))
    assert not window._page_factories
    window.close()


def test_transfer_constructs_target_before_delivery_and_only_once(qapp, qtbot, cfg, monkeypatch):
    from main import _register_pages
    from ui.main_window import MainWindow
    from ui.pages.replace import ReplacePage
    from ui.pages.subtitle_gen import SubtitleGenPage
    from ui.services import events

    delivered = []
    for page, method in [(ReplacePage, "receive_originals"), (SubtitleGenPage, "_add_paths")]:
        monkeypatch.setattr(page, method, lambda self, paths: delivered.append((self, paths)))
    window = MainWindow(cfg)
    qtbot.addWidget(window)
    _register_pages(window, cfg)
    assert {9, 10}.issubset(window._page_factories)
    events.subtitle_ready.emit(["one"])
    assert window.stack.currentIndex() == 9
    events.media_upgrade_requested.emit(["two"])
    assert window.stack.currentIndex() == 10
    events.subtitle_ready.emit(["three"])
    assert delivered == [(window._pages[9], ["one"]), (window._pages[10], ["two"]),
                         (window._pages[9], ["three"])]
    window.close()
    events.subtitle_ready.emit(["closing"])
    assert len(delivered) == 3


def test_transfer_disconnects_when_window_or_sender_is_destroyed(qapp):
    from main import _connect_transfer
    from PySide6.QtCore import Signal

    class Sender(QObject):
        files = Signal(list)

    class Window(QObject):
        def goto_label(self, label):
            pass

    class Page:
        def receive(self, paths):
            seen.append(paths)

    sender = Sender()
    seen = []
    for n in range(3):
        window = Window()
        _connect_transfer(window, sender.files, "批量生成字幕", "receive", Page())
        sender.files.emit([n])
        if n == 2:
            sender.deleteLater()
            qapp.sendPostedEvents(None, QEvent.DeferredDelete)
        window.deleteLater()
        qapp.sendPostedEvents(None, QEvent.DeferredDelete)
    assert seen == [[0], [1], [2]]


def test_failed_page_is_retryable_without_changing_indices(qapp, qtbot, cfg, monkeypatch):
    import sys
    from ui.main_window import MainWindow

    logged = []
    monkeypatch.setattr(sys, "excepthook", lambda kind, value, tb: logged.append(str(value)))
    attempts = []

    def create():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("fixture failure")
        return QWidget()

    window = MainWindow(cfg)
    qtbot.addWidget(window)
    window.register_factory(create)
    window.register_factory(QWidget)
    window._navigate(0)
    assert logged == ["fixture failure"]
    assert "加载失败" in window.statusBar().currentMessage()
    window._navigate(1)
    second = window._pages[1]
    window._navigate(0)
    assert len(attempts) == 2
    assert not window._page_factories
    assert window.stack.count() == 2
    assert window._pages[1] is second


@pytest.mark.parametrize("stale", [False, True])
def test_automatic_tool_search_runs_off_thread_and_ignores_changed_input(
    qapp, qtbot, cfg, tmp_path, monkeypatch, stale
):
    import threading

    from ui.pages.lada import LadaPage
    from ui.services import busy
    from utils import lada_tool

    gate = threading.Event()
    found = tmp_path / "lada-cli.exe"
    found.touch()
    threads = []

    def discover(_, **kwargs):
        threads.append(threading.get_ident())
        gate.wait(3)
        return found

    monkeypatch.setattr(lada_tool, "find_lada_cli", discover)
    page = LadaPage(cfg)
    qtbot.addWidget(page)
    resumed = []
    try:
        assert page._tool.for_action(lambda: resumed.append(page._tool.current())) is None
        qtbot.waitUntil(lambda: bool(threads))
        assert threads[0] != threading.get_ident()
        if stale:
            page.input_tool.setText("changed.exe")
    finally:
        gate.set()
    qtbot.waitUntil(lambda: not busy(page))
    if not stale:
        qtbot.waitUntil(lambda: bool(resumed))
    assert resumed == ([] if stale else [found])
    assert cfg.lada_cli_path == ""


def test_invalid_user_config_is_visible_and_never_overwritten(qapp, qtbot, cfg, monkeypatch):
    import config
    from ui.main_window import MainWindow
    from ui.pages.settings import SettingsPage
    from PySide6.QtWidgets import QMessageBox

    original = b"{ broken"
    config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.CONFIG_FILE.write_bytes(original)
    damaged = ToolkitConfig.load()
    window = MainWindow(damaged)
    qtbot.addWidget(window)
    assert "只读" in window.config_notice.text()
    assert str(config.CONFIG_FILE) in window.config_notice.toolTip()
    warnings = []
    successes = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    monkeypatch.setattr(QMessageBox, "information", lambda *args: successes.append(args))
    settings = SettingsPage(damaged)
    qtbot.addWidget(settings)
    settings._save()
    assert warnings and "未保存" in warnings[0][1]
    assert not successes
    damaged.onboarding_done = True
    assert window.close()
    assert config.CONFIG_FILE.read_bytes() == original


def test_ffmpeg_draft_probe_does_not_reconfigure_other_pages(qapp, qtbot, cfg, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QFileDialog, QMessageBox
    from ui.pages.settings import SettingsPage
    from utils import tools

    draft = tmp_path / "ffmpeg.exe"
    draft.touch()
    draft.chmod(0o755)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a: (str(draft), ""))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    monkeypatch.setattr(tools, "configure_tools", lambda *a, **kw: pytest.fail("global mutation"))
    tested = []
    monkeypatch.setattr(tools, "probe_hardware", lambda path, **k: tested.append(path) or {"error": "failed"})
    page = SettingsPage(cfg)
    qtbot.addWidget(page)
    page._background = lambda title, work, display: display(work(lambda: False))
    page.input_codec.setEditText("custom")
    page._browse_ffmpeg()
    page._probe_hardware()
    assert tested == [str(draft)]
    assert page.input_codec.currentText() == "custom"
    assert "未保存" in page.lbl_tool_status.text()
