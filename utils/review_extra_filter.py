"""检测页「更多筛选」的附加条件。

这些维度来自 Jellyfin 元数据，覆盖率是按用户实际库统计过的：
分辨率/时长/入库时间接近全量，年份 84%，厂牌/分级/评分 33~38%。
封面（0%）、ProviderIds（13%）覆盖太低，没有做进来。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

#: 分辨率按高度归桶。竖屏/短片也归到 sd，避免出现一堆只有一两条的档位。
RESOLUTION_LABELS = {
    '2160': '4K',
    '1080': '1080p',
    '720': '720p',
    'sd': '低于 720p',
    'unknown': '未知',
}


def resolution_bucket(item) -> str:
    try:
        height = int(item.get('height') or 0)
    except (TypeError, ValueError):
        return 'unknown'
    if height <= 0:
        return 'unknown'
    if height >= 2000:
        return '2160'
    if height >= 1000:
        return '1080'
    if height >= 700:
        return '720'
    return 'sd'


def runtime_minutes(item) -> float:
    try:
        return float(item.get('runtime_seconds') or 0) / 60.0
    except (TypeError, ValueError):
        return 0.0


def _parse_date(value) -> datetime | None:
    text = str(value or '').strip()
    if not text:
        return None
    # Jellyfin 给的是 "...0000000Z"，fromisoformat 在 3.9 上不认 Z
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None


def added_within_days(item, days: int) -> bool | None:
    """入库时间是否在最近 N 天内。拿不到时间时返回 None（未知不当成否）。"""
    if days <= 0:
        return True
    created = _parse_date(item.get('date_created'))
    if created is None:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - created).days <= days


def _hits(own_values, wanted) -> bool:
    own = {str(v).strip().casefold() for v in (own_values or ()) if str(v).strip()}
    return bool(own & {str(v).strip().casefold() for v in wanted if str(v).strip()})


@dataclass(frozen=True)
class ExtraFilter:
    """一组"可留空"的附加条件；留空即不限制。"""

    resolutions: tuple[str, ...] = ()      # 2160 / 1080 / 720 / sd / unknown
    min_minutes: int = 0
    max_minutes: int = 0
    min_year: int = 0
    max_year: int = 0
    min_rating: float = 0.0
    ratings: tuple[str, ...] = ()          # 分级，如 JP-18+
    studios: tuple[str, ...] = ()
    directors: tuple[str, ...] = ()
    subtitles: str = 'all'                 # all / yes / no
    added_days: int = 0                    # 最近 N 天入库

    @property
    def active(self) -> bool:
        return bool(self.resolutions or self.min_minutes or self.max_minutes
                    or self.min_year or self.max_year or self.min_rating
                    or self.ratings or self.studios or self.directors
                    or self.subtitles != 'all' or self.added_days)

    def describe(self) -> str:
        parts = []
        if self.resolutions:
            parts.append('分辨率 ' + '/'.join(RESOLUTION_LABELS.get(r, r) for r in self.resolutions))
        if self.min_minutes or self.max_minutes:
            parts.append(f'时长 {self.min_minutes or 0}~{self.max_minutes or "∞"} 分钟')
        if self.min_year or self.max_year:
            parts.append(f'年份 {self.min_year or "—"}~{self.max_year or "—"}')
        if self.min_rating:
            parts.append(f'评分 ≥ {self.min_rating:g}')
        if self.ratings:
            parts.append('分级 ' + '/'.join(self.ratings))
        if self.studios:
            parts.append(f'厂牌 {len(self.studios)} 个')
        if self.directors:
            parts.append(f'导演 {len(self.directors)} 个')
        if self.subtitles != 'all':
            parts.append('有字幕' if self.subtitles == 'yes' else '无字幕')
        if self.added_days:
            parts.append(f'最近 {self.added_days} 天入库')
        return '；'.join(parts)

    def matches(self, item) -> bool:
        if self.resolutions and resolution_bucket(item) not in self.resolutions:
            return False

        minutes = runtime_minutes(item)
        if self.min_minutes and minutes and minutes < self.min_minutes:
            return False
        if self.max_minutes and minutes and minutes > self.max_minutes:
            return False

        year = int(item.get('year') or 0)
        if self.min_year and year and year < self.min_year:
            return False
        if self.max_year and year and year > self.max_year:
            return False

        rating = float(item.get('community_rating') or 0)
        if self.min_rating and rating and rating < self.min_rating:
            return False

        if self.ratings and str(item.get('rating') or '') not in self.ratings:
            return False
        if self.studios and not _hits(item.get('studios'), self.studios):
            return False
        if self.directors and not _hits(item.get('directors'), self.directors):
            return False

        if self.subtitles == 'yes' and item.get('has_subtitles') is not True:
            return False
        if self.subtitles == 'no' and item.get('has_subtitles') is not False:
            return False

        if self.added_days and added_within_days(item, self.added_days) is False:
            return False
        return True
