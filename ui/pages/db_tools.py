"""数据库工具页面 — 跨库播放记录转移 + 数据库结构检查。"""

from __future__ import annotations

from ui.services import busy, start_task, stop_page

import os
import sqlite3
from pathlib import Path

from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QProgressBar,
    QLineEdit,
    QTextEdit,
    QMessageBox,
    QFileDialog,
)
from PySide6.QtCore import QThread, Signal

from config import ToolkitConfig
from ui.widgets import LogPanel
from ui.glass import GlassTabWidget
from ui.workflow import ActionBar, PageHeader
from utils.db_transfer import latest_backup
from utils.video_preflight import local_input
from workers.database import CrossDBTransferWorker


class DBInspectWorker(QThread):
    """数据库结构检查线程。"""

    result = Signal(str)
    error = Signal(str)

    def __init__(self, db_path: str, parent=None, *, automatic=False):
        super().__init__(parent)
        self._db_path = db_path
        self._automatic = automatic
        self._stopped = False
        self._conn = None

    def stop(self) -> None:
        """请求中止：真实库表多、行数大，逐个 COUNT(*) 可能很慢，
        没有中止手段的话，关窗时线程停不下来会触发
        "QThread: Destroyed while thread is still running" 直接崩掉进程。"""
        self._stopped = True
        connection = self._conn
        if connection is not None:
            try:
                connection.interrupt()
            except sqlite3.ProgrammingError:
                pass  # The worker just closed the connection.

    def _fail(self, message):
        if not self._stopped:
            self.stats = {"error": message}
            self.error.emit(message)
            self.result.emit(message)

    def run(self) -> None:
        if self._stopped:
            return
        if self._automatic and not local_input(self._db_path):
            self.result.emit("网络或链接路径不会自动检查。请点「检查数据库结构」。")
            return
        if not os.path.isfile(self._db_path):
            self._fail("❌ 数据库文件不存在！")
            return

        conn = None
        try:
            path = Path(self._db_path).resolve()
            uri = path.as_uri() + "?mode=ro"
            if self._automatic:
                # No journal files or user-state samples during automatic preview.
                if path.stat().st_size > 16 * 1024 * 1024 or any(
                    Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal", "-shm")
                ):
                    self.result.emit("文件较大或存在活动日志，请手动检查数据库结构。")
                    return
                uri += "&immutable=1"
            conn = sqlite3.connect(uri, uri=True)
            self._conn = conn
            if self._automatic:
                import time
                deadline = time.monotonic() + 3
                conn.set_progress_handler(lambda: self._stopped or time.monotonic() > deadline, 1000)
            c = conn.cursor()

            lines = []
            c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                      + (" LIMIT 129" if self._automatic else ""))
            catalog = c.fetchall()
            if self._automatic and len(catalog) > 128:
                self.result.emit("数据表较多，请手动检查数据库结构。")
                return
            tables = [t[0] for t in catalog if not t[0].startswith("sqlite_")]
            lines.append(f"📊 共 {len(tables)} 个表: {', '.join(tables)}")
            lines.append("")

            for table in tables:
                if self._stopped:
                    lines.append("\n（已中止）")
                    return
                quoted = '"' + table.replace('"', '""') + '"'
                c.execute(f"SELECT COUNT(*) FROM {quoted}")
                count = c.fetchone()[0]
                c.execute(f"PRAGMA table_info({quoted})")
                cols = [(col[1], col[2]) for col in c.fetchall()]
                col_str = ", ".join(f"{n}({t})" for n, t in cols[:10])
                if len(cols) > 10:
                    col_str += f" ... (+{len(cols) - 10})"
                lines.append(f"  {table}: {count} 行 | {col_str}")

            if self._automatic:
                lines.insert(0, "只读结构预览。需要检查 .ts 残留或播放记录样例时，请点「检查数据库结构」。")
                if not self._stopped:
                    self.result.emit("\n".join(lines))
                return
            # 检查 .ts 残留
            try:
                c.execute("SELECT COUNT(*) FROM BaseItems WHERE Path LIKE '%.ts'")
                ts = c.fetchone()[0]
                if ts:
                    lines.append(f"\n⚠️  仍有 {ts} 条 .ts 记录残留在 BaseItems 表中")
            except sqlite3.Error as exc:
                lines.append(f"无法检查 .ts 记录：{exc}")

            # 抽查 UserData 真实数据（收藏/播放进度/评分等）
            try:
                lines.append("\n📋 UserData 抽查（有收藏或进度的记录，最多 5 条）:")
                c.execute("""
                    SELECT ItemId, CustomDataKey, IsFavorite, PlaybackPositionTicks,
                           PlayCount, Rating, LastPlayedDate
                    FROM UserData
                    WHERE IsFavorite = 1 OR PlaybackPositionTicks > 0
                    LIMIT 5
                """)
                rows = c.fetchall()
                if not rows:
                    c.execute(
                        "SELECT ItemId, CustomDataKey, IsFavorite, "
                        "PlaybackPositionTicks, PlayCount, Rating, LastPlayedDate "
                        "FROM UserData LIMIT 5"
                    )
                    rows = c.fetchall()
                for row in rows:
                    item_id, key, fav, pos, count, rating, played = row
                    lines.append(
                        f"  ItemId={item_id} | Key={key} | 收藏={fav} "
                        f"| 进度={pos} | 次数={count} | 评分={rating} | 看过={played}"
                    )
                if not rows:
                    lines.append("  该库暂无任何 UserData 记录")
            except sqlite3.Error as exc:
                lines.append(f"无法抽查播放记录：{exc}")

            if not self._stopped:
                self.result.emit("\n".join(lines))

        except Exception as e:
            self._fail(f"❌ 检查异常: {e}")
        finally:
            self._conn = None
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass


