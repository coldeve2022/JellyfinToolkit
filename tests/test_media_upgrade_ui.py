from copy import deepcopy
from pathlib import Path

from config import ToolkitConfig


def wait_page(qtbot, page):
    from ui.services import busy
    qtbot.waitUntil(lambda: not busy(page), timeout=5000)


def test_receive_originals_only_queues_in_generic_mode(qapp, qtbot, tmp_path, monkeypatch):
    from ui.pages.replace import ReplacePage
    page = ReplacePage(ToolkitConfig()); qtbot.addWidget(page)
    original = tmp_path / 'ABC-123.mp4'; original.write_bytes(b'old')
    page.receive_originals([str(original)])
    assert page.match_mode.currentData() == 'upgrade'
    assert page.list_library.get_all_paths() == [str(original)]
    assert page.list_restored.count() == 0 and page._plan is None
    assert not page.btn_start.isEnabled() and original.read_bytes() == b'old'


def test_generic_review_prepares_in_background_and_config_invalidates_snapshot(qapp, qtbot, tmp_path, monkeypatch):
    import ui.pages.replace as module
    from ui.services import events
    calls = []
    class Service:
        def __init__(self, cfg, data_dir=None):
            self.cfg = deepcopy(cfg)
        def preview(self, candidates, originals, cancel=None, *, hash_files=True):
            assert not hash_files
            calls.append('preview')
            return {'rows': [{'source': candidates[0], 'target': originals[0], 'identifier': 'ABC-123', 'status': 'ready', 'candidates': [originals[0]], 'inheritance_summary': 'local'}]}
        def prepare(self, plan, cancel=None, log=print):
            calls.append('prepare'); return dict(plan, snapshot_id='a'*32, snapshot_path=str(tmp_path / 'fixture.json'), snapshot_sha256='hash')
        def execute(self, *args, **kwargs):
            calls.append('execute'); raise AssertionError('prepare must never execute')
    monkeypatch.setattr(module, 'MediaUpgradeService', Service)
    def decline(*args, **kwargs):
        calls.append('review')
        return False
    monkeypatch.setattr(module.ScrollableListDialog, 'ask', decline)
    page = module.ReplacePage(ToolkitConfig()); qtbot.addWidget(page)
    original = tmp_path / 'ABC-123 original.mp4'; candidate = tmp_path / 'ABC-123 better.mp4'
    original.write_bytes(b'old'); candidate.write_bytes(b'new')
    page.receive_originals([str(original)]); page._add_to_restored([str(candidate)])
    page._preview(); wait_page(qtbot, page)
    assert calls == ['preview'] and page.btn_start.isEnabled()
    page._start()
    qtbot.waitUntil(lambda: calls == ['preview', 'prepare', 'review'], timeout=5000)
    assert page.btn_start.isEnabled()
    assert page.pairs.columnCount() >= 5
    events.config_changed.emit()
    assert page._prepared is None and not page.btn_start.isEnabled()
    assert original.read_bytes() == b'old'


def test_generic_worker_does_not_call_legacy_metadata_updater(qapp, qtbot, monkeypatch, tmp_path):
    import ui.pages.replace as module
    calls = []
    class Service:
        def __init__(self, cfg, data_dir=None): pass
        def execute(self, prepared, cancel=None, log=print):
            calls.append('generic'); return {'ok': 0, 'fail': 0, 'needs_attention': 1, 'rows': [], 'operations': []}
    monkeypatch.setattr(module, 'MediaUpgradeService', Service)
    monkeypatch.setattr(module.ReplaceWorker, '_sync_censor_metadata', lambda *a: calls.append('legacy'))
    worker = module.UpgradeWorker(ToolkitConfig(), tmp_path, 'execute', {'rows': []})
    with qtbot.waitSignal(worker.finished, timeout=5000):
        worker.start()
    assert calls == ['generic']


def test_generic_nav_label_and_main_transfer_wiring(qapp, qtbot, monkeypatch):
    import main
    from ui.main_window import MainWindow
    from ui.services import events
    assert MainWindow.NAV_ITEMS[10][1] == '视频版本管理'
    seen = []
    class Page:
        def receive_originals(self, paths): seen.append(paths)
    class Window:
        def _navigate(self, index): seen.append(index)
    callback = main._wire_media_upgrades(Window(), Page())
    try:
        events.media_upgrade_requested.emit(['fixture.mp4'])
        assert seen == [['fixture.mp4'], 10]
    finally:
        events.media_upgrade_requested.disconnect(callback)


