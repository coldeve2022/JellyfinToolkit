"""Bounded local checks for video-page suggestions. Explicit commands stay unrestricted."""
import os
import stat
from pathlib import Path


class ManualPreview(ValueError):
    """The automatic check would exceed its scope. Offer the manual command."""


def download_in_progress(path):
    """Call only after the parent and the file have passed local-path checks."""
    return any(os.path.lexists(str(path) + ext)
               for ext in (".aria2", ".xltd", ".bt.xltd", ".part", ".crdownload", ".!qB",
                           ".partial", ".download", ".downloading", ".qkdownloading"))


def local_input(value):
    """Never probe a URL, UNC path, redirected drive or link automatically."""
    text = str(value)
    if not text or text.startswith(("\\\\", "//")) or "://" in text:
        return False
    path = Path(text)
    if not path.is_absolute():
        return False
    if os.name == "nt":
        import ctypes
        # DRIVE_REMOVABLE, DRIVE_FIXED, DRIVE_RAMDISK. In particular no mapped share.
        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6):
            return False
    try:
        for part in [*reversed(path.parents), path]:
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode):
                return False
            if os.name == "nt" and info.st_file_attributes & (
                stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE
            ):
                return False
            if os.name != "nt" and part.parent != part and part.is_mount():
                return False
    except (OSError, ValueError):
        return False
    return True


def direct_files(paths, limit):
    """Check the entire queue. Never silently authorize only a prefix."""
    if len(paths) > limit:
        raise ManualPreview(f"超过自动检查上限（{limit} 个文件）")
    for path in paths:
        if not local_input(path):
            raise ManualPreview("网络、链接或非本地路径需手动检查")
        if not Path(path).is_file():
            raise ManualPreview("包含文件夹或不可用文件")
