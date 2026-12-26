"""媒体库数据采集的纯函数层 — 从 Jellyfin 数据库读取并构造成统一模型。

依赖：仅标准库(sqlite3)，与 Qt 完全解耦，可单元测试。
本模块只读数据库，绝不写入任何数据。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from utils.nfo_source import read_nfo_features, read_nfo_title
from utils.metadata_labels import normalize_metadata_labels


class LibraryCollectionCancelled(Exception):
    """Incomplete media evidence must never be published as a complete scan."""


def _check_cancel(should_stop):
    if should_stop and should_stop():
        raise LibraryCollectionCancelled("采集已取消；部分库不参与统计或分类")

# ── 分类桶 ──
BUCKET_JAV = "jav"                  # 常规有码番号
BUCKET_UNC = "uncensored"           # 无码 / FC2 / PPV 等
BUCKET_HENTAI = "hentai"            # 里番 / H 动画（opiumud / kuroinu 等）
BUCKET_TRAILER = "trailer"          # 预告
BUCKET_OTHER = "other"              # 无法判断

UNCENSORED_PREFIX = {
    "FC2", "PPV", "HEYZO", "CARIB", "1PONDO", "TOKYOHOT", "HEYDOUGA",
    "MURAMURA", "PACOPACO", "GACHINCO", "10MU", "LUXU", "SIRO", "SORA",
}
HENTAI_MARKERS = [
    "opiumud", "kuroinu", "裏番", "里番", "hanime",
    "pixy", "mugen", "乳交", "yoshiwara",
]


@dataclass
class Item:
    """一部作品的统一模型（聚合 DB 元数据 + 行为 + 文件事实）。"""
    id: str
    name: str
    path: str
    type_cn: str                            # Movie / Video / Trailer 简短名
    year: Optional[int]
    genres: list = field(default_factory=list)
    tags: list = field(default_factory=list)
    studios: list = field(default_factory=list)
    actors: list = field(default_factory=list)
    size: Optional[int] = None              # 字节
    num: Optional[str] = None               # 番号核心，如 MIAA-743、FC2-123456
    is_cd: bool = False                     # 是否 CD 分卷
    cd_index: Optional[int] = None
    bucket: str = BUCKET_OTHER              # 大类分桶
    is_uncensored: bool = False
    unknown_actor: bool = False
    # 行为
    is_favorite: bool = False
    play_count: int = 0
    is_played: bool = False
    has_progress: bool = False
    last_played: Optional[str] = None
    rating: Optional[float] = None
    behavior_known: bool = True            # False = missing/ambiguous watching account, not unwatched
    behavior_user_id: Optional[str] = None
    source_identity: Optional[str] = None
    source_path: Optional[str] = None       # server path before an explicit local mapping
    cover: Optional[str] = None           # 本地封面图路径（打标卡片预览用，允许为空）
    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[float] = None
    bitrate: Optional[int] = None
    extra_type: Optional[object] = None
    is_virtual: bool = False
    is_deleted: bool = False
    location_type: str = ""
    primary_version_id: Optional[str] = None
    raw_type: Optional[str] = None          # authoritative source Type; type_cn alone is display-only

    library_ids: list[str] = field(default_factory=list)
    library_names: list[str] = field(default_factory=list)

    @property
    def size_mb(self) -> Optional[float]:
        if self.size is None:
            return None
        return round(self.size / (1024 * 1024), 1)

    @property
    def has_cover(self) -> bool:
        """是否有可用的本地封面。"""
        return bool(self.cover and os.path.isfile(self.cover))


def _split_csv(s: Optional[str]) -> list:
    if not s:
        return []
    return [x.strip() for x in str(s).split(",") if x.strip()]


def extract_number(name: str) -> Optional[str]:
    """从文件名/标题提取番号核心，含 FC2 长数字与常规 字母-数字。"""
    if not name:
        return None
    n = re.sub(r"\.(mp4|mkv|avi|ts|mov|wmv|flv|rmvb)$", "", name, flags=re.I)
    m = re.search(r"\bfc2\s*[-_ .]?\s*(?:ppv\s*[-_ .]?\s*)?(\d{5,7})(?!\d)", n, re.I)
    if m:
        return f"FC2-{m.group(1)}"
    m = re.search(r"(?<![A-Za-z0-9])([A-Za-z]{2,8})\s*[-_ ]\s*(\d{2,6})(?![0-9])", n)
    if not m:
        m = re.search(r"(?<![A-Za-z0-9])([A-Za-z]{2,8})(\d{2,6})(?![0-9])", n)
    if m:
        return f"{m.group(1).upper()}-{m.group(2)}"
    return None


def detect_cd(name: str) -> tuple[Optional[int], bool]:
    """检测是否为 CD 分卷（FC2-xxx-cd3 等），返回 (cd编号, 是否CD)。"""
    if not name:
        return None, False
    m = re.search(r"(?:^|[-_.\s])[cC][dD]\s*(\d{1,2})", name)
    if m:
        return int(m.group(1)), True
    return None, False


_BARE_CODE_RE = re.compile(
    r"^(?:(?:fc2)\s*[-_. ]?\s*(?:ppv\s*[-_. ]?)?\d{5,7}"
    r"|[a-z]{2,8}\s*[-_. ]?\s*\d{2,6})"
    r"(?:\s*[-_. ]?\s*(?:cd|disc|part)\s*\d{1,2})*$",
    re.IGNORECASE,
)


def is_bare_code_name(name: str) -> bool:
    """判断名称是否只是裸番号（如 FC2-3581881 / MIAA-743-cd1），没有可读标题。"""
    if not name:
        return True
    s = name.strip()
    if not s:
        return True
    return bool(_BARE_CODE_RE.fullmatch(s))


def classify_bucket(name: str, path: str, num: Optional[str], type_full: str) -> tuple[str, bool]:
    """判定大类分桶与是否无码。"""
    low = f"{name} {path}".lower()
    typ = type_full.split(".")[-1].lower() if type_full else ""

    if typ == "trailer" or (typ not in {"movie", "episode", "musicvideo"} and is_junk_attachment_path(path)):
        return BUCKET_TRAILER, False

    if any(marker in low for marker in HENTAI_MARKERS):
        return BUCKET_HENTAI, False

    if num:
        prefix = num.split("-")[0].upper()
        if prefix in UNCENSORED_PREFIX or prefix == "FC2":
            return BUCKET_UNC, True
        from utils.naming import is_uncensored_filename
        return BUCKET_JAV, is_uncensored_filename(split_path_name(path) + " " + name, ())

    return BUCKET_OTHER, False


def _readonly_conn(db_path: str) -> sqlite3.Connection:
    # '#' and '%' belong to the filename, not a SQLite URI fragment or escape.
    return sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)


# ── 数据库架构探测 ──────────────────────────────────────────
# Jellyfin 10.11+ 使用 EF Core jellyfin.db（BaseItems/Peoples/...）；
# Jellyfin 10.10 及更早、以及 Emby 用 library.db（TypedBaseItems）。
# 两者表结构完全不同，SQL 不能混用，必须先探测再分派。
SCHEMA_JELLYFIN_EF = "jellyfin_ef"     # BaseItems 架构（Jellyfin 10.11+）
SCHEMA_LEGACY = "legacy"               # TypedBaseItems 架构（Jellyfin ≤10.10 / Emby）
SCHEMA_UNKNOWN = "unknown"


def table_names(conn: sqlite3.Connection) -> set:
    """列出库中所有表名（小写）。"""
    try:
        return {str(r[0]).lower() for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    except sqlite3.Error:
        return set()


def detect_db_schema(db_path: str | Path) -> str:
    """判断一个 SQLite 文件属于哪种媒体服务器架构。

    Returns:
        ``jellyfin_ef`` / ``legacy`` / ``unknown``（文件不存在或读不了也返回 unknown）
    """
    p = Path(db_path)
    if not p.is_file():
        return SCHEMA_UNKNOWN
    try:
        conn = _readonly_conn(str(p))
    except Exception:  # noqa: BLE001
        return SCHEMA_UNKNOWN
    try:
        names = table_names(conn)
    finally:
        conn.close()
    if "baseitems" in names:
        return SCHEMA_JELLYFIN_EF
    if "typedbaseitems" in names:
        return SCHEMA_LEGACY
    return SCHEMA_UNKNOWN


def _column_names(conn: sqlite3.Connection, table: str) -> set:
    """PRAGMA 读列名（小写）；表不存在返回空集。"""
    try:
        return {str(r[1]).lower() for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _behavior_user(conn, table, user_id="", log=None):
    """Select one watching account without ever merging or picking an arbitrary one."""
    if "userid" not in _column_names(conn, table):
        if log:
            log("  · 行为表缺少观看用户身份，已按未知处理")
        return None, False
    users = [r[0] for r in conn.execute(f"SELECT DISTINCT UserId FROM {table}") if r[0] is not None]
    if user_id:
        wanted = str(user_id).replace("-", "").lower()
        matches = [u for u in users if _guid_str(u).replace("-", "").lower() == wanted]
        if len(matches) == 1:
            return matches[0], True
    elif len(users) == 1:
        return users[0], True
    if log:
        log("  · 观看用户未选择、不存在或有多个用户；行为信息为未知，请在设置中指定观看账号")
    return None, False


def _guid_str(value) -> str:
    """把 legacy 架构里的 guid 统一成字符串。

    Emby / Jellyfin ≤10.10 把 .NET Guid 存成 16 字节 BLOB（``Guid.ToByteArray()``
    的小端混合序），也可能存成 TEXT。两种都兜住，保证同一台机器上 id 稳定。
    """
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)) and len(value) == 16:
        try:
            return str(uuid.UUID(bytes_le=bytes(value)))
        except Exception:  # noqa: BLE001
            return bytes(value).hex()
    return str(value).strip().strip("{}")


def _json_field(payload: dict, *names):
    """从 data JSON 里按候选键名取值（大小写不敏感），找不到返回 None。"""
    if not isinstance(payload, dict):
        return None
    lowered = {str(k).lower(): v for k, v in payload.items()}
    for n in names:
        if n.lower() in lowered:
            return lowered[n.lower()]
    return None


def _as_list(value) -> list:
    """把 JSON 字段收敛成字符串列表（单值也接受）。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(x.get("Name", "") if isinstance(x, dict) else x).strip()
                for x in value if str(x.get("Name", "") if isinstance(x, dict) else x).strip()]
    text = str(value).strip()
    return [text] if text else []



