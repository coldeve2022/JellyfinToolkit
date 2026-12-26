"""The user-facing fields, selectable columns and displayed state must agree."""
import pytest

from censor.release_filter import FilterRule
from ui.pages.censor_replace import NumberRow

KEPT = {'number','filename','files','state','lookup_status','candidates','magnets',
        'tag_cnsub','tag_leak','favorite','played'}
REMOVED = {'magnet_size','confidence','sources','searched_sources','probe_confidence',
           'visual_score','probe_elapsed','queried','elapsed','cache_hit','has_page',
           'has_uncensored','exists','no_number','tag_4k','tag_60fps'}


@pytest.fixture
def page(qapp, qtbot):
    from config import ToolkitConfig
    from ui.pages.censor_replace import CensorReplacePage
    widget=CensorReplacePage(ToolkitConfig(library_source='api', jellyfin_user_id='viewer'))
    qtbot.addWidget(widget)
    widget._clear_filters()
    yield widget
    widget.shutdown()


def test_every_retained_filter_field_is_a_configurable_column(page):
    from ui.pages.censor_replace import _COLUMN_FIELDS
    fields={page.filter_bar.field.itemData(i) for i in range(page.filter_bar.field.count())}
    assert fields == KEPT
    assert set(_COLUMN_FIELDS) == fields
    assert len(page.btn_columns.menu().actions()) == len(fields)


def test_removed_rules_are_not_loaded_or_kept_hidden(page):
    page.filter_bar.set_rules([FilterRule('files','gte','1'),FilterRule('sources','contains','old')])
    assert page.filter_bar.rules() == [FilterRule('files','gte','1')]
    assert '停用' in page.filter_bar.error.text() or '移除' in page.filter_bar.error.text()


def test_single_row_update_repairs_empty_user_state_cells(page):
    from ui.pages.censor_replace import _COLUMN_FIELDS
    row=NumberRow('ABC-123',['C:/one.mp4'])
    page._rows={row.key:row}
    page._fill_table()
    service=page._review_service()
    page._review_items={service.normalize_path(row.paths[0]):{'is_favorite':True,'played':False,'playback_ticks':12}}
    for field in ('favorite','played'):
        page.table.item(0,_COLUMN_FIELDS.index(field)).setText('')
    page._update_row_cells(row)
    assert page.table.item(0,_COLUMN_FIELDS.index('favorite')).text()=='已喜欢'
    assert page.table.item(0,_COLUMN_FIELDS.index('played')).text()=='播放中'


def test_reload_snapshot_immediately_updates_visible_state_without_rebuilding_rows(page,monkeypatch):
    from ui.pages.censor_replace import _COLUMN_FIELDS
    from utils.user_state_store import SnapshotRead
    row=NumberRow('ABC-123',['C:/one.mp4'])
    page._rows={row.key:row}
    page._fill_table()
    page.table.selectRow(0)
    service=page._review_service()
    snapshot=SnapshotRead('ready',{service.normalize_path(row.paths[0]):{'is_favorite':True,'played':True}})
    monkeypatch.setattr(service,'read_snapshot',lambda:snapshot)
    page._reload_review()
    assert page.table.item(0,_COLUMN_FIELDS.index('favorite')).text()=='已喜欢'
    assert page.table.item(0,_COLUMN_FIELDS.index('played')).text()=='已播放'
    assert page._selected_rows()==[row]


def test_missing_account_records_are_explicit_and_have_a_reason(page):
    from ui.pages.censor_replace import _COLUMN_FIELDS
    from utils.user_state_store import SnapshotRead
    page._review_snapshot=SnapshotRead('ready',{})
    page._review_items={}
    row=NumberRow('ABC-123',['C:/missing.mp4'])
    page._rows={row.key:row}
    page._fill_table()
    for field in ('favorite','played'):
        item=page.table.item(0,_COLUMN_FIELDS.index(field))
        assert item.text().strip()
        assert '未知' in item.text() or '未匹配' in item.text()
        assert '匹配' in item.toolTip()


def test_all_column_values_are_drawn_from_the_same_field_getters(page):
    from ui.pages.censor_replace import _COLUMN_FIELDS
    row=NumberRow('ABC-123',['C:/ABC-123-C.mp4','C:/ABC-123-leak.mp4'])
    page._rows={row.key:row}
    page._fill_table()
    for field in KEPT:
        col=_COLUMN_FIELDS.index(field)
        assert page.table.item(0,col) is not None
        assert page.table.item(0,col).text().strip()
    assert page.table.item(0,_COLUMN_FIELDS.index('tag_cnsub')).text()=='是'
    assert page.table.item(0,_COLUMN_FIELDS.index('tag_leak')).text()=='是'


def test_column_visibility_and_order_restore_by_field_key(page,qtbot):
    from ui.pages.censor_replace import _COLUMN_FIELDS,CensorReplacePage
    path_col=_COLUMN_FIELDS.index('filename')
    favorite_col=_COLUMN_FIELDS.index('favorite')
    page.workspace._column(path_col,True)
    page.workspace._column(favorite_col,False)
    header=page.table.horizontalHeader()
    header.moveSection(header.visualIndex(path_col),1)
    page.table.setColumnWidth(path_col,350)
    page.workspace.save()
    other=CensorReplacePage(page.cfg)
    qtbot.addWidget(other)
    assert not other.table.isColumnHidden(path_col)
    assert other.table.isColumnHidden(favorite_col)
    assert other.table.horizontalHeader().visualIndex(path_col)==1
    assert other.table.columnWidth(path_col)==350
    other.shutdown()


