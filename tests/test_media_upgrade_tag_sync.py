"""版本替换成功后的「有码 → 无码破解」标签同步。

这一组只管标签这一件事：
- NFO 里只改状态标签，别的内容标签原样；
- 服务器只走 ``sync_state_tags``，其它元数据字段不碰；
- 改过标签之后 ``verify`` 仍能通过（Genres/Tags 按计划变化不算漂移）；
- 开关关掉时一个字节都不动；
- 服务器标签写失败不影响"文件已经换好"这个事实。
"""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace


def service(tmp_path, server=None, sync_tags=True):
    from utils.media_upgrade import MediaUpgradeService
    return MediaUpgradeService(
        SimpleNamespace(jellyfin_server='', jellyfin_api_key='',
                        sync_uncensored_tags=sync_tags),
        tmp_path / 'private', server=server)


def pair(tmp_path):
    old = tmp_path / 'library' / 'ABC-123 original.mp4'
    new = tmp_path / 'downloads' / 'ABC-123 better.mp4'
    old.parent.mkdir()
    new.parent.mkdir()
    old.write_bytes(b'old video')
    new.write_bytes(b'new video')
    return old, new


def ok_validator(_stage):
    return True, ''


class Server:
    """只实现 capture / refresh / sync_state_tags 的最小替身。"""

    def __init__(self, path):
        self.path = str(path)
        self.item_id = 'item1'
        self.metadata = {'Name': 'Original title',
                         'Genres': ['有码', '剧情'],
                         'Tags': ['有码']}
        self.users = {'u1': {'Played': True, 'PlaybackPositionTicks': 456,
                             'IsFavorite': True}}
        self.refreshes = []
        self.tag_calls = []
        self.fail_tags = False

    def capture(self, path, cancel=None):
        assert str(path) == self.path
        return {'item_id': self.item_id, 'path': self.path,
                'metadata': deepcopy(self.metadata),
                'users': deepcopy(self.users), 'inaccessible_users': []}

    def refresh(self, item_id):
        self.refreshes.append(item_id)
        return {'queued': True}

    def sync_state_tags(self, item_id, metadata):
        from utils.censor_tags import replace_state_tags

        self.tag_calls.append((item_id, deepcopy(metadata)))
        if self.fail_tags:
            raise ValueError('服务器拒绝写入')
        self.metadata = dict(metadata)
        self.metadata['Genres'] = replace_state_tags(metadata.get('Genres') or [])
        tags = metadata.get('Tags') or []
        # 原本没有 Tags 就保持为空，和本地库写入口径一致
        self.metadata['Tags'] = replace_state_tags(tags) if tags else []
        return {'Genres': self.metadata['Genres'], 'Tags': self.metadata['Tags']}


def _nfo(path: Path, *, tags='<tag>有码</tag>', genres='<genre>剧情</genre>'):
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<movie><title>T</title>{tags}{genres}</movie>', encoding='utf-8')
    return path


def test_nfo_state_tag_becomes_uncensored_and_keeps_other_tags(tmp_path):
    old, new = pair(tmp_path)
    nfo = _nfo(old.with_suffix('.nfo'))
    svc = service(tmp_path)
    prepared = svc.prepare(svc.preview([new], [old]))
    # 没配服务器时这里没有服务器元数据，计划值只保证补上目标标签；
    # NFO 自己的其它标签由 update_nfo_censor_tags 原样保留（见下面的断言）
    assert prepared['rows'][0]['tag_sync']['genres_after'] == ['无码破解']
    result = svc.execute(prepared, validator=ok_validator)

    assert result['ok'] == 1
    text = nfo.read_text(encoding='utf-8')
    assert '无码破解' in text
    assert '有码' not in text, '状态标签应被替换而不是并存'
    assert '剧情' in text, '非状态标签必须原样保留'


def test_nfo_without_state_tag_gets_one_added(tmp_path):
    old, new = pair(tmp_path)
    nfo = _nfo(old.with_suffix('.nfo'), tags='<tag>单体</tag>')
    svc = service(tmp_path)
    result = svc.execute(svc.prepare(svc.preview([new], [old])), validator=ok_validator)

    assert result['ok'] == 1
    text = nfo.read_text(encoding='utf-8')
    assert '无码破解' in text and '单体' in text


def test_server_tags_updated_through_adapter_and_verified(tmp_path):
    old, new = pair(tmp_path)
    _nfo(old.with_suffix('.nfo'))
    server = Server(old)
    svc = service(tmp_path, server=server)
    prepared = svc.prepare(svc.preview([new], [old]))
    result = svc.execute(prepared, validator=ok_validator)

    assert result['ok'] == 1 or result['needs_attention'] == 1
    assert server.tag_calls and server.tag_calls[0][0] == 'item1'
    assert '无码破解' in server.metadata['Genres']
    assert '有码' not in server.metadata['Genres']
    assert server.metadata['Name'] == 'Original title', '其它元数据字段不该被改写'
    # 改过标签之后核验仍应通过：Genres/Tags 是按快照计划变的
    assert svc.verify(prepared)['rows'][0]['status'] == 'verified'


def test_tag_sync_off_leaves_everything_untouched(tmp_path):
    old, new = pair(tmp_path)
    nfo = _nfo(old.with_suffix('.nfo'))
    before = nfo.read_bytes()
    server = Server(old)
    svc = service(tmp_path, server=server, sync_tags=False)
    result = svc.execute(svc.prepare(svc.preview([new], [old])), validator=ok_validator)

    assert result['ok'] + result['needs_attention'] == 1
    assert nfo.read_bytes() == before
    assert server.tag_calls == []


def test_server_tag_failure_keeps_replaced_file_and_reports(tmp_path):
    old, new = pair(tmp_path)
    _nfo(old.with_suffix('.nfo'))
    server = Server(old)
    server.fail_tags = True
    svc = service(tmp_path, server=server)
    result = svc.execute(svc.prepare(svc.preview([new], [old])), validator=ok_validator)

    row = result['rows'][0]
    assert old.read_bytes() == b'new video', '标签写失败不该回滚已完成的文件替换'
    assert row['tag_sync']['steps']['server'] == 'failed'
    assert '服务器拒绝写入' in row['tag_sync']['error']


def test_other_sidecar_edit_still_blocks_verification(tmp_path):
    old, new = pair(tmp_path)
    _nfo(old.with_suffix('.nfo'))
    subtitle = old.with_suffix('.srt')
    subtitle.write_text('old subtitle', encoding='utf-8')
    server = Server(old)
    svc = service(tmp_path, server=server)
    prepared = svc.prepare(svc.preview([new], [old]))
    svc.execute(prepared, validator=ok_validator)

    subtitle.write_text('edited by another app', encoding='utf-8')
    row = svc.verify(prepared)['rows'][0]
    assert row['status'] == 'needs_attention'
    assert '附属文件' in row['error'], '改过 NFO 不代表可以放过别的侧车'


def test_no_writable_target_skips_tag_sync(tmp_path):
    """既没有 NFO、也没有服务器、也没有本地库 —— 不该硬造一个标签计划。"""
    old, new = pair(tmp_path)
    svc = service(tmp_path)
    prepared = svc.prepare(svc.preview([new], [old]))
    assert prepared['rows'][0].get('tag_sync') is None