# 文件名含这些关键词的图片通常是背景/横幅/缩略图，不是封面
_COVER_EXCLUDE = ("fanart", "banner", "thumb", "backdrop", "logo",
                  "clearlogo", "scene", "extra", "spread", "chapter")
_COVER_EXT = (".jpg", ".jpeg", ".png", ".webp")


def split_path_name(p: str) -> str:
    """取路径末端的文件名 —— **同时认 ``/`` 和 ``\\``**。

    Jellyfin / Emby 库里存的路径可能是另一个平台写下的（库在 Windows 上刮削、
    之后服务迁到 Linux，库里存的仍是反斜杠分隔的路径），而 POSIX 的
    ``os.path.basename`` 不把反斜杠当分隔符，会把整串当成文件名 ——
    于是附属文件判定、封面查找全部失效。这是实测出来的，不是理论问题。
    """
    from utils.media_types import split_path_name as split
    return split(p)


# ── 附属文件判定：**全仓库唯一一份规则** ────────────────────────
#
# 合并前有两套：`utils/library.py` 的精确匹配版 与 `utils/merge.py` 的分词匹配版，
# 词表不同 → **同一个文件在不同页面结论不同**（用户因此连着踩了两次：
# 字幕页把 theme/trailer 收进来、而另一页不会）。现在合并成一份。
#
# 规则按**误伤成本分档**，不是简单取并集：
#   1) 高置信词 → 分词匹配（`ABC-001-trailer` / `[预告片]` 这类都算）；
#   2) 歧义词（deleted / making / credits / short…）→ 只在**整个文件名正好是它**
#      时才算，避免把正片《Making Love》误判成花絮（本库是成人内容，这类标题真实存在）；
#   3) 固定短语与**路径段**（路径段按目录名精确比对，避免 `My Trailers Collection`
#      这种目录被当成 `trailers/`）。

