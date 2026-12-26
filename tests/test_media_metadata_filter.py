"""按 Jellyfin 标签 / 演员筛选。

两个页面共用同一份快照：检测页走 ``ReviewQuery``（多选，或），
替换页走规则引擎（文本运算符，可以写"包含 三上"）。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from utils.media_review_query import ReviewQuery  # noqa: E402


def _item(**kwargs):
    base = {'name': 'Synthetic', 'tags': [], 'genres': [], 'actors': []}
    base.update(kwargs)
    return base


def _matches(query, item, conclusion='unknown'):
    return query.matches('C:/lib/a.mp4', 'ABC-123', conclusion, 'reason', item)


def test_no_selection_passes_everything():
    query = ReviewQuery.from_values()
    assert _matches(query, _item())
    assert _matches(query, _item(tags=['x'], actors=['y']))


def test_single_tag_matches_case_insensitive():
    query = ReviewQuery.from_values(tags=['单体'])
    assert _matches(query, _item(tags=['单体', '人妻']))
    assert not _matches(query, _item(tags=['人妻']))
    assert not _matches(query, _item())


def test_multiple_tags_are_or():
    query = ReviewQuery.from_values(tags=['单体', '人妻'])
    assert _matches(query, _item(tags=['人妻']))
    assert _matches(query, _item(tags=['单体']))
    assert not _matches(query, _item(tags=['剧情']))


def test_actor_matches_and_is_or_with_tags():
    query = ReviewQuery.from_values(tags=['单体'], actors=['三上悠亚'])
    assert _matches(query, _item(tags=['单体'], actors=['三上悠亚', '深田咏美']))
    # 标签对、演员不对 → 不通过（不同维度之间是且）
    assert not _matches(query, _item(tags=['单体'], actors=['别人']))


def test_metadata_filter_combines_with_conclusion():
    query = ReviewQuery.from_values(conclusion='censored', tags=['单体'])
    assert _matches(query, _item(tags=['单体']), conclusion='censored')
    assert not _matches(query, _item(tags=['单体']), conclusion='uncensored')


def test_blank_values_are_ignored():
    query = ReviewQuery.from_values(tags=['', '  '], actors=[None])
    assert query.tags == () and query.actors == ()
    assert _matches(query, _item())


def test_release_rule_engine_reads_tags_and_actors_from_snapshot():
    from censor.release_filter import FilterRule, evaluate

    class Row:
        number = 'ABC-123'
        paths = [r'C:/lib/ABC-123.mp4']
        report = None
        searchable = True

        @property
        def state_key(self):
            return 'todo'

    snapshot = {'c:/lib/abc-123.mp4': {'tags': ['单体', '人妻'],
                                       'actors': ['三上悠亚']}}
    ctx = {'review': lambda path: snapshot.get(str(path).casefold(), {})}

    def passes(field, op, value):
        return evaluate([FilterRule(field, op, value)], 'and', Row(), ctx)

    assert passes('tags', 'contains', '单体')
    assert passes('actors', 'contains', '三上')
    assert not passes('actors', 'contains', '深田')
    assert passes('tags', 'not_contains', '剧情')


def test_actors_round_trip_through_snapshot_store(tmp_path):
    from utils.user_state_store import UserStateStore

    store = UserStateStore(tmp_path / "state.db")
    item = {
        'path': 'C:/lib/a.mp4', 'item_id': 'i1', 'user_id': 'viewer', 'remote_path': '/media/a.mp4',
        'mapped': True, 'name': 'A', 'is_favorite': False, 'played': False, 'play_count': 0,
        'playback_ticks': 0, 'has_progress': False, 'ambiguous': False,
        'tags': ['单体'], 'genres': ['剧情'], 'actors': ['三上悠亚', '深田咏美'],
    }
    store.publish('ctx', {'c:/lib/a.mp4': item})

    result = store.read('ctx', 'viewer')
    assert result.status == 'ready'
    assert result.items['c:/lib/a.mp4']['actors'] == ['三上悠亚', '深田咏美']


def test_old_snapshot_db_gains_actors_column_without_losing_rows(tmp_path):
    """旧库没有 actors 列：同步时补列，已有记录不受影响。"""
    import sqlite3

    from utils.user_state_store import _SCHEMA, UserStateStore

    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        for statement in _SCHEMA:
            # 造一个"还没加演员列"的旧库
            conn.execute(statement.replace("actors TEXT NOT NULL DEFAULT '[]',", ""))
        conn.execute('INSERT OR IGNORE INTO user_state_schema VALUES(1,1)')

    store = UserStateStore(db)
    item = {
        'path': 'C:/lib/b.mp4', 'item_id': 'i2', 'user_id': 'viewer', 'remote_path': '/media/b.mp4',
        'mapped': True, 'name': 'B', 'is_favorite': False, 'played': False, 'play_count': 0,
        'playback_ticks': 0, 'has_progress': False, 'ambiguous': False,
        'tags': [], 'genres': [], 'actors': ['演员甲'],
    }
    store.publish('ctx', {'c:/lib/b.mp4': item})

    with sqlite3.connect(db) as conn:
        columns = {row[1] for row in conn.execute('PRAGMA table_info(user_state_items)')}
    assert 'actors' in columns, '同步时应自动补上演员列'
    assert store.read('ctx', 'viewer').items['c:/lib/b.mp4']['actors'] == ['演员甲']
