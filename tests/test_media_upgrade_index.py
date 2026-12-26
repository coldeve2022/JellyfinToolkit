"""全库索引只建一次：这是"保存进度快照要跑一小时"的根因。

3 万条目的 Jellyfin 库，单页 500 条、单页约 3 秒 —— 每个文件都从头扫一遍
就是 63 页 / 200 秒。30 个文件 = 100 分钟。索引缓存后整批只扫一遍。
"""

from types import SimpleNamespace


def adapter(**mappings):
    from utils.media_upgrade import JellyfinInheritanceAdapter
    cfg = SimpleNamespace(jellyfin_server='http://server', jellyfin_api_key='key',
                          library_path_mappings=list(mappings.get('items') or []))
    return JellyfinInheritanceAdapter(cfg)


def fake_server(adapter, *, paths, users=('u1',), page_size_seen=None):
    """按路径列表伪造 /Items 分页与 /Users 接口，并记录请求。"""
    calls = []

    def request(method, path, body=None, *, timeout=None):
        calls.append(path)
        if path.startswith('/Items?'):
            if page_size_seen is not None:
                page_size_seen.append(path)
            if 'StartIndex=' not in path:
                # 索引漏项兜底会发一次 SearchTerm 查询；这里当作搜不到，
                # 保证"索引里的结果"才是这批测试的唯一判断依据。
                return 200, {'Items': [], 'TotalRecordCount': 0}
            start = int(path.split('StartIndex=')[1].split('&')[0])
            limit = int(path.split('Limit=')[1].split('&')[0])
            chunk = [{'Id': 'item%d' % i, 'Path': p}
                     for i, p in enumerate(paths)][start:start + limit]
            return 200, {'Items': chunk, 'TotalRecordCount': len(paths)}
        if path == '/Users':
            return 200, [{'Id': uid} for uid in users]
        item_id = path.rsplit('/', 1)[-1]
        index = int(item_id.replace('item', ''))
        return 200, {'Id': item_id, 'Path': paths[index],
                     'UserData': {'Played': False}, 'Name': 'T'}

    adapter._request = request
    return calls


def test_many_files_scan_library_only_once():
    paths = ['C:/lib/a.mp4', 'C:/lib/b.mp4', 'C:/lib/c.mp4']
    ad = adapter()
    calls = fake_server(ad, paths=paths)

    for path in paths:
        ad.capture(path)

    scans = [c for c in calls if c.startswith('/Items?')]
    assert len(scans) == 1, '三个文件只能扫一次库，否则就是按文件数重复全量扫描'


def test_invalidate_forces_rescan():
    ad = adapter()
    calls = fake_server(ad, paths=['C:/lib/a.mp4'])
    ad.capture('C:/lib/a.mp4')
    ad.invalidate_index()
    ad.capture('C:/lib/a.mp4')

    scans = [c for c in calls if c.startswith('/Items?')]
    assert len(scans) == 2, '核验/新操作开始必须重新扫库，不能沿用旧索引'


def test_paging_asks_for_big_pages_without_images():
    ad = adapter()
    seen = []
    fake_server(ad, paths=['C:/lib/a.mp4'], page_size_seen=seen)
    ad.capture('C:/lib/a.mp4')

    query = seen[0]
    assert 'Limit=1000' in query
    assert 'EnableImages=false' in query and 'EnableUserData=false' in query


def test_multiple_pages_are_all_indexed():
    paths = ['C:/lib/f%d.mp4' % i for i in range(2500)]
    ad = adapter()
    ad.index_page_size = 1000
    calls = fake_server(ad, paths=paths)
    ad.capture(paths[-1])

    scans = [c for c in calls if c.startswith('/Items?')]
    assert len(scans) == 3, '2500 条按 1000/页应为 3 页'


def test_ambiguous_path_still_refused():
    paths = ['C:/lib/a.mp4', 'C:/lib/a.mp4']
    ad = adapter()
    fake_server(ad, paths=paths)
    try:
        ad.capture('C:/lib/a.mp4')
    except ValueError as exc:
        assert '未唯一匹配' in str(exc)
    else:
        raise AssertionError('两条同路径条目必须报歧义，不能挑一个')


def test_filename_fallback_cannot_override_two_exact_index_hits():
    import pytest

    path = 'C:/lib/a.mp4'
    ad = adapter()
    ad._index = {ad._local_path(path): [('item1', path), ('item2', path)]}
    ad._lookup_by_path = lambda *args: {'item1': path}
    ad._request = lambda *args: (200, [{'Id': 'u1'}]) if args[1] == '/Users' else (
        200, {'Id': 'item1', 'Path': path, 'UserData': {}})
    with pytest.raises(ValueError, match='未唯一匹配'):
        ad.capture(path)


def test_read_batch_reuses_user_roster_but_rechecks_membership_and_live_captures():
    import pytest

    paths = [f'C:/lib/video{i}.mp4' for i in range(4)]
    ad = adapter()
    calls = fake_server(ad, paths=paths)
    with ad.batch_users():
        for path in paths:
            ad.capture(path)
    assert calls.count('/Users') == 2
    ad.capture(paths[0])
    assert calls.count('/Users') == 3

    original_request = ad._request
    with pytest.raises(ValueError, match='用户列表已变化'):
        with ad.batch_users():
            ad.capture(paths[0])
            ad._request = lambda method, path, **kw: (
                (200, [{'Id': 'new-user'}]) if path == '/Users' else original_request(method, path, **kw))
    ad._request = original_request
    ad.capture(paths[0])
    assert calls.count('/Users') == 5


