"""Conservative filename hints and cue-body evidence. Never classify by title."""
from __future__ import annotations

from collections.abc import Iterable
import re

_HINTS = {
    "zh": "zh zho chi chs cht cmn sc tc chn hans hant zhcn zhtw zhhk zhhans zhhant chinese 中文 简体 繁体 繁體 简中 簡中 繁中 简体中文 簡體中文 繁體中文 繁体中文 中字 中文简体 中文繁体",
    "ja": "ja jpn jp japanese 日语 日文",
    "ko": "ko kor kr korean 韩语 韩文",
    "en": "en eng english 英文 英语",
    "fr": "fr fra fre french", "de": "de deu ger german", "es": "es spa spanish",
    "pt": "pt por", "it": "it ita", "ru": "ru rus", "ar": "ar ara", "th": "th tha",
}
_ALIASES = {word: lang for lang, names in _HINTS.items() for word in names.split()}
_REGIONS = {"cn", "tw", "hk", "sg", "us", "gb", "uk", "br", "mx", "ca", "au"}
_ROLES = {"default", "sdh", "cc", "hi", "forced", "force", "signs", "commentary", "foreign", "full"}
_PARTIAL = {"forced", "force", "signs", "commentary", "foreign"}
_HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f]")
_KANA = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\uff66-\uff9d]")
_KOREAN = re.compile(r"[\uac00-\ud7a3\u1100-\u11ff]")
# Han alone is shared with Japanese. Prefer evidence from ordinary Chinese
# wording; ambiguous names like 東京 are left for review.
_CHINESE = re.compile(
    r"中文|你好|再[见見]|[谢謝]{2}|[这這]是|今天|明天|昨天|可以|不是|知道|喜[欢歡]|"
    r"怎[么麼]|[电電]影|[简簡]体|字幕[测測][试試]|[们們吗嗎呢吧这這个個说說还還让讓没沒]"
)
_ENGLISH = re.compile(
    r"\b(?:the|hello|good|morning|thank|thanks|yes|you|your|this|that|how|what|my|we|are|is|"
    r"please|welcome|world|english|there|test|today|and|with)\b", re.I,
)


def name_hints(suffix: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Classify only decorations after the exact video stem."""
    names, flags = set(), set()
    for token in re.split(r"[\s._+&,\-\[\]()（）【】]+", suffix.casefold()):
        if not token:
            continue
        if token in _ALIASES:
            names.add(_ALIASES[token])
        elif token in _PARTIAL:
            flags.add("partial_track")
        elif token in {"中英", "中英双语", "简英", "繁英"}:
            names.update(("zh", "en"))
        elif token in {"中日", "日中", "中日双语", "中日雙語", "日中双语"}:
            names.update(("zh", "ja"))
        elif re.search(r"字幕|双语|雙語|中文|简体|繁體|繁体|簡體", token):
            flags.add("ambiguous_label")
        elif re.fullmatch("[a-z]{2,3}", token) and token not in _REGIONS | _ROLES:
            flags.add("unknown_language_code")
        elif token not in _REGIONS | _ROLES:
            flags.add("unrecognized_suffix")
    if len(names) > 1:
        flags.add("multilingual_label")
    return tuple(sorted(names)), tuple(sorted(flags))


def detect_language(texts: Iterable[str], declared: tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
    """Use stripped dialogue only. Unknown and contradictory evidence stay visible."""
    scripts = set()
    has_han = english = False
    for text in texts:
        for line in text.splitlines():
            kana, korean = bool(_KANA.search(line)), bool(_KOREAN.search(line))
            if kana:
                scripts.add("ja")
            if korean:
                scripts.add("ko")
            if _HAN.search(line):
                has_han = True
                if not kana and not korean and _CHINESE.search(line):
                    scripts.add("zh")
            elif _ENGLISH.search(line):
                english = True
    if len(scripts) > 1 or (scripts and english):
        return "mul", ("mixed_languages",)
    if scripts:
        language = next(iter(scripts))
    elif has_han:
        # For a named Chinese track the script and label agree, but they
        # cannot alone disambiguate kanji-only dialogue from Chinese.
        return "und", ("ambiguous_han",)
    else:
        language = "en" if english else "und"
    if language == "und":
        return language, ("unknown_language",)
    if declared and language not in declared:
        return language, ("language_conflict",)
    return language, ()
