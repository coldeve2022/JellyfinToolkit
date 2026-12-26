"""「更多筛选」那批元数据条件。

维度是按真实库覆盖率挑的：分辨率/时长/入库时间接近全量，年份 84%，
厂牌/分级/评分 33~38%。每条都只守"留空不限制、超范围才排除"。
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from utils.review_extra_filter import (  # noqa: E402
    ExtraFilter,
    added_within_days,
    resolution_bucket,
    runtime_minutes,
)


def _item(**kwargs):
    base = {'height': 1080, 'runtime_seconds': 7200, 'year': 2020,
            'community_rating': 7.5, 'rating': 'JP-18+',
            'studios': ['S1'], 'directors': ['D1'], 'has_subtitles': True,
            'date_created': ''}
    base.update(kwargs)
    return base


def test_resolution_buckets():
    assert resolution_bucket({'height': 2160}) == '2160'
    assert resolution_bucket({'height': 1920}) == '1080'
    assert resolution_bucket({'height': 720}) == '720'
    assert resolution_bucket({'height': 480}) == 'sd'
    assert resolution_bucket({'height': 0}) == 'unknown'
    assert resolution_bucket({}) == 'unknown'


def test_runtime_and_added_helpers():
    assert runtime_minutes({'runtime_seconds': 5400}) == 90
    assert runtime_minutes({}) == 0

    now = datetime.now(timezone.utc)
    recent = (now - timedelta(days=3)).isoformat().replace('+00:00', 'Z')
    old = (now - timedelta(days=300)).isoformat().replace('+00:00', 'Z')
    assert added_within_days({'date_created': recent}, 30) is True
    assert added_within_days({'date_created': old}, 30) is False
    assert added_within_days({'date_created': ''}, 30) is None


def test_empty_filter_matches_everything():
    assert ExtraFilter().active is False
    assert ExtraFilter().matches(_item())
    assert ExtraFilter().matches({})


def test_resolution_and_runtime():
    assert ExtraFilter(resolutions=('1080',)).matches(_item())
    assert not ExtraFilter(resolutions=('2160',)).matches(_item())

    assert ExtraFilter(min_minutes=60).matches(_item(runtime_seconds=7200))
    assert not ExtraFilter(min_minutes=180).matches(_item(runtime_seconds=7200))
    assert not ExtraFilter(max_minutes=60).matches(_item(runtime_seconds=7200))


def test_year_and_rating_bounds():
    assert ExtraFilter(min_year=2015, max_year=2025).matches(_item())
    assert not ExtraFilter(min_year=2021).matches(_item())
    assert not ExtraFilter(max_year=2019).matches(_item())

    assert ExtraFilter(min_rating=7.0).matches(_item())
    assert not ExtraFilter(min_rating=8.0).matches(_item())


def test_rating_studio_director_are_exact_membership():
    assert ExtraFilter(ratings=('JP-18+',)).matches(_item())
    assert not ExtraFilter(ratings=('R',)).matches(_item())

    assert ExtraFilter(studios=('S1',)).matches(_item())
    assert not ExtraFilter(studios=('S2',)).matches(_item())

    assert ExtraFilter(directors=('D1', 'D9')).matches(_item())
    assert not ExtraFilter(directors=('D9',)).matches(_item())


def test_subtitles_and_recently_added():
    assert ExtraFilter(subtitles='yes').matches(_item(has_subtitles=True))
    assert not ExtraFilter(subtitles='yes').matches(_item(has_subtitles=False))
    assert ExtraFilter(subtitles='no').matches(_item(has_subtitles=False))
    assert ExtraFilter(subtitles='no').matches(_item(has_subtitles=None)) is False

    recent = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat().replace('+00:00', 'Z')
    assert ExtraFilter(added_days=30).matches(_item(date_created=recent))
    # 拿不到入库时间时不排除（未知不当成否）
    assert ExtraFilter(added_days=30).matches(_item(date_created=''))


def test_describe_is_human_readable():
    text = ExtraFilter(resolutions=('1080',), min_minutes=60, added_days=30).describe()
    assert '1080p' in text and '60' in text and '30 天' in text