#: 高置信词：作为文件名里的一个词出现，基本必然是附属物
AUX_TOKENS = frozenset({
    "theme", "trailer", "teaser", "preview", "sample", "backdrop", "poster",
    "fanart", "extrafanart", "extrathumbs", "thumb", "thumbnail",
    "screenshot", "clearlogo", "clearart", "landscape", "banner", "logo",
    "trickplay", "bloopers", "featurette", "interview",
    # 中文
    "预告", "预告片", "主题曲", "片头", "片尾", "幕后", "花絮", "采访", "特典",
})

#: 歧义词：只在整个文件名正好等于它时才算附属
AUX_AMBIGUOUS_STEMS = frozenset({
    "trailer", "theme", "theme_video", "theme-video", "theme_videos",
    "theme_video_1", "backdrop", "poster", "sample", "thumb", "short",
    "deleted", "making", "credits", "behind the scenes", "deleted scenes",
    "interview", "featurette",
})

#: 固定短语（文件名里"包含"即算，含连字符/下划线变体）
AUX_PHRASES = (
    "behind the scenes", "behind-the-scenes", "behind_the_scenes",
    "making of", "making-of", "making_of",
    "deleted scene", "deleted-scene", "deleted_scene",
)

#: 附属**目录名**：按路径中的目录名**精确**比对（比"路径里含这个字串"严格）
AUX_DIR_NAMES = frozenset({
    "trailers", "trailer", "extras", "extra", "trickplay", ".trickplay",
    "backdrops", "backdrop", "extrafanart", "extrathumbs", "featurettes",
    "shorts", "scenes", "interviews", "behind the scenes", "deleted scenes",
    "theme videos", "theme_videos", "theme-videos", "others", "specials",
    "samples",
})

#: 兼容旧名（历史调用方引用的是这个）
AUXILIARY_PATH_SEGMENTS = (
    "/trailers/", "/trailer/", "/backdrops/", "/backdrop/", "/extras/",
    "/featurettes/", "/shorts/", "/scenes/", "/interviews/",
    "/behind the scenes/", "/deleted scenes/", "/theme videos/",
    "/theme_videos/", "/theme-videos/", "/others/", "/specials/",
)

#: 预告片/样片的后缀写法：`xxx-trailer`、`xxx.sample`。
#: 刻意**不做** `trailer-xxx` 的"前缀"判定 —— 那会把正片
#: 《Trailer Park Boys》误判成预告片（实测踩过），而前缀写法本身很少见。
_AUX_SUFFIX_RE = re.compile(r"(?:^|[\s._\-])(trailer|sample)s?$", re.I)

#: `theme_video` 是最明确的附属标记，用"包含"判定，
#: 从而同时覆盖 `theme_video.mp4` 与 `ABC-001-theme_video.mp4` 两种命名。
_AUX_THEME_VIDEO_RE = re.compile(r"theme[\s._\-]?video", re.I)

#: 分词用的分隔符（保留给需要按词处理的场景）
_TOKEN_SPLIT_RE = re.compile(r"[\s._\-+()\[\]【】]+")

#: 高置信词出现在**末尾**才算附属。
#:
#: 这里刻意**不做**"文件名里任意位置出现就算"的分词匹配 ——
#: 那会把正片《Trailer Park Boys》《The Theme of Love》误判成附属
#: （本库是成人内容，这类标题真实存在，实测就是这么踩到的）。
#: 只认末尾，既能命中 `ABC-001-trailer` / `[预告片]`，又不会误伤正片标题。
_AUX_SUFFIX_WORDS = re.compile(
    r"(?:^|[\s._\-+()\[\]【】])("
    + "|".join(sorted(AUX_TOKENS, key=len, reverse=True))
    + r")\d*$", re.I)


def is_junk_attachment_path(path: str, name: Optional[str] = None) -> bool:
    """判断一个路径是否为 Jellyfin/下载器生成的附属文件（**不是正片**）。

    这是**唯一的实现**：`utils.merge.is_auxiliary_media` 已改为调用本函数。
    判定只依赖"文件名/路径"，不需要 Item 对象，供所有只有路径的场景复用
    （视频修复转码页、字幕生成、字幕缺失检测、文件合并…）。

    Args:
        path: 文件完整路径（或目录路径）
        name: 文件名（不提供时取 path 的文件名），可含/不含后缀均可

    Returns:
        True = 附属文件（应排除），False = 可能是正片
    """
    if not (path or name):
        return False
    base = name or split_path_name(str(path))
    if not base:
        return False
    # 去掉扩展名再比对（Jellyfin 的附属命名可能是 xxx.theme_video.mp4）
    stem = re.sub(r"\.(mp4|mkv|avi|mov|wmv|flv|ts|rmvb|webm|mpg|mpeg|"
                  r"jpg|jpeg|png|webp|gif)$",
                  "", base, flags=re.I).strip().lower()
    if not stem:
        return False

    # Explicit attachment markers may precede technical suffixes. Avoid broad
    # substring matching, which would hide titles such as Trailer Park Boys.
    if re.search(r'(?:^|[\s._\-])(trailer|sample|teaser|promo|preview)'
                 r'(?:[\s._\-]+(?:\d+[pi]?|x26[45]|h26[45]|hevc|avc|web|dl|aac))*$', stem, re.I):
        return True
    if re.match(r'^(?:预告片?|花絮|幕后|特典)[_.\-\s【\[]', stem):
        return True
    if re.search(r'[\[【](?:trailer|sample|teaser|promo|preview|预告片?|花絮)[\]】]', stem, re.I):
        return True

    # 1) 整个文件名正好是附属名（含 fanart / fanart1 这类）
    if stem in AUX_AMBIGUOUS_STEMS or re.fullmatch(r"fanart\d*", stem):
        return True
    # 2) 明确的 theme_video 标记
    if _AUX_THEME_VIDEO_RE.search(stem):
        return True
    # 3) 后缀写法：xxx-trailer / xxx.sample
    if _AUX_SUFFIX_RE.search(stem):
        return True
    # 4) 固定短语
    if any(ph in stem for ph in AUX_PHRASES):
        return True
    # 5) 高置信词出现在**末尾**（`xxx-trailer` / `[预告片]` 这类）
    if _AUX_SUFFIX_WORDS.search(stem):
        return True

    # 6) 看路径：目录名精确命中，或旧版的路径段命中
    pth = str(path).lower().replace(chr(92), "/")
    if any(seg in pth for seg in AUXILIARY_PATH_SEGMENTS):
        return True
    parts = {seg.strip() for seg in pth.split("/") if seg.strip()}
    if parts & AUX_DIR_NAMES:
        return True
    return False


