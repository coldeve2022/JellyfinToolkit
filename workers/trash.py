"""批量移入回收站后台线程。"""

from __future__ import annotations

import os

from PySide6.QtCore import QThread, Signal

from utils.trash import DeleteJournal, trash_file
from utils.task_progress import BatchProgress


class TrashWorker(QThread):
    """逐条把文件移入回收站，带进度/日志/统计。"""

    log = Signal(str)
    progress = Signal(int)
    task_status = Signal(object)
    finished = Signal(dict)  # {"ok": int, "fail": int, "fails": [(path, err)]}

    def __init__(
        self, targets: list, journal: DeleteJournal | None = None, reason: str = "", parent=None,
        *, retained_versions=None,
    ):
        """targets: list[tuple(path, size_bytes|None)]"""
        super().__init__(parent)
        self.targets = targets
        self.journal = journal
        self.reason = reason
        self._retained_versions = retained_versions
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True

    def _has_other_version(self, path):
        if self._retained_versions is None:
            return True  # The manual archive workflow has no duplicate groups.
        for other in self._retained_versions.get(path, ()):
            try:
                if os.path.isfile(other) and not os.path.islink(other) and not os.path.samefile(path, other):
                    return True
            except OSError:
                continue
        return False

    def run(self) -> None:
        ok = fail = 0
        error = ""
        fails: list = []
        total = len(self.targets)
        batch = BatchProgress(total, "可恢复隔离", self.task_status.emit)
        for i, (path, size) in enumerate(self.targets):
            if self._stopped:
                break
            batch.start(str(path))
            try:
                if not self._has_other_version(path):
                    succ, err = False, "保留版本已不可用，已跳过以免归档最后一份"
                else:
                    succ, err = trash_file(path, should_stop=lambda: self._stopped)
            except Exception as exc:
                succ, err = False, str(exc)
            if self._stopped and not succ:
                self.log.emit(f"隔离中断：{path} — {err}")
                break
            batch.finish(succ)
            if succ:
                ok += 1
                if self.journal:
                    try:
                        self.journal.record(path, size, self.reason)
                    except Exception as exc:
                        error = f"已隔离 {path}，但删除历史写入失败，队列已停止：{exc}"
                        self.log.emit(error)
                        self.progress.emit(int((i + 1) / total * 100))
                        break
                self.log.emit(f"🗑️ 已安全隔离（可恢复）: {path} — {err}")
            else:
                fail += 1
                fails.append((path, err))
                self.log.emit(f"❌ 失败(已保留原文件): {path} — {err}")
            if total:
                self.progress.emit(int((i + 1) / total * 100))
        self.log.emit(f"{'已停止' if self._stopped or error else '完成'}：成功 {ok} / 失败 {fail}")
        self.finished.emit({"ok": ok, "fail": fail, "fails": fails, "cancelled": self._stopped,
                            "error": error})