class DBToolsPage(QWidget):
    """数据库工具页面。"""

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._transfer_worker: CrossDBTransferWorker | None = None
        self._inspector: DBInspectWorker | None = None
        self._setup_ui()

    def _initial_db_path(self) -> str:
        """优先用配置里的路径；没配就用自动解析（含自动检测）出来的库文件路径。"""
        if getattr(self.cfg, "jellyfin_db_path", ""):
            return self.cfg.jellyfin_db_path
        from utils import library_source

        try:
            kind, opts = library_source.resolve(self.cfg)
        except library_source.SourceUnavailable:
            return ""
        return str(opts.get("path", "")) if kind == library_source.SOURCE_DB else ""

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(16)

        layout.addWidget(PageHeader("数据库工具", "选择本地数据库，先只读检查，再决定是否转移播放记录。"))

        # ── 数据库路径 ──
        # 本页要**写**库文件（跨库转移播放记录），所以必须拿到真实的本地库文件；
        # 「服务器 API」模式下没有库文件，这里就留空让用户自己「浏览」。
        path_lay = QHBoxLayout()
        self.db_path_input = QLineEdit(self._initial_db_path())
        self.db_path_input.setPlaceholderText(
            "本地 Jellyfin 或 Emby 数据库路径"
        )
        self.db_path_input.setAccessibleName("媒体库数据库路径")
        path_lay.addWidget(self.db_path_input)
        browse_btn = QPushButton("浏览")
        browse_btn.clicked.connect(self._browse_db)
        path_lay.addWidget(browse_btn)
        layout.addLayout(path_lay)
        self.tabs = GlassTabWidget()
        layout.addWidget(self.tabs, 1)

        # ── 跨库转移 ──
        trans_group = QWidget()
        trans_lay = QVBoxLayout(trans_group)

        trans_hint = QLabel(
            "从同目录的旧库备份恢复播放记录、收藏和进度。"
            "仅支持本地 jellyfin.db，请先停止服务器。"
        )
        trans_hint.setProperty("cssClass", "subtitle")
        trans_hint.setWordWrap(True)
        trans_lay.addWidget(trans_hint)

        self.trans_log = LogPanel()
        self.trans_log.setPlaceholderText("审阅时会列出来源备份和目标库。确认前不会写入。")
        trans_lay.addWidget(self.trans_log, 1)

        self.trans_progress = QProgressBar()
        self.trans_progress.setValue(0)
        self.btn_transfer = QPushButton("审阅并转移…")
        self.btn_transfer.setProperty("cssClass", "accent")
        self.btn_transfer.clicked.connect(self._start_transfer)

        self.btn_trans_stop = QPushButton("停止")
        self.btn_trans_stop.setEnabled(False)
        self.btn_trans_stop.clicked.connect(self._stop_transfer)
        trans_lay.addWidget(ActionBar(self.btn_transfer, running=(self.btn_trans_stop,),
                                      progress=self.trans_progress))

        # ── 数据库检查 ──
        inspect_group = QWidget()
        inspect_lay = QVBoxLayout(inspect_group)

        self.inspect_output = QTextEdit()
        self.db_path_input.textChanged.connect(self.inspect_output.clear)
        self.db_path_input.textChanged.connect(self.trans_log.clear)
        self.db_path_input.textChanged.connect(lambda: self.trans_progress.setValue(0))
        self.inspect_output.setReadOnly(True)
        self.inspect_output.setPlaceholderText("选择数据库后，检查表结构、行数和播放记录样例。")
        inspect_lay.addWidget(self.inspect_output, 1)

        inspect_btn = QPushButton("检查数据库结构")
        inspect_btn.clicked.connect(self._inspect_db)
        self.btn_inspect_stop = QPushButton("停止检查")
        self.btn_inspect_stop.setEnabled(False)
        self.btn_inspect_stop.clicked.connect(self._stop_inspection)
        inspect_lay.addWidget(ActionBar(inspect_btn, running=(self.btn_inspect_stop,)))
        self.tabs.addTab(inspect_group, "只读检查")
        self.tabs.addTab(trans_group, "转移播放记录（.ts → .mp4）")

    def _browse_db(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择 Jellyfin 数据库",
            "",
            "SQLite 数据库 (*.db);;所有文件 (*.*)",
        )
        if path:
            self.db_path_input.setText(path)
            if self.tabs.currentIndex() == 0:
                self._inspect_db(automatic=True)

    def _get_data_dir(self) -> str:
        db_path = self.db_path_input.text().strip()
        return str(Path(db_path).parent)

    # ── 跨库转移 ──
    def _start_transfer(self) -> None:
        if busy(self, mutating=True):
            return
        if not self.db_path_input.text().strip():
            self.trans_log.log_warning("请先选择目标数据库 jellyfin.db。")
            return
        selected = Path(self.db_path_input.text().strip())
        if selected.name.lower() != "jellyfin.db":
            self.trans_log.log_warning("迁移目标必须是本地 jellyfin.db，其他数据库可使用只读检查。")
            return
        data_dir = self._get_data_dir()
        if not os.path.isfile(os.path.join(data_dir, "jellyfin.db")):
            self.trans_log.log_warning("所选路径下找不到 jellyfin.db。")
            return
        try:
            backup = latest_backup(data_dir)
        except OSError as exc:
            QMessageBox.warning(self, "无法读取备份", str(exc))
            return
        if not backup:
            self.trans_log.log_warning("同目录未找到 jellyfin.db.backup_* 备份。")
            return
        if (
            QMessageBox.question(
                self,
                "确认数据库迁移目标",
                f"目标库：{selected}\n来源备份：{backup.name}\n请先停止服务器。迁移会保留快照，确认继续？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return

        self.btn_transfer.setEnabled(False)
        self.btn_trans_stop.setEnabled(True)
        self.trans_log.clear()
        self.trans_progress.setValue(0)

        self._transfer_worker = CrossDBTransferWorker(data_dir, source=backup)
        self._transfer_worker.log.connect(self.trans_log.log)
        self._transfer_worker.progress.connect(self.trans_progress.setValue)
        self._transfer_worker.finished.connect(self._on_transfer_done)
        if start_task(self, self._transfer_worker):
            self.tabs.setTabEnabled(0, False)
        else:
            self.btn_transfer.setEnabled(True)
            self.btn_trans_stop.setEnabled(False)

    def _stop_transfer(self) -> None:
        if self._transfer_worker and self._transfer_worker.isRunning():
            self._transfer_worker.stop()
            self.btn_transfer.setEnabled(False)
            self.btn_trans_stop.setEnabled(False)

    def _on_transfer_done(self, stats: dict) -> None:
        self.tabs.setTabEnabled(0, True)
        self.btn_transfer.setEnabled(True)
        self.btn_trans_stop.setEnabled(False)
        if stats.get("cancelled"):
            self.trans_progress.setValue(0)
            self.trans_log.log_warning("迁移已取消，未提交播放记录。")
        elif stats.get("error"):
            self.trans_progress.setValue(0)
        else:
            self.trans_progress.setValue(100)
            self.inspect_output.clear()

    # ── 数据库检查 ──
    def _inspect_db(self, *, automatic=False) -> None:
        if busy(self):
            return
        if self._inspector and self._inspector.isRunning():
            return  # 防重复点击启动多个线程
        db_path = self.db_path_input.text().strip()
        if not db_path:
            self.inspect_output.setPlainText("请先选择需要检查的数据库文件。")
            return
        self.inspect_output.setPlainText("正在只读检查数据库…")
        self._inspector = DBInspectWorker(db_path, automatic=automatic)
        self._inspector.result.connect(self._show_inspection)
        self._inspector.finished.connect(self._inspection_finished)
        started = start_task(self, self._inspector, "检查数据库结构")
        self.tabs.setTabEnabled(1, not started)
        self.btn_inspect_stop.setEnabled(started)
        if not started:
            self.inspect_output.setPlainText("未能启动检查，请查看任务中心。")

    def _show_inspection(self, result):
        if self.sender() is self._inspector and self._inspector._db_path == self.db_path_input.text().strip():
            self.inspect_output.setPlainText(result)

    def _stop_inspection(self):
        if self._inspector and self._inspector.isRunning():
            self._inspector.stop()
            self.inspect_output.setPlainText("正在停止只读检查…")
        self.btn_inspect_stop.setEnabled(False)

    def _inspection_finished(self):
        self.tabs.setTabEnabled(1, True)
        if self._inspector._stopped:
            self.inspect_output.setPlainText("已取消检查。")
        self.btn_inspect_stop.setEnabled(False)

    def shutdown(self) -> None:
        stop_page(self)