def _dir_listing(directory: str, cache: Optional[dict] = None) -> Optional[list]:
    """列举目录内容，可选带缓存。

    为什么需要缓存：同一个目录里往往有几十上百个条目，逐个 ``os.listdir``
    就是重复劳动；而媒体库放在网络盘（NAS）上时每次 listdir 都是几十毫秒的
    网络往返——上千条目就是几十秒。缓存只活在**一次采集**内（由调用方传入
    一个 dict），所以不会出现"新增海报后刷新不出现"的陈旧问题。
    """
    if cache is not None and directory in cache:
        return cache[directory]
    try:
        files = os.listdir(directory)
    except OSError:
        files = None
    if cache is not None:
        cache[directory] = files
    return files


def _cover_index(files):
    """Build once per scan, preserving the existing filename and CD preferences."""
    candidates = [f for f in files if f.lower().endswith(_COVER_EXT)]
    keep = [f for f in candidates if not any(k in f.lower() for k in _COVER_EXCLUDE)] or candidates
    lookup = {}
    normalized = []
    # Long directories get an inverted index. Every substring match must also
    # contain the final four characters; verify the full number after lookup.
    indexed = len(keep) > 64
    for name in keep:
        base = re.sub(r"[\s._\-]+", "", os.path.splitext(name)[0].upper())
        entry = (name, base)
        normalized.append(entry)
        if indexed:
            for chunk in {base[i:i+4] for i in range(len(base) - 3)}:
                lookup.setdefault(chunk, []).append(entry)
    fallback = next((f for generic in ("folder.jpg", "poster.jpg", "cover.jpg", "fanart.jpg")
                     for f in keep if f.lower() == generic), None)
    return normalized, lookup, fallback or (keep[0] if len(keep) == 1 else None)


def find_cover(video_path: str, num: Optional[str] = None,
               cd_index: Optional[int] = None,
               cache: Optional[dict] = None) -> Optional[str]:
    """在视频所在目录中找本地封面图，返回路径或 None。

    匹配优先级（避免"文件夹里塞了一大堆 poster 却取错"）：
    1. 文件名含当前番号实体的 jpg/png（按番号核心匹配，如 MIAA-743、FC2-123456），
       若为 CD 分卷则优先 cd 后缀版本；
    2. 目录里唯一的封面候选（排除 fanart/backdrop 等干扰）；
    3. folder.jpg / poster.jpg / cover.jpg 等通用名。

    Args:
        video_path: 视频文件完整路径
        num: 番号核心（如 MIAA-743、FC2-123456），可为空
        cd_index: CD 分卷编号（1 起），可为空
        cache: 可选的目录列举缓存（同一批采集内传递同一个 dict 即可大幅减少 IO）

    Returns:
        本地图片路径或 None
    """
    if not video_path:
        return None
    d = os.path.dirname(video_path)
    if not d:
        return None
    key = ("covers", d)
    index = cache.get(key) if cache is not None else None
    if index is None:
        index = _cover_index(_dir_listing(d, cache) or ())
        if cache is not None:
            cache[key] = index
    normalized, lookup, fallback = index
    if not normalized:
        return None

    # 1) 番号匹配
    if num:
        norm = re.sub(r"[\s._\-]+", "", num.upper())
        rows = lookup.get(norm[-4:], ()) if lookup and len(norm) >= 4 else normalized
        postered = [(f, base) for f, base in rows if norm in base]
        if postered:
            # 明确含 cd 后缀的单独一组
            def _is_cd(f: str) -> bool:
                return bool(re.search(r"[cC][dD]\s*\d{1,2}(?![0-9])", f))
            # 请求 cd_index 时优先精确对应 cd 编号；否则优先"无 cd 后缀"的基础封面
            if cd_index:
                cd_pick = [f for f, _ in postered if re.search(
                    rf"[cC][dD]\s*{cd_index}(?![0-9])", f)]
                if cd_pick:
                    return os.path.join(d, sorted(cd_pick)[0])
                plain = [f for f, _ in postered if not _is_cd(f)]
                if plain:
                    return os.path.join(d, sorted(plain)[0])
            plain = [f for f, _ in postered if not _is_cd(f)]
            if plain:
                return os.path.join(d, sorted(plain)[0])
            # 只有 cd 版 → 兜底取第一张
            return os.path.join(d, sorted(f for f, _ in postered)[0])

    return os.path.join(d, fallback) if fallback else None


# Jellyfin BaseItemImageInfos.ImageType 的语义（0=主封面Primary 2=fanart背景 5=截图缩略图）
_JF_IMAGE_PRIMARY = 0
_JF_IMAGE_SCREENSHOT = 5
_JF_IMAGE_FANART = 2