@pytest.mark.parametrize('status,text', [('no_user','未选账号'), ('missing','未同步'),
    ('unresolved','来源未确定'), ('invalid','状态不可读'),
    ('unsupported','状态不可读'), ('unavailable','状态不可读')])
def test_unavailable_snapshot_has_explicit_status(page, monkeypatch, status, text):
    from ui.pages.censor_replace import _COLUMN_FIELDS
    from utils.user_state_store import SnapshotRead
    row = NumberRow('ABC-123', ['C:/one.mp4'])
    page._rows = {row.key: row}
    page._fill_table()
    monkeypatch.setattr(page._review_service(), 'read_snapshot',
                        lambda: SnapshotRead(status, message='请同步当前账号'))
    page._reload_review()
    for field in ('favorite', 'played'):
        item = page.table.item(0, _COLUMN_FIELDS.index(field))
        assert item.text() == text
        assert item.toolTip() == '请同步当前账号'
    assert not page.combo_favorite.isEnabled()


def test_removed_saved_conditions_are_archived_and_cannot_filter_rows(page, qtbot):
    from ui.pages.censor_replace import CensorReplacePage
    page.workspace.state['filter_rules'] = [FilterRule('sources','contains','absent').as_dict()]
    page.workspace.state['column_filters'] = {'magnet_size': [], 'state': ['todo']}
    page.workspace.save()
    other = CensorReplacePage(page.cfg)
    qtbot.addWidget(other)
    row = NumberRow('ABC-123', ['C:/one.mp4'])
    other._rows = {row.key: row}
    other._fill_table()
    assert other._visible_rows() == [row]
    assert other._rules == []
    assert other._column_values == {'state': {'todo'}}
    other.workspace.save()
    saved = other.workspace._read()['release']
    assert saved['filter_rules'] == []
    assert saved['column_filters'] == {'state': ['todo']}
    assert saved['retired_filter_rules'][0]['field'] == 'sources'
    assert saved['retired_column_filters'] == {'magnet_size': []}
    assert '旧列筛选' in other.filter_bar.error.text()
    other.shutdown()


def test_old_eight_column_binary_layout_cannot_hide_or_relabel_new_fields(page, qtbot):
    import base64
    from PySide6.QtWidgets import QTableWidget
    from ui.pages.censor_replace import CensorReplacePage, _COLUMN_FIELDS
    old = QTableWidget(0, 8)
    qtbot.addWidget(old)
    old.setColumnHidden(4, True)  # Previously maximum magnet size, now favorite.
    page.workspace.save()
    saved = page.workspace._read()
    saved['release'].pop('column_layout')
    saved['release']['header'] = base64.b64encode(bytes(old.horizontalHeader().saveState())).decode()
    import json
    page.workspace.path.write_text(json.dumps(saved), encoding='utf-8')
    other = CensorReplacePage(page.cfg)
    qtbot.addWidget(other)
    assert other.table.columnCount() == 11
    assert not other.table.isColumnHidden(_COLUMN_FIELDS.index('favorite'))
    assert not other.table.isColumnHidden(_COLUMN_FIELDS.index('played'))
    assert other.table.isColumnHidden(_COLUMN_FIELDS.index('filename'))
    other.shutdown()


@pytest.mark.parametrize('success', [True, False])
def test_user_triggered_sync_repaints_on_success_and_retains_snapshot_on_failure(page, qtbot, monkeypatch, success):
    from ui.pages.censor_replace import _COLUMN_FIELDS
    from utils.user_state_store import SnapshotRead
    service = page._review_service()
    row = NumberRow('ABC-123', ['C:/one.mp4'])
    key = service.normalize_path(row.paths[0])
    items = {key: {'is_favorite': False, 'played': False}}
    page._rows = {row.key: row}
    page._fill_table()
    monkeypatch.setattr(service, 'read_snapshot', lambda: SnapshotRead('ready', dict(items)))
    page._reload_review()
    def refresh(should_stop=None):
        if success:
            items[key] = {'is_favorite': True, 'played': True}
        return {'ok': success, 'error': '' if success else '连接失败，保留上次快照'}
    monkeypatch.setattr(service, 'refresh', refresh)
    page.btn_sync_review.click()
    qtbot.waitUntil(lambda: page._review_worker is None, timeout=5000)
    assert page.btn_sync_review.isEnabled()
    assert page.table.item(0, _COLUMN_FIELDS.index('favorite')).text() == ('已喜欢' if success else '未喜欢')
    assert page.table.item(0, _COLUMN_FIELDS.index('played')).text() == ('已播放' if success else '未播放')
    if not success:
        assert '连接失败' in page.lbl_filter_note.text()
    from ui.services import TaskManager
    qtbot.waitUntil(lambda: not TaskManager.instance().running(page._review_owner), timeout=5000)


def test_matching_file_without_account_record_is_unknown_instead_of_false(page):
    from ui.pages.censor_replace import _COLUMN_FIELDS
    from utils.user_state_store import SnapshotRead
    row = NumberRow('ABC-123', ['C:/one.mp4'])
    page._review_items = {page._review_service().normalize_path(row.paths[0]):
                          {'is_favorite': None, 'played': None}}
    page._review_snapshot = SnapshotRead('ready', page._review_items)
    page._rows = {row.key: row}
    page._fill_table()
    for field in ('favorite', 'played'):
        item = page.table.item(0, _COLUMN_FIELDS.index(field))
        assert item.text() == '未知'
        assert '缺少明确用户记录' in item.toolTip()
