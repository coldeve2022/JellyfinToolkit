"""Cheap file-version identity and deterministic analysis signatures.

The sampled digest detects ordinary replacements, not arbitrary edits outside
the sampled ranges. Full-file hashing is deliberately avoided for large videos.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class FileIdentity:
    size: int
    mtime_ns: int
    sample_hash: str

    def serialize(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))


def identify_file(path: str | Path) -> FileIdentity:
    target = Path(path)
    before = target.stat()
    chunk = 65536
    offsets = sorted({0, max(0, (before.st_size - chunk) // 2), max(0, before.st_size - chunk)})
    digest = hashlib.sha256()
    with target.open("rb") as stream:
        for offset in offsets:
            stream.seek(offset)
            digest.update(offset.to_bytes(8, "little"))
            digest.update(stream.read(chunk))
    after = target.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise OSError("文件在计算身份时发生变化")
    return FileIdentity(after.st_size, after.st_mtime_ns, digest.hexdigest())


#: 与数据库中保存的版本记录比对的结果
SAME = "same"
CHANGED = "changed"
MISSING = "missing"
UNKNOWN = "unknown"


def compare_recorded(path: str | Path, recorded: str) -> str:
    """当前文件与记录的版本是否还是同一份。

    用来回答"这个文件的记录还能不能信"。替换过的文件（Lada 破解、下载了
    无码版覆盖）长度和修改时间几乎必然变，所以**先用 stat 比这两项就够，
    不用读内容** —— 几千条记录走这条路只要毫秒级。两者都一样时才抽样比
    哈希，防止"内容换了但时间戳被保留"这种少见情况。

    返回 ``same`` / ``changed`` / ``missing`` / ``unknown``（记录损坏或读不了）。
    """
    target = Path(path)
    try:
        stat = target.stat()
    except OSError:
        return MISSING
    try:
        record = json.loads(recorded or "{}")
        size = int(record["size"])
        mtime_ns = int(record["mtime_ns"])
        sample_hash = str(record["sample_hash"])
    except (ValueError, TypeError, KeyError):
        return UNKNOWN
    if stat.st_size != size or stat.st_mtime_ns != mtime_ns:
        return CHANGED
    try:
        return SAME if identify_file(target).sample_hash == sample_hash else CHANGED
    except OSError:
        return UNKNOWN