def test_generic_confirm_defaults_to_no_and_never_executes_on_decline(qapp, qtbot, monkeypatch):
    """确认框点取消就绝不执行 —— 现在走的是自定义对话框，不是 QMessageBox。"""
    import ui.pages.replace as module
    page = module.ReplacePage(ToolkitConfig()); qtbot.addWidget(page)
    page._prepared = {'rows': [{'source': 'candidate.mp4', 'target': 'original.mp4', 'status': 'ready'}]}
    page._prepared_context = page._context()
    calls = []

    def decline(*args, **kwargs):
        calls.append(('declined', kwargs.get('headline')))
        return False

    monkeypatch.setattr(module.ScrollableListDialog, 'ask', decline)
    monkeypatch.setattr(page, '_run_upgrade', lambda *a: calls.append('executed'))
    page._start()

    assert len(calls) == 1 and calls[0][0] == 'declined'
    assert '1 个文件' in calls[0][1]


def test_execute_reports_mutations_even_when_latest_reference_cannot_be_saved(qapp, qtbot, monkeypatch, tmp_path):
    import ui.pages.replace as module
    class Service:
        def __init__(self, cfg, data_dir=None): pass
        def execute(self, prepared, cancel=None, log=print):
            return {'ok': 1, 'rows': [], 'operations': [{'target': 'fixture.mp4', 'ok': True}]}
    def denied(*args): raise OSError('fixture permission denied')
    monkeypatch.setattr(module, 'MediaUpgradeService', Service)
    monkeypatch.setattr(module, '_save_upgrade_reference', denied)
    worker = module.UpgradeWorker(ToolkitConfig(), tmp_path, 'execute', {})
    seen = []; worker.result.connect(seen.append)
    with qtbot.waitSignal(worker.finished, timeout=5000):
        worker.start()
    assert seen and seen[0]['operations'][0]['target'] == 'fixture.mp4'


def test_saved_snapshot_reload_is_verify_only(qapp, qtbot, tmp_path):
    from ui.pages.replace import ReplacePage
    cfg = ToolkitConfig(jellyfin_server='', jellyfin_api_key='')
    page = ReplacePage(cfg); qtbot.addWidget(page)
    original = tmp_path / 'ABC-123 original.mp4'; candidate = tmp_path / 'ABC-123 higher.mp4'
    original.write_bytes(b'old'); candidate.write_bytes(b'new')
    page.receive_originals([str(original)]); page._add_to_restored([str(candidate)])
    page._preview(); wait_page(qtbot, page)
    page._prepare_upgrade(); wait_page(qtbot, page)
    assert page._prepared and page.btn_start.isEnabled()
    other = ReplacePage(cfg); qtbot.addWidget(other)
    other._reload_upgrade(); wait_page(qtbot, other)
    assert other._prepared['snapshot_id'] == page._prepared['snapshot_id']
    assert other.btn_verify.isEnabled() and not other.btn_start.isEnabled()
    assert original.read_bytes() == b'old' and candidate.read_bytes() == b'new'


def test_stale_preview_result_is_discarded_after_configuration_change(qapp, qtbot):
    from ui.pages.replace import ReplacePage
    from ui.services import events
    page = ReplacePage(ToolkitConfig()); qtbot.addWidget(page)
    context = page._context()
    events.config_changed.emit()
    page._upgrade_result('preview', {'rows': [{'status': 'ready', 'source': 'a', 'target': 'b'}]}, context)
    assert page._plan is None and page.pairs.rowCount() == 0


def test_confirm_dialog_height_does_not_grow_with_rows(qapp):
    """几十条时确认框必须还能点到按钮 —— 高度不能跟着条数涨。

    原来确认框是 QMessageBox 正文拼满全路径，条目一多窗口比屏幕还高，
    底下的按钮直接被顶出去，整批没法确认。
    """
    from ui.widgets import ScrollableListDialog

    rows = [{'source': f'C:/lib/f{i}.mp4', 'target': f'C:/media/g{i}.mp4'}
            for i in range(80)]
    small = ScrollableListDialog(None, title='t', headline='h', rows=rows[:1])
    large = ScrollableListDialog(None, title='t', headline='h', rows=rows)
    assert large.sizeHint().height() == small.sizeHint().height()
    assert large.sizeHint().height() < 800, '确认框不该高过屏幕'


def test_confirm_lines_show_file_names_not_full_paths(qapp):
    from ui.widgets import confirm_lines

    rows = [{'source': 'C:/very/long/library/path/a.mp4',
             'target': 'D:/another/place/b.mp4'}]
    assert confirm_lines(rows) == ['a.mp4  →  b.mp4']