def test_same_file_is_hashed_once_per_operation(tmp_path, monkeypatch):
    """预览 + 保存快照以前会把同一文件哈希 4~6 遍，几十 GB 上就是几十分钟。"""
    import utils.media_upgrade as module

    calls = {}
    real = module.file_hash

    def counting(path):
        key = str(path)
        calls[key] = calls.get(key, 0) + 1
        return real(path)

    monkeypatch.setattr(module, "file_hash", counting)

    old = tmp_path / "library" / "ABC-123 original.mp4"
    new = tmp_path / "downloads" / "ABC-123 better.mp4"
    old.parent.mkdir()
    new.parent.mkdir()
    old.write_bytes(b"old video")
    new.write_bytes(b"new video")

    svc = module.MediaUpgradeService(
        SimpleNamespace(jellyfin_server="", jellyfin_api_key="",
                        sync_uncensored_tags=False),
        tmp_path / "private")
    prepared = svc.prepare(svc.preview([new], [old]), log=lambda *_: None)
    assert prepared["rows"]

    for path, count in calls.items():
        assert count == 1, f"{path} 被哈希了 {count} 次，缓存没生效"


def test_index_query_skips_non_video_items():
    """全库 3 万条里视频只占一半，不限定类型就是白扫一半的页。"""
    ad = adapter()
    seen = []
    fake_server(ad, paths=['C:/lib/a.mp4'], page_size_seen=seen)
    ad.capture('C:/lib/a.mp4')

    query = seen[0]
    assert 'IncludeItemTypes=' in query
    assert 'Movie' in query


def test_index_page_retries_once_with_long_timeout():
    """服务器扫库/转码时单页可能 40 秒以上；一次超时不该让整批替换全判失败。"""
    ad = adapter()
    seen = {'calls': 0, 'timeouts': []}

    def flaky(method, path, body=None, *, timeout=None):
        seen['calls'] += 1
        seen['timeouts'].append(timeout)
        if seen['calls'] == 1:
            raise ValueError('服务器传输失败；连接细节未写入快照')
        return 200, {'Items': [], 'TotalRecordCount': 0}

    ad._request = flaky
    assert ad._build_index() == {}
    assert seen['calls'] == 2, '超时后必须重试一次'
    assert all(t == 90 for t in seen['timeouts']), '索引分页要用长超时，不能用默认 20 秒'


def test_index_page_gives_up_after_two_failures():
    """重试一次仍失败才报错，且错误信息保持原样。"""
    ad = adapter()

    def always_fail(method, path, body=None, *, timeout=None):
        raise ValueError('服务器传输失败；连接细节未写入快照')

    ad._request = always_fail
    try:
        ad._build_index()
    except ValueError as exc:
        assert '服务器传输失败' in str(exc)
    else:
        raise AssertionError('两次都失败必须抛错，不能静默返回空索引')


def test_index_miss_falls_back_to_filename_lookup():
    """分页索引偶发漏条目时，按文件名补查一次，路径相等才认。"""
    ad = adapter()
    path = 'C:/lib/[NHDTB-79006] 敏感/NHDTB-79006.mp4'

    def fake(method, p, body=None, *, timeout=None):
        if p.startswith('/Items?') and 'SearchTerm=' not in p:
            return 200, {'Items': [], 'TotalRecordCount': 0}      # 索引漏了这一条
        if p.startswith('/Items?'):
            return 200, {'Items': [{'Id': 'item9', 'Path': path}], 'TotalRecordCount': 1}
        if p == '/Users':
            return 200, [{'Id': 'u1'}]
        if p.startswith('/Users/u1/Items/item9'):
            return 200, {'Id': 'item9', 'Path': path, 'UserData': {'Played': False}}
        raise AssertionError('意外请求: ' + p)

    ad._request = fake
    snap = ad.capture(path)
    assert snap['item_id'] == 'item9'
    assert snap['path'] == path


def test_fallback_still_refuses_different_path():
    """兜底只按路径认；搜到的条目路径不同就必须继续拒绝，不能按番号猜。"""
    ad = adapter()
    path = 'C:/lib/a.mp4'
    other = 'C:/other/a.mp4'

    def fake(method, p, body=None, *, timeout=None):
        if p.startswith('/Items?') and 'SearchTerm=' not in p:
            return 200, {'Items': [], 'TotalRecordCount': 0}
        if p.startswith('/Items?'):
            return 200, {'Items': [{'Id': 'itemX', 'Path': other}], 'TotalRecordCount': 1}
        raise AssertionError('不该走到用户查询: ' + p)

    ad._request = fake
    try:
        ad.capture(path)
    except ValueError as exc:
        assert '未唯一匹配' in str(exc)
    else:
        raise AssertionError('路径不同的条目必须拒绝')
