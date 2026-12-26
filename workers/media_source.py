"""Reject stale work when a video changes during scanning, encoding or inference."""

from pathlib import Path


def media_stamp(path):
    # Use a string so Qt's QVariant conversion cannot narrow filesystem IDs.
    stat = Path(path).stat()
    return f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"


class MediaSource:
    """Cheap per-input check in addition to safe_replace's final hash checks."""

    def __init__(self, path, expected=None):
        self.path = Path(path)
        self.stamp = media_stamp(path)
        if expected is not None and self.stamp != expected:
            raise OSError("视频在扫描后已改变，请重新检测再处理")

    def verify(self, _stage=None):
        if media_stamp(self.path) != self.stamp:
            raise OSError("处理期间输入视频已改变，拒绝使用旧结果")
        return True
