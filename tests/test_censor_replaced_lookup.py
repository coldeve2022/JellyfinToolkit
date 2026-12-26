"""「找出已替换的文件」：把 Lada 破解/覆盖后的旧标记一次性处理掉。

用户的实际处境：几十个视频换成了无码版，检测页里还挂着当时手动打的「有码」，
一个个去改不现实。人工标记按文件版本绑定，所以只要找出"文件变了"的那批、
强制重扫一次，旧标记就会自然失效。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from censor import CensorState  # noqa: E402


@pytest.fixture
def page(qapp, monkeypatch):
    import ui.pages.censorship as module
    from config import ToolkitConfig

    created = module.CensorshipPage(ToolkitConfig())
    yield created
    created.shutdown()


def _wait(qtbot, page):
    from ui.services import busy
    qtbot.waitUntil(lambda: not busy(page), timeout=15000)


def test_replaced_files_offer_rescan_of_just_those(page, qtbot, monkeypatch):
    import ui.widgets as widgets

    changed = [
        {'path': r'F:\media\ABC-123.mp4', 'state': CensorState.CENSORED.value},
        {'path': r'F:\media\DEF-456.mp4', 'state': CensorState.CENSORED.value},
    ]
    page._service.store.stale_probes = lambda **kwargs: {
        'changed': changed, 'missing': 2, 'unknown': 0, 'scanned': 40}

    asked = {}

    def fake_ask(parent=None, **kwargs):
        asked.update(kwargs)
        return True

    monkeypatch.setattr(widgets.ScrollableListDialog, 'ask', fake_ask)
    scanned = []
    monkeypatch.setattr(page, '_start_scan', lambda paths, **kw: scanned.append((paths, kw)))

    page._find_replaced()
    _wait(qtbot, page)

    assert '2 个视频' in asked['headline']
    assert len(asked['lines']) == 2 and '有码' in asked['lines'][0]
    assert '2 个文件已不在原位置' in asked['notes']
    assert scanned == [([item['path'] for item in changed], {'force': True})]


def test_declining_keeps_records_untouched(page, qtbot, monkeypatch):
    import ui.widgets as widgets

    page._service.store.stale_probes = lambda **kwargs: {
        'changed': [{'path': r'F:\media\ABC-123.mp4', 'state': CensorState.CENSORED.value}],
        'missing': 0, 'unknown': 0, 'scanned': 1}
    monkeypatch.setattr(widgets.ScrollableListDialog, 'ask', lambda *a, **k: False)
    scanned = []
    monkeypatch.setattr(page, '_start_scan', lambda paths, **kw: scanned.append(paths))

    page._find_replaced()
    _wait(qtbot, page)

    assert scanned == []
    assert '已取消' in page._stats_label.text()


def test_nothing_replaced_says_so_instead_of_opening_dialog(page, qtbot, monkeypatch):
    import ui.widgets as widgets

    page._service.store.stale_probes = lambda **kwargs: {
        'changed': [], 'missing': 0, 'unknown': 0, 'scanned': 12}
    monkeypatch.setattr(widgets.ScrollableListDialog, 'ask',
                        lambda *a, **k: pytest.fail('没有变化时不该弹确认框'))

    page._find_replaced()
    _wait(qtbot, page)

    assert '比对 12 条记录' in page._stats_label.text()