def load_primary_covers(db_path: str, log: Optional[Callable[[str], None]] = None,
                        item_ids=None, should_stop=None) -> dict[str, str]:
    """从 jellyfin.db 的 BaseItemImageInfos 加载每部作品的封面路径。

    优先级：主封面(ImageType=0) > 视频帧截图(ImageType=5) > 背景图(ImageType=2)。
    不少视频没有刮削海报，但 Jellyfin 会生成视频帧截图；这些截图同样能帮助
    打标时辨认内容，因此作为主封面缺失时的兜底。只返回实际存在的本地文件路径。

    Args:
        db_path: jellyfin.db 路径
        log: 可选日志回调
        item_ids: 可选正片 ID 集合；None 保持全库兼容行为，空集合不探测封面
        should_stop: 取消时抛 LibraryCollectionCancelled，不发布半份映射
    Returns:
        {item_id: 封面本地路径}，仅含文件确实存在的条目
    """
    def _log(msg: str) -> None:
        if log:
            log(msg)

    result: dict[str, str] = {}
    _check_cancel(should_stop)
    wanted = list(dict.fromkeys(item_ids)) if item_ids is not None else None
    if wanted == []:
        return result
    db_path = Path(db_path)
    if not db_path.exists():
        return result
    try:
        conn = _readonly_conn(str(db_path))
    except Exception:  # noqa: BLE001
        return result
    c = conn.cursor()
    try:
        c.execute("PRAGMA query_only=ON")
        batches = [None] if wanted is None else [wanted[i:i + 400] for i in range(0, len(wanted), 400)]
        exists_cache, read = {}, 0
        for batch in batches:
            _check_cancel(should_stop)
            sql = ("SELECT ItemId, Path, ImageType FROM BaseItemImageInfos "
                   "WHERE ImageType IN (?, ?, ?) AND Path IS NOT NULL AND Path != '' ")
            params = [_JF_IMAGE_PRIMARY, _JF_IMAGE_SCREENSHOT, _JF_IMAGE_FANART]
            if batch is not None:
                sql += "AND ItemId IN (" + ",".join("?" for _ in batch) + ") "
                params.extend(batch)
            sql += "ORDER BY CASE ImageType WHEN ? THEN 0 WHEN ? THEN 1 WHEN ? THEN 2 ELSE 3 END"
            params.extend((_JF_IMAGE_PRIMARY, _JF_IMAGE_SCREENSHOT, _JF_IMAGE_FANART))
            for item_id, path, image_type in c.execute(sql, params):
                _check_cancel(should_stop)
                read += 1
                if path.startswith(("http://", "https://")) or item_id in result:
                    continue
                p = str(path).strip().strip('"').strip("'")
                if p and p not in exists_cache:
                    exists_cache[p] = os.path.isfile(p)
                if p and exists_cache[p]:
                    result[item_id] = p
        _log(f"读取正片封面映射（主封面/截图/背景）：{read} 条，检查 {len(exists_cache)} 个不同路径")
        _log(f"  -> 有效封面 {len(result)} 条")
    except LibraryCollectionCancelled:
        raise
    except Exception as e:  # noqa: BLE001
        _log(f"主封面读取失败：{e}")
    finally:
        conn.close()
    return result


def build_item(
    *,
    item_id: str,
    name: str,
    path: str,
    type_full: str = "",
    year=None,
    genres=None,
    tags=None,
    studios=None,
    actors=None,
    size=None,
    cover: Optional[str] = None,
    behavior: Optional[dict] = None,
    nfo_fallback: bool = True,
    listing_cache: Optional[dict] = None,
    media_facts: Optional[dict] = None,
    extra_type=None,
    is_virtual=False,
    is_deleted=False,
    location_type="",
    primary_version_id=None,
) -> Item:
    """把"各数据源给出的原始字段"归一成 ``Item``。

    三个数据源（Jellyfin EF 架构库 / 传统 TypedBaseItems 库 / REST API）的字段
    名字与结构都不一样，但**归一后的判定逻辑必须一致**——否则同一个库用不同方式
    读出来会得到不同的分桶、不同的番号、不同的评分，用户会以为程序算错了。

    所以番号提取、CD 分卷识别、大类分桶、裸番号补标题、无标签时用 ``.nfo`` 兜底
    这些规则**只在这里写一遍**，三个采集器都调它。
    """
    path = path or ""
    name = name or ""
    genres_list = normalize_metadata_labels(genres)
    tags_list = normalize_metadata_labels(tags)
    studios_list = _as_list(studios)

    filename = split_path_name(path)
    num = extract_number(name) or extract_number(filename)
    cd_idx, is_cd = detect_cd(filename)
    if not is_cd:
        cd_idx, is_cd = detect_cd(name)
    bucket, is_unc = classify_bucket(name, path, num, type_full)

    display_name = name
    if is_bare_code_name(display_name):
        # 标题只是裸番号时，用同目录 .nfo 里的可读标题代替
        nfo_title = read_nfo_title(path)
        if nfo_title:
            display_name = nfo_title

    if nfo_fallback and not genres_list and not tags_list:
        # 库里没有任何标签时，用视频旁刮削 .nfo 兜底（防同步缺失导致"无特征"）
        n_tags, _n_genres, n_studios = read_nfo_features(path)
        if n_tags:
            tags_list = normalize_metadata_labels(n_tags)
        if n_studios and not studios_list:
            studios_list = n_studios

    if not cover:
        cover = find_cover(path, num, cd_idx, cache=listing_cache)

    item = Item(
        id=item_id,
        name=display_name,
        path=path,
        type_cn=type_full.split(".")[-1] if type_full else "",
        year=year,
        genres=genres_list,
        tags=tags_list,
        studios=studios_list,
        actors=list(actors or []),
        size=size,
        num=num,
        is_cd=is_cd,
        cd_index=cd_idx,
        bucket=bucket,
        is_uncensored=is_unc,
        unknown_actor="未知演员" in path or "未知女优" in path,
        cover=cover,
        width=(media_facts or {}).get("width"),
        height=(media_facts or {}).get("height"),
        duration=(media_facts or {}).get("duration"),
        bitrate=(media_facts or {}).get("bitrate"),
        extra_type=extra_type,
        is_virtual=is_virtual,
        is_deleted=is_deleted,
        location_type=location_type or "",
        primary_version_id=_guid_str(primary_version_id) or None,
        raw_type=type_full or None,
    )
    for key, value in (behavior or {}).items():
        if hasattr(item, key):
            setattr(item, key, value)
    return item


