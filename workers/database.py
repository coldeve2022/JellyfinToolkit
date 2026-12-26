"""数据库操作 — Jellyfin SQLite 跨库数据转移。

核心逻辑 `transfer_userdata()` 为纯函数（不依赖 Qt），可单元测试；
`CrossDBTransferWorker` 仅负责线程包装与信号发射。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from utils.db_transfer import latest_backup, transfer_userdata


class CrossDBTransferWorker(QThread):
    """ts → mp4 跨库播放记录转移 Worker（包装 transfer_userdata）。"""

    log = Signal(str)
    progress = Signal(int)
    finished = Signal(dict)  # 统计结果

    def __init__(self, data_dir: str, parent=None, *, source=None):
        super().__init__(parent)
        self.data_dir = Path(data_dir)
        self._source = source
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True

    def run(self) -> None:
        try:
            self.stats = self._transfer()
        except Exception as exc:
            self.log.emit(f"❌ 迁移中止：{exc}")
            self.stats = {"error": str(exc) or type(exc).__name__}
        self.finished.emit(self.stats)

    def _transfer(self) -> dict:
        if self._stopped:
            return {"cancelled": True}
        current_db = self.data_dir / "jellyfin.db"
        if not current_db.is_file():
            self.log.emit(f"❌ 找不到数据库: {current_db}")
            return {"error": "db_not_found"}

        backup = self._source or latest_backup(self.data_dir)
        if not backup or not backup.is_file():
            self.log.emit("❌ 未找到指定的历史备份，请重新选择。")
            return {"error": "no_backup"}

        self.log.emit(f"📦 旧库: {backup.name}")
        self.log.emit(f"📦 新库: {current_db.name}")

        # 操作前先为当前库做安全备份
        safe_backup = current_db.with_name(
            f"jellyfin.db.cross_backup_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
        )
        try:
            from utils.file_ops import snapshot_sqlite

            snapshot_sqlite(current_db, safe_backup)
            self.log.emit(f"✅ 当前库已备份至: {safe_backup.name}")
        except Exception as e:
            self.log.emit(f"❌ 备份当前库失败，已中止: {e}")
            return {"error": f"backup_failed: {e}"}
        if self._stopped:
            return {"cancelled": True}
        return transfer_userdata(
            backup,
            current_db,
            log=self.log.emit,
            progress=self.progress.emit,
            should_stop=lambda: self._stopped,
        )
