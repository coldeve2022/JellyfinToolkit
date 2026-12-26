"""Pure file-level review scope shared by display, counts and bulk selection."""
from dataclasses import dataclass

from utils.review_extra_filter import ExtraFilter


def favorite_state(item):
    value = item.get('is_favorite')
    return 'favorite' if value is True else 'not_favorite' if value is False else 'unknown'


def playback_state(item):
    played = item.get('played')
    if played is True:
        return 'played'
    if played is not False:
        return 'unknown'
    return 'progress' if item.get('has_progress') or item.get('playback_ticks', 0) else 'unplayed'


def aggregate_review(items):
    """Work-level state derived from the same file-level states as ReviewQuery.

    A positive favorite wins; negative favorites require every copy to be known.
    All copies must be played/unplayed, while any unfinished progress wins.
    """
    items = list(items)
    favorites = [favorite_state(item) for item in items]
    playback = [playback_state(item) for item in items]
    favorite = ('favorite' if 'favorite' in favorites else
                'not_favorite' if favorites and all(s == 'not_favorite' for s in favorites)
                else 'unknown')
    played = ('played' if playback and all(s == 'played' for s in playback) else
              'progress' if 'progress' in playback else
              'unplayed' if playback and all(s == 'unplayed' for s in playback)
              else 'unknown')
    return favorite, played


def _fold_all(values) -> tuple[str, ...]:
    """去空、去重、大小写归一 —— 只用于比较，展示仍用原值。"""
    seen, out = set(), []
    for value in values or ():
        text = str(value or '').strip().casefold()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return tuple(out)


def _hits(own_values, wanted: tuple[str, ...]) -> bool:
    own = {str(v).strip().casefold() for v in (own_values or ()) if str(v).strip()}
    return bool(own & set(wanted))


@dataclass(frozen=True)
class ReviewQuery:
    words: tuple[str, ...] = ()
    conclusion: str = ''
    favorite: str = 'all'
    playback: str = 'all'
    #: 多选标签 / 演员：命中其中任意一个就算匹配（同列多选取并集）
    tags: tuple[str, ...] = ()
    actors: tuple[str, ...] = ()
    #: 「更多筛选」里的那批元数据条件（分辨率/时长/年份/厂牌/导演…）
    extra: ExtraFilter = ExtraFilter()

    @classmethod
    def from_values(cls, search='', conclusion='', favorite='all', playback='all',
                    tags=(), actors=(), extra=None):
        return cls(tuple(str(search).casefold().split()), conclusion or '', favorite or 'all',
                   playback or 'all', _fold_all(tags), _fold_all(actors),
                   extra or ExtraFilter())

    def matches(self, path, identifier, conclusion, reason, item):
        if self.conclusion and conclusion != self.conclusion:
            return False
        if self.favorite != 'all' and favorite_state(item) != self.favorite:
            return False
        if self.playback != 'all' and playback_state(item) != self.playback:
            return False
        if self.tags and not _hits(item.get('tags'), self.tags):
            return False
        if self.actors and not _hits(item.get('actors'), self.actors):
            return False
        if self.extra.active and not self.extra.matches(item):
            return False
        if not self.words:
            return True
        fields = [path, identifier, reason, item.get('name', ''),
                  *(item.get('tags') or []), *(item.get('genres') or [])]
        text = ' '.join(str(value or '') for value in fields).casefold()
        return all(word in text for word in self.words)