def _collect_ef(
    db_path: str,
    log: Optional[Callable[[str], None]] = None,
    progress: Optional[Callable[[int], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    exclude_keywords: Optional[list] = None,
    user_id: str = "",
) -> list[Item]:
    """读取 Jellyfin 10.11+ 的 ``jellyfin.db``（EF Core 架构），构造全库 Item 列表。

    Args:
        db_path: jellyfin.db 路径
        log / progress / should_stop: 可选回调（进度 0-100）
        exclude_keywords: 路径含这些关键词的目录不参与分析（如动漫库），None 为不过滤
    Returns:
        list[Item]
    """
    def _log(msg: str) -> None:
        if log:
            log(msg)

    _check_cancel(should_stop)
    db_path = Path(db_path)
    if not db_path.exists():
        raise FileNotFoundError(f"数据库不存在: {db_path}")

    conn = _readonly_conn(str(db_path))
    c = conn.cursor()
    c.execute("PRAGMA query_only=ON")
    try:
        # 1. 视频条目
        _log("读取视频条目...")
        available = _column_names(conn, "BaseItems")
        optional_fields = ("ExtraType", "IsVirtualItem", "PrimaryVersionId", "IsDeleted")
        optional_select = ", ".join(name if name.lower() in available else "NULL" for name in optional_fields)
        c.execute(
            "SELECT Id, Name, Path, ProductionYear, Genres, Tags, Studios, Size, Type "
            + ", " + optional_select + " "
            "FROM BaseItems WHERE IsFolder=0 AND MediaType='Video'"
        )
        rows = c.fetchall()
        _log(f"  -> {len(rows)} 条视频")

        # 2. 演员映射（一次全量加载）
        _log("读取演员映射...")
        actors_map: dict[str, list[str]] = defaultdict(list)
        for item_id, name in c.execute(
            "SELECT m.ItemId, p.Name FROM PeopleBaseItemMap m "
            "JOIN Peoples p ON p.Id = m.PeopleId"
        ):
            _check_cancel(should_stop)
            actors_map[item_id].append(name)

        # 3. UserData 行为（单用户）
        _log("读取播放记录...")
        behavior_map: dict[str, dict] = {}
        selected_user, known = _behavior_user(conn, "UserData", user_id, _log)
        ud_rows = c.execute(
            "SELECT ItemId, IsFavorite, PlayCount, Played, PlaybackPositionTicks, "
            "LastPlayedDate, Rating FROM UserData"
            + (" WHERE UserId=?" if selected_user is not None else ""),
            (selected_user,) if selected_user is not None else (),
        ) if known else []
        for r in ud_rows:
            _check_cancel(should_stop)
            item_id, fav, pc, played, pos, last, rating = r
            behavior_map[item_id] = {
                "is_favorite": bool(fav),
                "play_count": pc or 0,
                "is_played": bool(played),
                "has_progress": bool(pos and pos > 0),
                "last_played": last,
                "rating": rating,
            }
    finally:
        conn.close()

    # 4. 先按纯元数据筛主片，再探测封面；不能为已排除的数万附件做文件系统访问。
    from utils.media_filter import MediaFilter
    exclude = [k.lower() for k in (exclude_keywords or []) if k]
    selection = MediaFilter()
    eligible_ids = set()
    for row in rows:
        _check_cancel(should_stop)
        iid, _name, path, _year, _genres, _tags, _studios, _size, typ, extra, virtual, _primary, deleted = row
        if exclude and any(k in (path or "").lower() for k in exclude):
            continue
        if selection.reason(path, type_full=typ, extra_type=extra, is_virtual=virtual, is_deleted=deleted) is None:
            eligible_ids.add(iid)
    try:
        cover_map = load_primary_covers(str(db_path), log=_log, item_ids=eligible_ids, should_stop=should_stop)
    except LibraryCollectionCancelled:
        raise
    except Exception as e:  # noqa: BLE001
        _log(f"主封面读取失败：{e}")
        cover_map = {}

    exclude = [k.lower() for k in (exclude_keywords or []) if k]
    items: list[Item] = []
    total = len(rows)
    skipped = 0
    # 同一目录里的条目共用一份列举结果（库在网络盘上时这是扫描速度的关键）
    listing_cache: dict = {}
    selector = MediaFilter(listing_cache=listing_cache)
    source_identity = "db:" + os.path.normcase(str(db_path.resolve()))
    viewer = _guid_str(selected_user) if known else ""
    for i, row in enumerate(rows):
        item_id, name, path, year, genres, tags, studios, size, type_full, extra, virtual, primary, deleted = row
        _check_cancel(should_stop)
        path = path or ""
        if exclude and any(k in path.lower() for k in exclude):
            skipped += 1
            continue
        if not selector.accept(path, item_id=item_id, type_full=type_full, extra_type=extra,
                               is_virtual=virtual, is_deleted=deleted):
            continue
        # Keep raw SQLite keys for the joins above, then use the same text
        # identity as the legacy collector, UI role data and feedback store.
        items.append(build_item(
            item_id=_guid_str(item_id) if not isinstance(item_id, str) else item_id,
            name=name, path=path, type_full=type_full,
            year=year,
            genres=_split_csv(genres), tags=_split_csv(tags),
            studios=_split_csv(studios),
            actors=actors_map.get(item_id, []),
            size=size,
            # 封面优先级：服务器主封面(ImageType=0 刮削海报) > 视频目录 sidecar 盲猜
            cover=cover_map.get(item_id),
            behavior=behavior_map.get(item_id, {}) | {"behavior_known": known,
                "behavior_user_id": viewer, "source_identity": source_identity},
            listing_cache=listing_cache,
            extra_type=extra, is_virtual=virtual, is_deleted=deleted,
            primary_version_id=primary,
        ))
        if progress and total:
            progress(int((i + 1) / total * 100))

    _check_cancel(should_stop)
    _log(f"✅ 采集完成：{len(items)} 部（按范围排除 {skipped} 条）")
    return selector.collection(items)


# 传统架构里 type 列的取值形如 "MediaBrowser.Controller.Entities.Movies.Movie"，
# 只有含这些片段的行才是我们关心的视频类条目（排除音乐、相册、播放列表等）
_LEGACY_VIDEO_TOKENS = ("video", "movie", "episode", "trailer")


def _collect_legacy(
    db_path: str,
    log: Optional[Callable[[str], None]] = None,
    progress: Optional[Callable[[int], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    exclude_keywords: Optional[list] = None,
    user_id: str = "",
) -> list[Item]:
    """读取传统架构库（``TypedBaseItems``）—— Emby 与 Jellyfin 10.10 及更早。

    与 EF 架构的关键差异：Genres / Tags / Studios / ProductionYear / Size 这些
    元数据不在一等列里，而是塞在 ``data`` 列的 JSON 中，且不同版本的键名不完全一致。

    因此这里**只按候选键名宽容取值**，取不到就留空——取不到标签的条目会自动走
    视频旁 ``.nfo`` 兜底（与 EF 架构共用同一套逻辑），不会静默产出错数据。
    实际从库里拿到了多少标签，会写进日志，便于排查。

    行为数据（收藏/播放次数）在 Jellyfin ≤10.10 的 library.db 里有 ``UserData`` 表；
    Emby 把它放在独立的 ``users.db`` 里，只给库文件是读不到的——这种情况会明确
    在日志里说明，而不是伪造成"没有播放记录"。
    """
    def _log(msg: str) -> None:
        if log:
            log(msg)

    _check_cancel(should_stop)
    db_path = Path(db_path)
    if not db_path.exists():
        raise FileNotFoundError(f"数据库不存在: {db_path}")

    conn = _readonly_conn(str(db_path))
    try:
        c = conn.cursor()
        c.execute("PRAGMA query_only=ON")
        cols = _column_names(conn, "TypedBaseItems")
        if not cols or "guid" not in cols:
            raise ValueError(
                f"该文件不是 Emby / Jellyfin≤10.10 的库（缺少 TypedBaseItems.guid）：{db_path}")

        wanted = ["guid", "type", "data", "path", "name", "isfolder", "extratype",
                  "isvirtualitem", "primaryversionid", "isdeleted"]
        sel = [w for w in wanted if w in cols]
        sql = f"SELECT {', '.join(sel)} FROM TypedBaseItems"
        if "isfolder" in cols:
            sql += " WHERE IsFolder=0"
        rows = c.execute(sql).fetchall()
        pos = {name: i for i, name in enumerate(sel)}
        _log(f"  -> 传统架构（TypedBaseItems）：{len(rows)} 条非目录条目")

        # 行为数据（可选）
        behavior_map: dict[str, dict] = {}
        known = False
        tables = table_names(conn)
        ud_table = next((t for t in ("userdata", "userdatas") if t in tables), None)
        if ud_table:
            ucols = _column_names(conn, ud_table)
            if {"itemid", "isfavorite"} <= ucols:
                pick = [k for k in ("itemId", "IsFavorite", "PlayCount", "Played",
                                    "PlaybackPositionTicks", "LastPlayedDate", "Rating")
                        if k.lower() in ucols]
                selected_user, known = _behavior_user(conn, ud_table, user_id, _log)
                ud_rows = c.execute(f"SELECT {', '.join(pick)} FROM {ud_table}"
                                    + (" WHERE UserId=?" if selected_user is not None else ""),
                                    (selected_user,) if selected_user is not None else ()) if known else []
                for r in ud_rows:
                    _check_cancel(should_stop)
                    rec = dict(zip(pick, r))
                    iid = _guid_str(rec.get("itemId"))
                    if not iid:
                        continue
                    behavior_map[iid] = {
                        "is_favorite": bool(rec.get("IsFavorite")),
                        "play_count": int(rec.get("PlayCount") or 0),
                        "is_played": bool(rec.get("Played")),
                        "has_progress": bool((rec.get("PlaybackPositionTicks") or 0) > 0),
                        "last_played": rec.get("LastPlayedDate"),
                        "rating": rec.get("Rating"),
                    }
                _log(f"  · 播放记录：{len(behavior_map)} 条（来自 {ud_table}）")
            else:
                _log(f"  · {ud_table} 表结构不含 itemId/IsFavorite，已跳过播放记录")
        else:
            _log("  · 未找到播放记录表——Emby 的行为数据在独立的 users.db 里，"
                 "仅凭库文件读不到（收藏/播放数将按 0 处理）")
    finally:
        conn.close()

    exclude = [k.lower() for k in (exclude_keywords or []) if k]
    items: list[Item] = []
    total = len(rows)
    skipped = 0
    no_tags = 0
    listing_cache: dict = {}
    from utils.media_filter import MediaFilter
    selector = MediaFilter(listing_cache=listing_cache)
    source_identity = "db:" + os.path.normcase(str(db_path.resolve()))
    viewer = _guid_str(selected_user) if known else ""
    for i, row in enumerate(rows):
        _check_cancel(should_stop)
        item_id = _guid_str(row[pos["guid"]])
        type_full = str(row[pos["type"]] or "") if "type" in pos else ""
        if not any(tok in type_full.lower() for tok in _LEGACY_VIDEO_TOKENS):
            continue
        path = str(row[pos["path"]] or "") if "path" in pos else ""
        if exclude and any(k in path.lower() for k in exclude):
            skipped += 1
            continue
        name = str(row[pos["name"]] or "") if "name" in pos else ""

        payload = None
        raw_data = row[pos["data"]] if "data" in pos else None
        if raw_data:
            try:
                payload = json.loads(raw_data.decode("utf-8", errors="ignore")
                                     if isinstance(raw_data, (bytes, bytearray))
                                     else str(raw_data))
            except (ValueError, TypeError):
                payload = None

        def metadata(column, field):
            value = row[pos[column]] if column in pos else None
            return value if value is not None else _json_field(payload, field)
        extra = metadata("extratype", "ExtraType")
        virtual = metadata("isvirtualitem", "IsVirtualItem")
        deleted = metadata("isdeleted", "IsDeleted")
        primary = metadata("primaryversionid", "PrimaryVersionId")
        location = _json_field(payload, "LocationType")
        if not selector.accept(path, item_id=item_id, type_full=type_full, extra_type=extra,
                               is_virtual=virtual, is_deleted=deleted, location_type=location):
            continue

        genres_list = normalize_metadata_labels(_json_field(payload, "Genres"))
        tags_list = normalize_metadata_labels(_json_field(payload, "Tags"))
        studios_list = _as_list(_json_field(payload, "Studios"))
        year = _json_field(payload, "ProductionYear")
        try:
            year = int(year) if year is not None else None
        except (TypeError, ValueError):
            year = None
        size = _json_field(payload, "Size")
        try:
            size = int(size) if size is not None else None
        except (TypeError, ValueError):
            size = None

        if not genres_list and not tags_list:
            no_tags += 1

        items.append(build_item(
            item_id=item_id, name=name, path=path, type_full=type_full,
            year=year, genres=genres_list, tags=tags_list, studios=studios_list,
            actors=[],          # 传统架构的演员在 People 关联表里，结构随版本变化，不做猜测
            size=size,
            behavior=behavior_map.get(item_id, {}) | {"behavior_known": known,
                "behavior_user_id": viewer, "source_identity": source_identity},
            listing_cache=listing_cache,
            extra_type=extra, is_virtual=virtual, is_deleted=deleted,
            location_type=location, primary_version_id=primary,
        ))
        if progress and total:
            progress(int((i + 1) / total * 100))

    _check_cancel(should_stop)
    if no_tags:
        _log(f"  · 其中 {no_tags} 条在库文件里没有标签，已尝试用同目录 .nfo 兜底")
    _log(f"✅ 采集完成：{len(items)} 部（按范围排除 {skipped} 条）")
    return selector.collection(items)


def collect_library(
    db_path: str,
    log: Optional[Callable[[str], None]] = None,
    progress: Optional[Callable[[int], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    exclude_keywords: Optional[list] = None,
    user_id: str = "",
) -> list[Item]:
    """按**数据库架构自动分派**，构造全库 Item 列表。

    保留原有签名（第一个参数是数据库路径），所以既有调用方与测试完全不受影响；
    新增的是对传统架构（Emby / Jellyfin ≤10.10）的支持。

    需要"本地数据库 or 服务器 API 二选一"的统一入口，请用 ``utils.library_source``。
    """
    # At most one delivery per percentage point, not one Qt event per item.
    on_progress, last = progress, 0

    def report(percent):
        nonlocal last
        if on_progress and percent > last:
            last = percent
            on_progress(percent)

    schema = detect_db_schema(db_path)
    if schema == SCHEMA_LEGACY:
        collector = _collect_legacy
    else:
        collector = _collect_ef
    if schema == SCHEMA_UNKNOWN and Path(db_path).exists():
        raise ValueError(
            f"无法识别的数据库架构（既没有 BaseItems 也没有 TypedBaseItems）：{db_path}\n"
            "· Jellyfin 请指向数据目录下的 jellyfin.db（10.11+）或 library.db（10.10 及更早）；\n"
            "· Emby 的库文件结构随版本变化较大，建议在设置里把「库数据来源」改成「服务器 API」。")
    result = collector(db_path, log=log, progress=report if on_progress else None,
                       should_stop=should_stop, exclude_keywords=exclude_keywords, user_id=user_id)
    _check_cancel(should_stop)
    report(100)
    return result


def summarize(items: list[Item]) -> dict:
    """从采集结果计算概览统计（仪表盘用，纯函数可测）。"""
    from utils.media_filter import filter_media
    items = filter_media(items, check_local_missing=False)
    total = len(items)
    by_bucket = Counter(it.bucket for it in items)
    fav = sum(1 for it in items if it.is_favorite)
    played = sum(1 for it in items if it.is_played)
    ever_play = sum(1 for it in items if it.play_count > 0)
    progress = sum(1 for it in items if it.has_progress)
    unknown = sum(1 for it in items if it.unknown_actor)
    # 未看 = 待预测池（不是删除依据；真正判删要靠评分阶段的内容相似度预测）
    unwatched = sum(1 for it in items if not it.is_played and it.play_count == 0)
    unwatched_old = sum(
        1 for it in items
        if not it.is_played and it.play_count == 0 and it.year is not None and it.year <= 2022
    )

    years = Counter(it.year for it in items if it.year is not None)
    studios = Counter(" / ".join(it.studios) for it in items if it.studios)
    actors = Counter(a for it in items for a in it.actors if a)
    fav_actors = Counter(a for it in items if it.is_favorite for a in it.actors if a)

    # 重复（同番号 >= 2，排除 trailer/other）
    from utils.scoring import dedup_candidate_groups
    duplicate_groups = dedup_candidate_groups(items)
    dup_groups = {g["num"]: g["items"] for g in duplicate_groups}
    cd_groups = sum(g["all_cd"] for g in duplicate_groups)
    true_dup_candidates = len(duplicate_groups) - cd_groups

    from utils.media_filter import count_media
    return {
        **count_media(items),
        "total": total,
        "by_bucket": dict(by_bucket),
        "favorite": fav,
        "played": played,
        "ever_play": ever_play,
        "progress": progress,
        "unknown_actor": unknown,
        "unwatched": unwatched,
        "unwatched_old": unwatched_old,
        "years": sorted(years.items()),
        "top_studios": studios.most_common(15),
        "top_actors": actors.most_common(15),
        "top_fav_actors": fav_actors.most_common(12),
        "dup_groups": len(dup_groups),
        "dup_paths": sum(len(v) for v in dup_groups.values()),
        "dup_cd_groups": cd_groups,
        "dup_true": true_dup_candidates,
    }
