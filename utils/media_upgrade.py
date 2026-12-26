"""Preplanned local version upgrades with durable, private inheritance snapshots.

No retrieval, server database edits, guessed ItemIds, or playback session reporting.
The REST adapter deliberately reports metadata/UserData drift for manual review:
Jellyfin versions do not share a reliable writable all-user resume-state API.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from time import perf_counter
import uuid
from urllib.parse import urlencode, quote, urlsplit, urlunsplit

from utils.file_ops import OperationJournal, file_hash, path_key
from utils.replacement import (execute_replacements, mark_duplicate_targets, preview_release_replacements,
                               transcode_container, validate_restored_output)

# Documented editable BaseItemDto fields. Do not persist credentials or read-only streams.
METADATA_FIELDS = ('Name', 'OriginalTitle', 'SortName', 'Overview', 'PremiereDate',
                   'ProductionYear', 'OfficialRating', 'CommunityRating', 'CriticRating',
                   'Genres', 'Tags', 'Studios', 'People', 'ProviderIds', 'Taglines',
                   'LockData', 'LockedFields', 'DateCreated', 'IndexNumber',
                   'ParentIndexNumber', 'EndDate', 'PreferredMetadataLanguage',
                   'PreferredMetadataCountryCode')
USER_FIELDS = ('Played', 'PlaybackPositionTicks', 'IsFavorite', 'PlayCount',
               'LastPlayedDate', 'Likes', 'Rating', 'UnplayedItemCount', 'PlayedPercentage', 'Key', 'ItemId')


def _identity(path, hasher=None):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('需要普通文件，拒绝符号链接或不存在的文件')
    before = path.stat()
    digest = (hasher or file_hash)(path)
    after = path.stat()
    attrs = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')
    if any(getattr(before, key) != getattr(after, key) for key in attrs):
        raise ValueError('读取期间文件发生变化，请重新规划')
    return dict(path=path_key(path), sha256=digest,
                **{key: getattr(after, key) for key in attrs})


def _sidecars(target, *, include_bytes=True):
    target = Path(target)
    from utils.media_types import is_video
    found = []
    for path in sorted(target.parent.iterdir()):
        name = path.name.casefold()
        stem = target.stem.casefold()
        if path == target or not path.is_file() or is_video(path):
            continue
        if name == 'movie.nfo' or name.startswith(stem + '.') or name.startswith(stem + '-'):
            if include_bytes:
                raw = b''

                def read_bytes(value):
                    nonlocal raw
                    raw = value.read_bytes()
                    return hashlib.sha256(raw).hexdigest()

                identity = _identity(path, read_bytes)
                found.append(dict(path=str(path), identity=identity,
                                  bytes_b64=base64.b64encode(raw).decode('ascii')))
            else:
                found.append(dict(path=str(path), identity=_identity(path)))
    return found


def _same_sidecars(row):
    current = _sidecars(row['target'], include_bytes=False)
    if [(v['path'], v['identity']) for v in current] != [
            (v['path'], v['identity']) for v in row['sidecars']]:
        raise ValueError('NFO/字幕/附属文件已变化，请重新审阅；未覆盖其他程序的修改')


def _check_sidecars_after_tag_sync(row, tag_sync):
    """标签同步改写过 NFO 之后，不能再拿旧字节去比那个 NFO。

    判断依据不是"本次进程里执行过"（``verify`` 会重新从磁盘读快照，内存里的
    执行标记读不回来），而是"快照里计划要改这一份 NFO"＋"它现在确实带目标
    标签" —— 两者同时成立才放过。其余附属文件仍逐个比对。
    """
    edited = (tag_sync or {}).get('nfo') or ''
    if not edited or not _nfo_has_target_tag(edited):
        _same_sidecars(row)
        return
    current = [v for v in _sidecars(row['target'], include_bytes=False)
               if path_key(v['path']) != path_key(edited)]
    expected = [v for v in row.get('sidecars') or []
                if path_key(v['path']) != path_key(edited)]
    if [(v['path'], v['identity']) for v in current] != [
            (v['path'], v['identity']) for v in expected]:
        raise ValueError('NFO 之外的附属文件已变化，请重新审阅')


def _nfo_has_target_tag(path):
    """NFO 现在是否已经带上「无码破解」。读不动就当没有。"""
    try:
        from utils.censor_tags import TARGET_TAG
        from utils.nfo import read_text_any_encoding

        text = read_text_any_encoding(path)
        return bool(text) and TARGET_TAG in text
    except (OSError, ValueError):
        return False


def _metadata_matches_after_tag_sync(before, after, tag_sync):
    """标签同步之后，Genres/Tags 允许按计划变化，其余元数据字段仍必须一致。"""
    left, right = dict(before), dict(after)
    left['Genres'] = list(tag_sync.get('genres_after') or [])
    left['Tags'] = list(tag_sync.get('tags_after') or [])
    right['Genres'] = list(right.get('Genres') or [])
    right['Tags'] = list(right.get('Tags') or [])
    return left == right


def _stop(cancel):
    if cancel and cancel():
        raise ValueError('已取消')


def _write_private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    # No shared temp directory or server credentials. Restrictive mode on POSIX;
    # Windows inherits the user's private application data directory ACL.
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())


class _SnapshotJournal:
    def __init__(self, journal, snapshot_id):
        self.journal = journal
        self.snapshot_id = snapshot_id
        self.state = None

    def begin(self, *args, **kwargs):
        return self.journal.begin(*args, inheritance_snapshot_id=self.snapshot_id, **kwargs)

    def update(self, operation_id, state, **fields):
        result = self.journal.update(operation_id, state, **fields)
        self.state = state
        return result

    def __getattr__(self, name):
        return getattr(self.journal, name)


class JellyfinInheritanceAdapter:
    """Official REST only; every user's UserData is fetched with that user's ID.

    Sources: Jellyfin.Api/Controllers/{Items,UserLibrary,ItemRefresh}Controller.cs.
    Refresh returns 204 when queued, never when processing is finished.
    """
    def __init__(self, cfg):
        from utils.jellyfin_api import _base
        self.base = _base(cfg.jellyfin_server)
        self.key = cfg.jellyfin_api_key
        self.mappings = deepcopy(getattr(cfg, 'library_path_mappings', []) or [])
        # 全库路径索引：每页 1000 条 + 不带图片/用户数据。3 万条目的库一遍约 30 页。
        self.index_page_size = 1000
        self._index = None
        self._batch_users = None

    def _request(self, method, path, body=None, *, timeout=None):
        from utils.jellyfin_api import _req, JellyfinError
        try:
            options = {'timeout': timeout} if timeout else {}
            return _req(method, self.base + path, self.key, body=body, **options)
        except JellyfinError:
            raise ValueError('服务器传输失败；连接细节未写入快照') from None

    def _read_user_ids(self, cancel):
        _stop(cancel)
        code, users = self._request('GET', '/Users')
        if code != 200 or not isinstance(users, list) or not users:
            raise ValueError('无法枚举用户，不能保证用户状态快照完整')
        if any(not isinstance(user, dict) or not user.get('Id') for user in users):
            raise ValueError('用户列表缺少 Id')
        return [str(user['Id']) for user in users]

    @contextmanager
    def batch_users(self, cancel=None):
        """Reuse the roster during read-only work and reject changes before publishing."""
        self._batch_users = []
        try:
            yield
            if self._batch_users and set(self._batch_users) != set(self._read_user_ids(cancel)):
                raise ValueError('服务器用户列表已变化，请重新读取用户状态')
        finally:
            self._batch_users = None

    def _local_path(self, remote):
        from utils.library_source import map_media_path
        from utils.library_scope import path_in_scope, normalize_scope_path
        matching = [m for m in self.mappings if isinstance(m, dict)
                    and m.get('remote') and m.get('local') and path_in_scope(remote, m['remote'])]
        if matching:
            longest = max(len(normalize_scope_path(m['remote'])) for m in matching)
            mapped = {path_key(map_media_path(remote, [m])) for m in matching
                      if len(normalize_scope_path(m['remote'])) == longest}
            if len(mapped) != 1:
                raise ValueError('服务器路径映射冲突，请先修正配置')
            return next(iter(mapped))
        return path_key(remote)

    def invalidate_index(self):
        """丢弃已缓存的全库索引。

        什么时候必须丢：一次新操作开始（用户可能刚在服务器上增删过条目）、
        以及 ``verify`` 之前（要读刷新后的真实状态）。
        """
        self._index = None

    def _index_page(self, query):
        """整库索引的一页：服务器在扫库/转码时，单页可能要 40 秒以上。

        原来是 20 秒默认超时，一次抖动就让整批替换全部判失败（失败原因还只写
        「服务器传输失败」，看不出是超时）。这里放宽到 90 秒并重试一次，
        慢一点但不会再因为服务器忙而整批白跑。
        """
        error = None
        for _ in range(2):
            try:
                return self._request('GET', '/Items?' + query, timeout=90)
            except ValueError as exc:      # _request 已把底层异常包装成传输失败
                error = exc
        raise error

    def _build_index(self, cancel=None):
        """一次性扫完整库，建立 ``本机路径 → [(ItemId, 服务器路径)]``。

        原来每个文件都从头扫一遍全库：3 万条目 = 63 页，单页 3 秒，一个文件
        就要 200 秒；30 个文件就是 100 分钟。索引只建一次，之后每个文件是字典查找。
        """
        index = {}
        start = 0
        while True:
            _stop(cancel)
            query = urlencode(dict(Recursive='true', Fields='Path',
                                   IncludeItemTypes='Movie,Video,Episode,MusicVideo',
                                   EnableImages='false', EnableUserData='false',
                                   StartIndex=start, Limit=self.index_page_size))
            code, data = self._index_page(query)
            if code != 200 or not isinstance(data, dict):
                raise ValueError('无法读取服务器精确路径索引')
            items = data.get('Items') or []
            for item in items:
                remote = item.get('Path')
                item_id = item.get('Id')
                if not remote or not item_id:
                    continue
                index.setdefault(self._local_path(remote), []).append(
                    (str(item_id), remote))
            start += len(items)
            if not items or start >= data.get('TotalRecordCount', start):
                break
        return index

    def _lookup_by_path(self, path, cancel=None):
        """索引漏项兜底：按文件名补查一次，仍只认路径完全相等的条目。

        实证：1.6 万条的库分页建索引时会偶发漏掉个别条目（NHDTB-79006 那条
        主文件没进索引，只有同目录的 theme_video.mp4 进去了），导致替换报
        「服务器路径未唯一匹配」。这里用文件名搜索补一次，但**绝不按番号或
        名称猜 ItemId** —— 认定条件仍是服务器路径与本地路径完全相等，
        猜错就会改到别的片子。
        """
        _stop(cancel)
        stem = Path(path).stem
        if not stem:
            return {}
        query = urlencode(dict(Recursive='true', SearchTerm=stem, Fields='Path',
                               IncludeItemTypes='Movie,Video,Episode,MusicVideo',
                               EnableImages='false', EnableUserData='false', Limit=50))
        code, data = self._index_page(query)
        if code != 200 or not isinstance(data, dict):
            return {}
        wanted = path_key(path)
        found = {}
        for item in data.get('Items') or []:
            remote = item.get('Path')
            item_id = item.get('Id')
            if not remote or not item_id:
                continue
            try:
                local = self._local_path(remote)
            except ValueError:
                continue
            if local == wanted:
                found[str(item_id)] = remote
        return found

    def capture(self, path, cancel=None):
        _stop(cancel)
        if self._index is None:
            self._index = self._build_index(cancel)
        matches = {}
        for item_id, remote in self._index.get(path_key(path), []):
            matches[item_id] = remote
        if not matches:
            matches = self._lookup_by_path(path, cancel)
        if len(matches) != 1:
            raise ValueError('服务器路径未唯一匹配；需要手动路径映射，禁止按标识猜测 ItemId')
        item_id = next(iter(matches))
        remote_path = matches[item_id]
        users = self._batch_users or self._read_user_ids(cancel)
        if self._batch_users is not None:
            self._batch_users = users
        metadata = None
        states, inaccessible = {}, []
        for uid in users:
            _stop(cancel)
            code, item = self._request('GET', '/Users/' + quote(uid, safe='') + '/Items/' + quote(item_id, safe=''))
            if code in (403, 404):
                inaccessible.append(uid)
                continue
            if code != 200 or not isinstance(item, dict) or item.get('Id') != item_id:
                raise ValueError('无法快照某个用户的条目状态')
            if item.get('Path') != remote_path or self._local_path(item['Path']) != path_key(path):
                raise ValueError('服务器条目路径发生变化')
            if not isinstance(item.get('UserData'), dict):
                raise ValueError('服务器未提供该用户 UserData')
            states[uid] = {k: deepcopy(item['UserData'][k]) for k in USER_FIELDS if k in item['UserData']}
            candidate_metadata = {k: deepcopy(item[k]) for k in METADATA_FIELDS if k in item}
            if metadata is None:
                metadata = candidate_metadata
            elif metadata != candidate_metadata:
                raise ValueError('读取期间服务器元数据变化，请重新快照')
        if metadata is None:
            raise ValueError('没有可读取条目的用户')
        return dict(item_id=item_id, path=remote_path, metadata=metadata,
                    users=states, inaccessible_users=inaccessible)

    def refresh(self, item_id):
        query = urlencode(dict(metadataRefreshMode='None', imageRefreshMode='None',
                               replaceAllMetadata='false', replaceAllImages='false'))
        code, _ = self._request('POST', '/Items/' + quote(str(item_id), safe='') + '/Refresh?' + query)
        if code not in (200, 204):
            raise ValueError('服务器受控刷新请求失败')
        return {'queued': True}

    def sync_state_tags(self, item_id, metadata):
        """把状态标签统一成「无码破解」，其它内容标签原样写回。

        只提交快照里已经记录过的可编辑字段（``METADATA_FIELDS``），而不是自己
        拼一个完整 DTO —— Jellyfin 的 UpdateItem 只覆盖请求里出现的字段，没带上
        的不会被清空。``Tags`` 原本为空时保持为空，与本地库写入口径一致，避免
        和 ``Genres`` 重复塞同一个状态标签。
        """
        from utils.censor_tags import replace_state_tags

        payload = deepcopy(metadata)
        payload['Id'] = item_id
        payload['Genres'] = replace_state_tags(payload.get('Genres') or [])
        current_tags = payload.get('Tags') or []
        payload['Tags'] = replace_state_tags(current_tags) if current_tags else []
        code, _ = self._request('POST', '/Items/' + quote(str(item_id), safe=''), payload)
        if code not in (200, 204):
            raise ValueError(f'服务器标签更新失败（HTTP {code}）')
        return {'Genres': payload['Genres'], 'Tags': payload['Tags']}


class MediaUpgradeService:
    def __init__(self, cfg, data_dir=None, *, server=None, journal=None):
        if data_dir is None:
            import config
            data_dir = Path(config.DATA_DIR) / 'media_upgrades'
        self.data_dir = Path(data_dir).resolve()
        # TaskCenterPage reads OperationJournal() at DATA_DIR/media_operations.db.
        # Explicit snapshot roots keep tests isolated using the same sibling layout.
        self._journal = journal
        self.server = server
        from utils.media_server import server_identity
        origin = urlsplit(server_identity(getattr(cfg, 'jellyfin_server', '')))
        # Credentials and URL query parameters never appear in snapshot plaintext.
        endpoint = urlunsplit((origin.scheme, origin.netloc, origin.path, '', ''))
        mappings = [dict(remote=str(m.get('remote', '')), local=str(m.get('local', '')))
                    for m in (getattr(cfg, 'library_path_mappings', []) or []) if isinstance(m, dict)]
        def digest(value):
            return hashlib.sha256(value.encode('utf-8')).hexdigest()
        self.server_context = dict(
            origin=endpoint,
            endpoint_fingerprint=digest(server_identity(getattr(cfg, 'jellyfin_server', ''))),
            credential_fingerprint=digest(str(getattr(cfg, 'jellyfin_api_key', ''))),
            mapping_fingerprint=digest(json.dumps(mappings, sort_keys=True, ensure_ascii=False)),
            server_type=str(getattr(cfg, 'server_type', 'auto')),
            inheritance_enabled=self.server is not None or bool(getattr(cfg, 'jellyfin_api_key', '')),
        )
        self.configuration_error = ''
        # 替换成功后把「有码 / 薄码 …」统一改成「无码破解」。关掉就完全不动标签，
        # 只做文件替换 —— 有人只想换文件、标签自己按内容重新判定。
        self.tag_sync_enabled = bool(getattr(cfg, 'sync_uncensored_tags', True))
        self.local_db = ('' if getattr(cfg, 'library_source', '') == 'api'
                         else str(getattr(cfg, 'jellyfin_db_path', '') or ''))
        # 一批里只备份一次 library.db：每行都备份会在盘上堆一串快照
        self._db_backed_up = False
        # 同一次操作里同一个文件会被算 4~6 遍哈希（配对、身份、落位前校验各一次）；
        # 几十 GB 的文件上这是分钟级浪费。键里带 size 和 mtime，文件变了就重算。
        self._hash_cache = {}
        if server is None and getattr(cfg, 'jellyfin_server', '') and not getattr(cfg, 'jellyfin_api_key', ''):
            self.configuration_error = '已配置服务器但缺少 API Key；无法快照和验证继承，请先完善配置'
        if server is None and getattr(cfg, 'jellyfin_api_key', ''):
            self.server = JellyfinInheritanceAdapter(cfg)

    @property
    def journal(self):
        # Pairing alone must not initialize the operations database.
        if self._journal is None:
            self._journal = OperationJournal(self.data_dir.parent / 'media_operations.db')
        return self._journal

    def _hash(self, path):
        target = Path(path)
        try:
            stat = target.stat()
        except OSError:
            return file_hash(target)
        key = (path_key(target), stat.st_dev, stat.st_ino, stat.st_size,
               stat.st_mtime_ns, stat.st_ctime_ns)
        digest = self._hash_cache.get(key)
        if digest is None:
            digest = file_hash(target)
            self._hash_cache[key] = digest
        return digest

    def _reset_hashes(self):
        self._hash_cache.clear()

    def _tag_sync_plan(self, row):
        """这一行替换后要同步哪些标签、改前改后各是什么。

        只处理状态类标签（有码 / 无码 / 薄码…），其它内容标签原样保留；
        一个状态标签都没有时补上「无码破解」。没有任何可写目标就返回 None。
        """
        if not self.tag_sync_enabled or not row.get('target'):
            return None
        from utils.censor_tags import replace_state_tags
        from utils.nfo_source import find_nfo

        server_meta = (row.get('server') or {}).get('metadata') or {}
        genres_before = list(server_meta.get('Genres') or [])
        tags_before = list(server_meta.get('Tags') or [])
        nfo = find_nfo(row['target']) or ''
        has_server = bool(row.get('server'))
        has_db = bool(self.local_db) and Path(self.local_db).is_file()
        if not nfo and not has_server and not has_db:
            return None
        return dict(
            genres_before=genres_before,
            genres_after=replace_state_tags(genres_before),
            tags_before=tags_before,
            # 原本没有 Tags 就不硬塞，和 update_jellyfin_db_tags 的口径保持一致
            tags_after=replace_state_tags(tags_before) if tags_before else [],
            nfo=str(nfo),
            server=has_server,
            db_only=not has_server and has_db,
            applied=False,
            steps={},
        )

    def _apply_tag_sync(self, row, log=print):
        """执行标签同步。NFO 与服务器/本地库各自独立，一边失败不影响另一边。"""
        plan = row.get('tag_sync')
        if not plan:
            return None
        steps, error = plan['steps'], ''

        if plan['nfo']:
            try:
                from utils.nfo import update_nfo_censor_tags

                ok, detail = update_nfo_censor_tags(plan['nfo'])
                steps['nfo'] = 'updated' if ok else 'failed'
                steps['nfo_detail'] = detail
                log(('  ✅ ' if ok else '  ⚠️ ') + f'NFO 标签：{detail}')
                if not ok:
                    error = detail
            except (OSError, ValueError) as exc:
                steps['nfo'] = 'failed'
                steps['nfo_detail'] = str(exc)
                error = str(exc)
        else:
            steps['nfo'] = 'skipped'

        if plan['server'] and row.get('server'):
            sync = getattr(self.server, 'sync_state_tags', None)
            if sync is None:
                # 只实现了 capture/refresh 的适配器（含测试替身）不硬要求同步标签
                steps['server'] = 'unsupported'
                log('  ⚠️ 当前服务器适配器不支持标签写入，已跳过服务器标签同步')
            else:
                try:
                    result = sync(row['server']['item_id'], row['server']['metadata'])
                    steps['server'] = 'updated'
                    steps['server_after'] = result
                    log('  ✅ 服务器标签已更新：' + '、'.join(result.get('Genres') or []))
                except (OSError, ValueError) as exc:
                    steps['server'] = 'failed'
                    steps['server_error'] = str(exc)
                    error = error or str(exc)
                    log(f'  ⚠️ 服务器标签更新失败（文件已替换）：{exc}')
        elif plan['db_only']:
            try:
                from utils.censor_tags import update_jellyfin_db_tags

                backup = not self._db_backed_up
                ok, detail = update_jellyfin_db_tags(self.local_db, row['target'],
                                                     backup=backup, log=log)
                if ok:
                    self._db_backed_up = True
                steps['server'] = 'updated' if ok else 'failed'
                steps['server_detail'] = detail
                log(('  ✅ ' if ok else '  ⚠️ ') + f'Jellyfin 数据库标签：{detail}')
                if not ok:
                    error = error or detail
            except (OSError, ValueError) as exc:
                steps['server'] = 'failed'
                steps['server_error'] = str(exc)
                error = error or str(exc)
        else:
            steps['server'] = 'skipped'

        plan['applied'] = True
        if error:
            plan['error'] = error
        return plan

    def preview(self, candidates, originals, cancel=None, *, hash_files=True):
        candidates, originals = [str(p) for p in candidates], [str(p) for p in originals]
        hasher = self._hash if hash_files else lambda path: None
        rows = preview_release_replacements(candidates, originals, should_stop=cancel,
                                             hasher=hasher)
        for row in rows:
            _stop(cancel)
            row['identifier'] = self._identifier(row['source'])
            row['inheritance_summary'] = '保留原路径及 NFO；执行前保存用户状态快照' if self.server else '本地保留原路径、NFO/字幕；未配置服务器验证'
            row['source_identity'] = _identity(row['source'], hasher)
            row['target_identity'] = _identity(row['target'], hasher) if row['target'] else None
            if row['target'] and os.path.samefile(row['source'], row['target']):
                row.pop('duplicate_target', None)
                row.update(status='conflict', error='候选与原文件是同一个文件身份（含硬链接）')
        return dict(schema_version=1, rows=rows, candidate_inputs=candidates,
                    original_inputs=originals, hashes_deferred=not hash_files)

    @staticmethod
    def _identifier(path):
        from censor.numbering import parse_from_path
        from censor.releases.models import normalize_number
        return normalize_number(parse_from_path(path).number)

    def _check_pairing(self, plan, cancel=None):
        fresh = self.preview(plan['candidate_inputs'], plan['original_inputs'], cancel, hash_files=False)
        kept = {path_key(row['source']) for row in plan['rows']}
        fresh_rows = [row for row in fresh['rows'] if path_key(row['source']) in kept]
        mark_duplicate_targets(fresh_rows)
        index = {path_key(row['source']): row for row in fresh_rows}
        targets = set()
        deferred = plan.get('hashes_deferred', False)
        for row in plan['rows']:
            other = index.get(path_key(row['source']))
            if not other or row['source'] != other['source']:
                raise ValueError('原始配对计划已变化，请重新预览')
            identity = row['source_identity']
            if dict(identity, sha256=None) != other['source_identity']:
                raise ValueError('原始配对计划已变化，请重新预览')
            if not deferred and _identity(row['source'], self._hash) != identity:
                raise ValueError('原始配对计划已变化，请重新预览')
            target = row.get('target') or ''
            if target and row['status'] in ('ready', 'container_convert'):
                key = path_key(target)
                if key in targets:
                    raise ValueError('多个候选指向同一原文件，请只保留一个版本')
                targets.add(key)
                if os.path.samefile(row['source'], target):
                    raise ValueError('候选与原文件是同一个文件身份（含硬链接）')
            if row.get('chosen'):
                # 用户从多个原文件里手动指定了一个：只要它仍在候选里就认可。
                # 重新预览时这一行仍是"多候选"（target 为空），不能据此判失效。
                if target not in (other.get('candidates') or []):
                    raise ValueError('选定的原文件已不在候选里，请重新预览')
                continue
            if target != (other.get('target') or ''):
                raise ValueError('原始配对计划已变化，请重新预览')
            if row['status'] in ('ready', 'container_convert') and other['status'] not in (
                    'ready', 'container_convert'):
                raise ValueError('原始配对已不再唯一，请重新预览')

    def prepare(self, plan, cancel=None, log=print):
        started = perf_counter()
        _stop(cancel)
        if self.server is not None:
            # 重新建一次路径索引：用户可能刚在服务器上增删条目
            getattr(self.server, 'invalidate_index', lambda: None)()
        self._check_pairing(plan, cancel)
        snapshot_id = uuid.uuid4().hex
        snapshot = deepcopy(plan)
        deferred = snapshot.pop('hashes_deferred', False)
        snapshot.update(snapshot_id=snapshot_id, status='prepared', server_context=deepcopy(self.server_context))
        pending = [r for r in snapshot['rows'] if r['status'] in ('ready', 'container_convert')]
        done = 0
        with getattr(self.server, 'batch_users', nullcontext)(cancel):
            for row in snapshot['rows']:
                _stop(cancel)
                if row['status'] not in ('ready', 'container_convert'):
                    continue
                done += 1
                # 这一步以前完全没输出，几十个文件时用户看不出是在跑还是卡住
                log(f'  快照 {done}/{len(pending)}：{Path(row["source"]).name}')
                try:
                    if deferred:
                        source_identity = _identity(row['source'], self._hash)
                        if row['source_identity'] != dict(source_identity, sha256=None):
                            raise ValueError('候选文件在预览后发生变化，请重新预览')
                        row['source_identity'] = source_identity
                        row['source_hash'] = source_identity['sha256']
                    if row.get('chosen') or deferred:
                        target_identity = _identity(row['target'], self._hash)
                        preview_identity = row.get('target_identity')
                        if deferred and preview_identity is not None and (
                                preview_identity != dict(target_identity, sha256=None)):
                            raise ValueError('目标文件在预览后发生变化，请重新预览')
                        row['target_identity'] = target_identity
                        row['target_hash'] = target_identity['sha256']
                    row['sidecars'] = _sidecars(row['target'])
                    if self.configuration_error:
                        # 只是没填 API Key，不该挡住"换本地文件"这件事。
                        # 降级为"不继承用户状态"，并把原因写进这一行，用户看得见。
                        row['server'] = None
                        row['inheritance_note'] = self.configuration_error + '；本次只替换本地文件'
                    elif self.server is not None:
                        row['server'] = deepcopy(self.server.capture(row['target'], cancel))
                    else:
                        row['server'] = None
                    self._check_files(row)
                    # 标签同步计划也进快照：执行时按快照里的"改前值"判断是否还值得改，
                    # 核验时用"改后值"放宽 Genres/Tags 的比对。
                    row['tag_sync'] = self._tag_sync_plan(row)
                except (OSError, ValueError) as exc:
                    row.update(status='blocked', error=str(exc))
        snapshot['prepare_seconds'] = round(perf_counter() - started, 3)
        path = self.data_dir / 'snapshots' / (snapshot_id + '.json')
        _write_private(path, snapshot)
        snapshot['snapshot_path'] = str(path)
        snapshot['snapshot_sha256'] = file_hash(path)
        return snapshot

    def load_snapshot(self, snapshot_id, snapshot_sha256):
        if (not isinstance(snapshot_id, str) or len(snapshot_id) != 32
                or any(v not in '0123456789abcdef' for v in snapshot_id)):
            raise ValueError('无效快照标识')
        path = self.data_dir / 'snapshots' / (snapshot_id + '.json')
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != snapshot_sha256:
            raise ValueError('快照校验值不一致，请重新审阅')
        saved = json.loads(raw)
        if (not isinstance(saved, dict) or saved.get('snapshot_id') != snapshot_id
                or saved.get('status') != 'prepared'
                or not all(isinstance(saved.get(key), list)
                           for key in ('rows', 'candidate_inputs', 'original_inputs'))):
            raise ValueError('快照标识或状态不一致')
        if saved.get('server_context') != self.server_context:
            raise ValueError('快照的服务器来源、凭据或路径映射配置已变化；请重新快照，禁止跨服务器执行或验证')
        saved.update(snapshot_path=str(path), snapshot_sha256=snapshot_sha256)
        return saved

    def _load(self, prepared):
        saved = self.load_snapshot(prepared.get('snapshot_id', ''), prepared['snapshot_sha256'])
        if (path_key(saved['snapshot_path']) != path_key(prepared['snapshot_path'])
                or any(saved[key] != prepared.get(key) for key in saved if key != 'snapshot_path')):
            raise ValueError('已准备计划被修改，请重新创建快照')
        return saved

    def _check_files(self, row):
        if (_identity(row['source'], self._hash) != row['source_identity']
                or _identity(row['target'], self._hash) != row['target_identity']):
            raise ValueError('文件身份/内容已变化，请重新审阅')
        if (not row.get('convert_container')
                and Path(row['source']).suffix.lower() != Path(row['target']).suffix.lower()):
            raise ValueError('封装格式不一致')
        _same_sidecars(row)

    def _save_report(self, folder, snapshot_id, result, started, log):
        result.update(snapshot_id=snapshot_id, elapsed_seconds=round(perf_counter() - started, 3),
                      finished_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
        path = self.data_dir / folder / (uuid.uuid4().hex + '.json')
        try:
            _write_private(path, result)
        except OSError:
            log('本批结果文件未能保存；可在任务中心查阅文件事务记录。')
        else:
            result['report_path'] = str(path)
            log(f'已保存本批记录：{path}')
        return result

    def execute(self, prepared, cancel=None, log=print, validator=None):
        started = perf_counter()
        self._reset_hashes()
        results = dict(ok=0, fail=0, needs_attention=0, cancelled=False, rows=[], operations=[])
        try:
            saved = self._load(prepared)
            self._check_pairing(saved, cancel)
            if self.server is not None:
                # 整批只扫一次库：逐行仍会实时读每个用户的 UserData，
                # 只是不再为每个文件重扫全库（3 万条目那是一次 60 页）
                getattr(self.server, 'invalidate_index', lambda: None)()
        except (OSError, ValueError, KeyError) as exc:
            if cancel and cancel():
                results.update(cancelled=True, error='已取消')
            else:
                results.update(fail=max(1, len(prepared.get('rows', []))), error=str(exc))
            return self._save_report('results', prepared.get('snapshot_id'), results, started, log)

        for row in saved['rows']:
            if cancel and cancel():
                results['cancelled'] = True
                break
            outcome = dict(source=row['source'], target=row['target'], status='failed', error='')
            converted = None
            try:
                if row['status'] not in ('ready', 'container_convert'):
                    raise ValueError(row.get('error') or '计划未就绪')
                self._check_files(row)
                transaction_row = row
                if row.get('convert_container'):
                    converted = transcode_container(row['source'], Path(row['target']).suffix, log=log)
                    _stop(cancel)
                    self._check_files(row)
                    transaction_row = dict(row, source=converted, source_hash=file_hash(converted),
                                           status='ready', convert_container=False)
                if row['server'] is not None:
                    if self.server is None or self.server.capture(row['target'], cancel) != row['server']:
                        raise ValueError('服务器身份、元数据或用户状态已变化，请重新快照')
                operation_journal = _SnapshotJournal(self.journal, saved['snapshot_id'])
                def check_server_state():
                    if row['server'] is not None and (self.server is None or self.server.capture(row['target'], cancel) != row['server']):
                        raise ValueError('服务器身份、元数据或用户状态在暂存/备份期间变化，拒绝替换')
                def commit_guard():
                    if cancel and cancel():
                        return True
                    # safe_replace calls this after copying the original backup,
                    # immediately before installation. Never compare old file IDs
                    # after state=committed: cancellation then uses journal rollback.
                    if operation_journal.state == 'staged':
                        self._check_files(row)
                        check_server_state()
                    return False
                def staged_check(output):
                    self._check_files(row)
                    staged_identity = _identity(output)
                    if staged_identity['sha256'] != transaction_row['source_hash']:
                        raise ValueError('暂存文件与候选内容不符')
                    check = validator(output) if validator else validate_restored_output(row['target'], output)
                    self._check_files(row)
                    if _identity(output) != staged_identity:
                        raise ValueError('校验期间暂存文件发生变化，拒绝落位')
                    check_server_state()
                    return check
                execution = execute_replacements([transaction_row], journal=operation_journal,
                    should_stop=commit_guard, log=log, validator=staged_check)
                results['operations'].extend(execution['operations'])
                if execution['operations']:
                    outcome['operation_id'] = execution['operations'][0]['operation_id']
                if execution['cancelled']:
                    results['cancelled'] = True
                    outcome.update(status='cancelled', error='已停止；原件保留或已回滚')
                    results['rows'].append(outcome)
                    break
                if not execution['ok']:
                    raise ValueError(str(execution['fails']) if execution['fails'] else '替换取消')
                outcome['status'] = 'replaced'
                # Media changed now; any subsequent issue requires attention, not a false file failure.
                try:
                    # 顺序不能反：先确认替换没碰过附属文件，再去改标签。
                    # 反过来的话，自己刚写的 NFO 会被当成"被别的程序改过"。
                    _same_sidecars(row)
                    if row.get('tag_sync'):
                        self._apply_tag_sync(row, log=log)
                        outcome['tag_sync'] = dict(row['tag_sync'])
                    if row['server'] is not None:
                        self.server.refresh(row['server']['item_id'])
                        outcome.update(status='needs_attention', refresh_queued=True,
                                       error='刷新已排队；完成后可核对继承状态')
                    else:
                        outcome['inheritance_summary'] = '原路径及附属文件字节保留；未验证服务器状态'
                except (OSError, ValueError) as exc:
                    outcome.update(status='needs_attention', error=str(exc))
                if outcome['status'] == 'needs_attention':
                    results['needs_attention'] += 1
                else:
                    results['ok'] += 1
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                outcome['error'] = str(exc)
                if cancel and cancel():
                    results['cancelled'] = True
                    outcome['status'] = 'cancelled'
                else:
                    results['fail'] += 1
            finally:
                if converted:
                    try:
                        Path(converted).unlink(missing_ok=True)
                    except OSError:
                        log(f'无法清理转封装临时文件：{converted}')
            results['rows'].append(outcome)
        results['replaced'] = sum(bool(operation.get('ok')) for operation in results['operations'])
        return self._save_report('results', saved['snapshot_id'], results, started, log)

    def verify(self, prepared, cancel=None, log=print):
        """Read-only verification after the operator observes server refresh completion.

        Does not restore via undocumented fields or overwrite newer playback progress.
        The original snapshots remain available for a reviewed manual restoration.
        """
        started = perf_counter()
        saved = self._load(prepared)
        if self.server is not None:
            # 核验发生在服务器刷新之后，必须重新扫库，不能沿用旧索引
            getattr(self.server, 'invalidate_index', lambda: None)()
        rows = []
        converted = {}
        if any(row.get('convert_container') for row in saved['rows']):
            for entry in self.journal.all():
                if (entry.get('inheritance_snapshot_id') == saved['snapshot_id']
                        and entry['kind'] == 'restored_replace'):
                    converted.setdefault(path_key(entry['target']), entry)
        total = len(saved['rows'])
        with getattr(self.server, 'batch_users', nullcontext)(cancel):
            for index, row in enumerate(saved['rows'], 1):
                _stop(cancel)
                log(f'  核验 {index}/{total}：{Path(row["source"]).name}')
                result = dict(source=row['source'], target=row['target'], status='verified', error='')
                try:
                    if row['status'] not in ('ready', 'container_convert'):
                        raise ValueError('快照未就绪')
                    expected_hash = row['source_hash']
                    if row.get('convert_container'):
                        entry = converted.get(path_key(row['target']))
                        if (not entry or entry['state'] != 'succeeded'
                                or entry.get('target_hash') != row['target_hash']):
                            raise ValueError('未找到本批已提交的转封装产物')
                        expected_hash = entry['source_hash']
                        result['operation_id'] = entry['id']
                    if file_hash(row['target']) != expected_hash:
                        raise ValueError('目标视频与升级候选不一致')
                    tag_sync = row.get('tag_sync') or {}
                    _check_sidecars_after_tag_sync(row, tag_sync)
                    result['local_verified'] = True
                    before = row['server']
                    if before is None:
                        result['local_only'] = True
                        raise ValueError('未配置服务器，只能确认本地文件与附属文件')
                    if self.server is None:
                        raise ValueError('服务器连接不可用')
                    after = self.server.capture(row['target'], cancel)
                    if after['item_id'] != before['item_id']:
                        raise ValueError('ItemId 已变化，禁止猜测恢复目标；需要人工恢复用户状态')
                    if before.get('inaccessible_users') or after.get('inaccessible_users'):
                        raise ValueError('存在无法读取状态的用户；仅已快照用户可核对，完整继承仍需人工验证')
                    for key in ('path', 'metadata', 'users', 'inaccessible_users'):
                        if key == 'metadata' and tag_sync and \
                                _metadata_matches_after_tag_sync(before.get(key) or {},
                                                                 after.get(key) or {}, tag_sync):
                            # 标签是按快照计划改的，不算"元数据漂移"
                            continue
                        if before.get(key) != after.get(key):
                            raise ValueError(key + ' 已变化；快照已保留，需要人工审阅恢复；未伪造播放进度')
                except (OSError, ValueError, KeyError) as exc:
                    result.update(status='needs_attention', error=str(exc))
                rows.append(result)
        return self._save_report('verifications', saved['snapshot_id'], dict(rows=rows), started, log)

