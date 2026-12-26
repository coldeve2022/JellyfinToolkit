"""Actual task monitoring and recoverable operation history."""

from __future__ import annotations

from PySide6.QtCore import Qt, QSignalBlocker, QTimer, QThread, Signal
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QCheckBox,
    QFrame,
    QSizePolicy,
)
from ui.services import TaskManager, CallWorker, start_task, stop_page, busy
from ui.glass import GlassTabWidget
from ui.workflow import PageHeader
from ui.routes import ROUTES
from ui.services import events, analysis_worker, accept_snapshot, state_context

from utils.task_progress import (
    ACTIVE, BatchProgress, COUNT_HINT, ETA_HINT, task_counts, task_eta, task_item_timing, task_percent,
    task_status, task_summary, preferred_active,
)


class _RestoreWorker(QThread):
    """Return committed rows even when the remaining restore is cancelled."""

    task_status = Signal(object)
    result = Signal(list)
    error = Signal(str)

    def __init__(self, selected):
        super().__init__()
        self.selected = selected
        self._stopped = False

    def stop(self):
        self._stopped = True

    def _restore_one(self, kind, operation_id):
        from utils.file_ops import OperationJournal
        from utils.merge_archive import restore_session

        if kind == "merge_session":
            stats = restore_session(operation_id, should_stop=lambda: self._stopped)
            return {"ok": not stats["fail"] and not stats["cancelled"] and stats["ok"] > 0,
                    "error": "；".join(str(reason) for _, reason in stats["fails"]),
                    "changed": bool(stats["ok"])}
        return OperationJournal().restore(operation_id, should_stop=lambda: self._stopped)

    def run(self):
        rows = []
        batch = BatchProgress(len(self.selected), "恢复备份", self.task_status.emit)
        try:
            for index, (kind, operation_id) in enumerate(self.selected, 1):
                if self._stopped:
                    break
                batch.start(f"备份记录 {index}")
                row = self._restore_one(kind, operation_id)
                if self._stopped and not row["ok"]:
                    break
                rows.append(dict(row, key=(kind, operation_id)))
                batch.finish(row["ok"])
        except Exception as exc:
            self.error.emit(str(exc) or "恢复意外中止，请核对操作记录。")
        finally:
            self.result.emit(rows)


class _TaskTitle(QLabel):
    """Keep the filename suffix visible without giving long names a taller card."""

    def set_title(self, title):
        self.setToolTip(title)
        self.setAccessibleName(title)
        self._elide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()

    def _elide(self):
        self.setText(self.fontMetrics().elidedText(self.accessibleName(), Qt.ElideMiddle, self.width()))


class TaskCenterPage(QWidget):
    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.manager = TaskManager.instance()
        self._worker = None
        root = QVBoxLayout(self)
        root.addWidget(PageHeader("任务中心"))
        tabs = self.tabs = GlassTabWidget()
        tabs.addTab(self._task_tab(), "任务与历史")
        backup_page = QWidget()
        backup_layout = QVBoxLayout(backup_page)
        hint = QLabel("选中备份后确认恢复。遇到文件冲突会保留现有文件。")
        hint.setWordWrap(True)
        backup_layout.addWidget(hint)
        actions = QHBoxLayout()
        refresh = self.btn_refresh = QPushButton("刷新备份记录")
        refresh.clicked.connect(self._load_backups)
        actions.addWidget(refresh)
        restore = self.btn_restore = QPushButton("恢复选中备份…")
        restore.setEnabled(False)
        restore.setProperty("cssClass", "accent")
        restore.clicked.connect(self._restore_selected)
        actions.addWidget(restore)
        actions.addStretch()
        backup_layout.addLayout(actions)
        self.backups = self._table(["动作", "状态", "原路径", "目标 / 备份", "记录时间"])
        self.backups.setAccessibleName("可恢复备份")
        self.backups.itemSelectionChanged.connect(self._sync_restore_action)
        backup_layout.addWidget(self.backups, 1)
        self.backup_details = QPlainTextEdit()
        self.backup_details.setReadOnly(True)
        self.backup_details.setMaximumHeight(105)
        self.backup_details.setPlaceholderText("打开时自动读取备份，必要时可手动刷新。")
        backup_layout.addWidget(self.backup_details)
        tabs.addTab(backup_page, "文件备份与删除恢复")
        migration_page = QWidget()
        migration_layout = QVBoxLayout(migration_page)
        self.migration_hint = QLabel(
            "先采集当前库及观看用户，再预览旧标签；仅勾选匹配项迁入当前用户，原记录保留。"
        )
        self.migration_hint.setWordWrap(True)
        migration_layout.addWidget(self.migration_hint)
        migration_actions = QHBoxLayout()
        preview = QPushButton("扫描并预览旧标签")
        preview.clicked.connect(self._preview_legacy)
        migration_actions.addWidget(preview)
        self.btn_adopt_legacy = QPushButton("采纳勾选旧标签…")
        self.btn_adopt_legacy.setEnabled(False)
        self.btn_adopt_legacy.clicked.connect(self._adopt_legacy)
        migration_actions.addWidget(self.btn_adopt_legacy)
        migration_layout.addLayout(migration_actions)
        self.migration = self._table(["采纳", "作品", "旧标签", "媒体ID"])
        self.migration.setAccessibleName("待核对的旧标签")
        self.migration.itemChanged.connect(self._sync_adoption)
        migration_layout.addWidget(self.migration, 1)
        tabs.addTab(migration_page, "旧反馈迁移")
        self._migration_items = []
        self._migration_context = None
        self._backups_dirty = True
        self._backup_revision = 0
        tabs.currentChanged.connect(self._tab_changed)
        events.media_changed.connect(self._mark_backups_dirty)
        events.subtitles_changed.connect(self._mark_backups_dirty)
        events.config_changed.connect(self._invalidate_migration)
        root.addWidget(tabs, 1)
        self._rows = {}
        self._live = set()
        self._log_id = None
        self._log_count = 0
        self._pinned = set()
        self._reading_history = False
        self.tasks.itemSelectionChanged.connect(self._manual_selection)
        self.tasks.itemClicked.connect(self._manual_selection)
        self.tasks.itemDoubleClicked.connect(self._open_origin)
        self.manager.changed.connect(self._refresh_tasks)
        self._refresh_tasks()

    def _task_tab(self):
        page = QWidget()
        page.setProperty("taskInteractive", True)
        layout = QVBoxLayout(page)
        self.history_notice = QLabel()
        self.history_notice.setTextFormat(Qt.PlainText)
        self.history_notice.setWordWrap(True)
        layout.addWidget(self.history_notice)
        card = QFrame()
        card.setObjectName("task-summary-card")
        presentation = QVBoxLayout(card)
        presentation.setContentsMargins(14, 8, 14, 10)
        presentation.setSpacing(4)
        head = QHBoxLayout()
        self.focus_title = _TaskTitle()
        self.focus_title.setTextFormat(Qt.PlainText)
        self.focus_title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        head.addWidget(self.focus_title, 1)
        self.btn_origin = QPushButton()
        self.btn_origin.setToolTip("查看任务来源页，不会重跑任务")
        self.btn_origin.clicked.connect(self._open_origin)
        self.btn_origin.hide()
        head.addWidget(self.btn_origin)
        self.btn_stop = QPushButton("停止选中任务")
        self.btn_stop.clicked.connect(self._stop_selected)
        head.addWidget(self.btn_stop)
        presentation.addLayout(head)
        self.summary = QLabel()
        self.summary.setProperty("cssClass", "task-metrics")
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.PlainText)
        self.summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.summary.setToolTip(COUNT_HINT + "\n" + ETA_HINT)
        presentation.addWidget(self.summary)
        self.outcome = QLabel()
        self.outcome.setProperty("cssClass", "subtitle")
        self.outcome.setWordWrap(True)
        presentation.addWidget(self.outcome)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setAccessibleName("选中任务的进度")
        presentation.addWidget(self.progress)
        layout.addWidget(card)
        self.tasks = self._table([
            "任务", "状态", "进度", "开始", "结束", "阶段 / 明细", "当前", "已完成 / 总数", "预计剩余",
        ])
        # Keep identifiers of existing columns stable. Counts stay next to
        # progress even on narrow screens, timestamps can scroll off to the right.
        header = self.tasks.horizontalHeader()
        for column, width in enumerate((142, 86, 62, 169, 169, 220, 88, 104, 114)):
            header.resizeSection(column, width)
        for column in (6, 7, 8):
            header.moveSection(header.visualIndex(column), column - 3)
        self.tasks.horizontalHeaderItem(7).setToolTip(COUNT_HINT)
        self.tasks.horizontalHeaderItem(8).setToolTip(ETA_HINT)
        self.tasks.setAccessibleName("任务与历史")
        layout.addWidget(self.tasks, 2)
        logs = QHBoxLayout()
        logs.addWidget(QLabel("任务日志 · 本次会话最近 200 行"), 1)
        self.follow = QCheckBox("跟随日志")
        self.follow.setChecked(True)
        self.follow.setToolTip("取消勾选可暂停显示，任务和统计会继续更新。")
        logs.addWidget(self.follow)
        layout.addLayout(logs)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setAccessibleName("任务日志")
        self.details.setMaximumBlockCount(200)
        self.details.verticalScrollBar().actionTriggered.connect(self._scroll_log)
        self.details.verticalScrollBar().rangeChanged.connect(self._follow_end)
        self.details.setPlaceholderText("选中任务后可查看本次会话的日志，历史记录仅保存统计。")
        layout.addWidget(self.details, 1)
        self.follow.toggled.connect(self._refresh_tasks)
        return page

    def _mark_backups_dirty(self, *_):
        self._backup_revision += 1
        self._backups_dirty = True

    def _tab_changed(self, index):
        if index == 1:
            QTimer.singleShot(0, self, self._ensure_backups)

    def _ensure_backups(self):
        if self.isVisible() and self.tabs.currentIndex() == 1 and self._backups_dirty and not busy(self):
            self._load_backups()

    def showEvent(self, event):
        super().showEvent(event)
        self._show_details()
        self._tab_changed(self.tabs.currentIndex())

    def _open_origin(self, *_):
        index = self.btn_origin.property("originIndex")
        window = self.window()
        batch = self.btn_origin.property("intakeId")
        if batch and hasattr(window, "open_intake"):
            window.open_intake(batch_id=batch)
            return
        if index is not None and hasattr(window, "_navigate") and index < len(window._pages):
            window._navigate(index)

    def _scroll_log(self):
        bar = self.details.verticalScrollBar()
        if bar.sliderPosition() < bar.maximum():
            self.follow.setChecked(False)

    def _follow_end(self):
        if self.follow.isChecked() and not self.details.textCursor().hasSelection():
            bar = self.details.verticalScrollBar()
            bar.setValue(bar.maximum())

    def _table(self, headers):
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        table.horizontalHeader().setStretchLastSection(True)
        table.verticalHeader().hide()
        return table

    def _refresh_tasks(self):
        warning = self.manager.history_warning
        self.history_notice.setVisible(bool(warning))
        self.history_notice.setText(warning.partition("\n")[0])
        self.history_notice.setToolTip(warning)
        # Mirror the bounded history by identity. Insertion offsets alone miss
        # new jobs once the manager starts dropping old finished records.
        records = self.manager.records
        by_id = {record["id"] for record in records}
        expired = self._rows.keys() - by_id
        if expired:
            with QSignalBlocker(self.tasks):
                for task_id in expired:
                    item, _ = self._rows.pop(task_id)
                    self.tasks.removeRow(item.row())
                self._live.difference_update(expired)
                self._pinned.difference_update(expired)
                self._reading_history = bool(self._pinned - self._live)
        new = [record for record in records if record["id"] not in self._rows]
        for record in new:
            self.tasks.insertRow(0)
            for column in range(self.tasks.columnCount()):
                item = QTableWidgetItem()
                item.setData(Qt.UserRole, record["id"])
                self.tasks.setItem(0, column, item)
            self._rows[record["id"]] = (self.tasks.item(0, 0), record)
            self._live.add(record["id"])
        for task_id in tuple(self._live):
            item, record = self._rows[task_id]
            row = item.row()
            current, counts = task_counts(record)
            values = [
                record["title"],
                task_status(record),
                task_percent(record),
                record["started"].replace("T", " "),
                record.get("ended", "—").replace("T", " "),
                record.get("detail") or record.get("phase", ""),
                current, counts, task_eta(record),
            ]
            for column, value in enumerate(values):
                item = self.tasks.item(row, column)
                if item.text() != value:
                    item.setText(value)
                    item.setToolTip(value)
            if record["status"] not in ACTIVE:
                self._live.discard(task_id)
        if not self._reading_history and not (self._pinned & self._live) and self.follow.isChecked():
            preferred = preferred_active(records) if self._live else None
            target = preferred["id"] if preferred else None
            if not target and (new or expired) and records and not self.tasks.selectedItems():
                target = records[-1]["id"]
            if target and self._log_id != target:
                with QSignalBlocker(self.tasks):
                    self.tasks.selectRow(self._rows[target][0].row())
        self._show_details()

    def _manual_selection(self):
        self._pinned = {item.data(Qt.UserRole) for item in self.tasks.selectedItems()}
        self._reading_history = bool(self._pinned - self._live)
        self._show_details()

    def _show_details(self):
        selected = self.tasks.selectedItems()
        batch = self._rows[selected[0].data(Qt.UserRole)][1].get("intake_id") if selected else None
        self.btn_origin.setProperty("intakeId", batch)
        origin = self._rows[selected[0].data(Qt.UserRole)][1].get("origin") if selected else None
        index = next((i for i, route in enumerate(ROUTES) if route.module == origin), None)
        if origin == "tasks" or not hasattr(self.window(), "_navigate"):
            index = None
        self.btn_origin.setProperty("originIndex", index)
        if index is not None:
            self.btn_origin.setText(f"返回{ROUTES[index].label}")
        if batch and hasattr(self.window(), "open_intake"):
            self.btn_origin.setText("查看入库批次")
            self.btn_origin.show()
        else:
            self.btn_origin.setVisible(index is not None)
        can_stop = any(self._rows[item.data(Qt.UserRole)][1]["status"] == "running" for item in selected)
        self.btn_stop.setEnabled(can_stop)
        self.btn_stop.setVisible(can_stop)
        self.progress.setVisible(bool(selected))
        self.summary.setVisible(bool(selected))
        if not selected:
            self.focus_title.set_title("选择一项任务查看详情" if self._rows else "暂无任务")
            self.summary.clear()
            self.outcome.hide()
            self.details.clear()
            self._log_id = None
            return
        task_id = selected[0].data(Qt.UserRole)
        record = self._rows[task_id][1]
        scan = record.get("scan", {})
        title = record["title"]
        if (scan.get("current") or scan.get("indices")) and record["status"] in ACTIVE:
            title += " · " + record["detail"]
        self.focus_title.set_title(title)
        self.summary.setText(task_summary(record))
        self.outcome.setVisible("success" in scan)
        if "success" in scan:
            outcome = (f"成功 {scan['success']}　失败 {scan.get('failed', 0)}"
                       f"　跳过 {scan.get('skipped', 0)}")
            timing = task_item_timing(record)
            if timing:
                outcome = f"{timing}　·　{outcome}"
            if scan.get("samples") and task_eta(record).startswith("约"):
                outcome += f"　·　按 {scan['samples']} 项成功用时估算"
            self.outcome.setText(outcome)
        samples = scan.get("samples", 0)
        basis = f"\n已采样 {samples} 项。" if samples else ""
        self.summary.setToolTip(COUNT_HINT + "\n" + ETA_HINT + basis)
        self.progress.setRange(0, 0 if record.get("indeterminate") and record["status"] in ACTIVE else 100)
        self.progress.setValue(record["progress"])
        changed = task_id != self._log_id
        if not changed and not self.follow.isChecked():
            return
        lines = record.get("logs", [])
        count = record.get("log_count", len(lines))
        error = record.get("error", "")
        if changed:
            self.details.clear()
            self._log_id = task_id
            self._log_count = 0
            self._log_error = ""
        if count > self._log_count:
            self.details.appendPlainText("\n".join(lines[-(count - self._log_count):]))
            self._log_count = count
        if error and error != self._log_error:
            self.details.appendPlainText(error)
            self._log_error = error
        self._follow_end()

    def _stop_selected(self):
        for task_id in {item.data(Qt.UserRole) for item in self.tasks.selectedItems()}:
            self.manager.stop(task_id)

    def _sync_restore_action(self):
        self.btn_restore.setEnabled(bool(self.backups.selectedItems()))

    def _load_backups(self):
        if busy(self):
            return

        def load(cancel):
            from utils.file_ops import OperationJournal
            from utils.trash import list_quarantine

            entries = []
            sessions = set()
            records = list(OperationJournal().all())
            quarantine_ids = {row["id"] for row in list_quarantine(records=records)}
            for entry in records:
                if cancel():
                    return []
                if entry["state"] == "rolled_back":
                    continue
                session = entry.get("session_id")
                if session:
                    if session not in sessions:
                        sessions.add(session)
                        entries.append(
                            ("merge_session", dict(entry, id=session, kind="整组分集合并恢复"))
                        )
                elif entry["kind"] == "quarantine":
                    if entry["id"] in quarantine_ids:
                        entries.append(("quarantine", entry))
                else:
                    entries.append(("operation", entry))
            return entries

        self.backups.clearSelection()
        self.backup_details.setPlainText("正在读取备份记录…")
        self._worker = CallWorker(load)
        self._worker.revision = self._backup_revision
        self._worker.result.connect(self._render_backups)
        self._worker.error.connect(self.backup_details.setPlainText)
        start_task(self, self._worker, "读取备份记录")

    def _render_backups(self, entries):
        if getattr(self.sender(), "revision", self._backup_revision) != self._backup_revision:
            self.backups.setRowCount(0)
            self.backup_details.setPlainText("读取期间记录发生变化，请刷新后再选择。")
            return
        self._backups_dirty = False
        self.backup_details.setPlainText(
            f"共 {len(entries)} 条记录，请选择需要恢复的备份。" if entries else "暂无备份记录。"
        )
        self.backups.setRowCount(0)
        for kind, entry in entries:
            row = self.backups.rowCount()
            self.backups.insertRow(row)
            values = [
                entry.get("kind", kind),
                entry.get("state", ""),
                entry.get("source") or entry.get("path", ""),
                entry.get("backup_path") or entry.get("target", ""),
                entry.get("created_at", ""),
            ]
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setToolTip(str(value))
                item.setData(Qt.UserRole, (kind, entry["id"]))
                self.backups.setItem(row, column, item)

    def _restore_selected(self):
        if busy(self, mutating=True):
            self.backup_details.setPlainText("当前有其他写入任务，请等待完成后重试。")
            return
        # The journal is newest first. Undo content edits before renames, even
        # when several operations share a timestamp or selection was reversed.
        selected = [
            self.backups.item(row, 0).data(Qt.UserRole)
            for row in range(self.backups.rowCount())
            if self.backups.item(row, 0).isSelected()
        ]
        if not selected:
            self.backup_details.setPlainText("请先刷新并选择要恢复的备份。")
            return
        revision = self._backup_revision
        if (
            QMessageBox.question(
                self,
                "审核恢复计划",
                f"恢复选中的 {len(selected)} 个备份。现有文件冲突时会拒绝覆盖。继续？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return
        if revision != self._backup_revision or busy(self, mutating=True):
            self.backup_details.setPlainText("确认期间记录或任务已变化，请刷新后重试。")
            return

        self.backups.clearSelection()
        self._worker = _RestoreWorker(selected)
        self._worker.result.connect(self._on_restored)
        self._worker.error.connect(self._restore_failed)
        self._restore_error = ""
        self.backup_details.setPlainText(f"正在按操作的逆序恢复 {len(selected)} 条记录…")
        if not start_task(self, self._worker, "恢复选中的文件备份", mutating=True):
            self.backup_details.setPlainText("恢复未启动，请检查任务中心后重试。")

    def _restore_failed(self, error):
        self._restore_error = error

    def _on_restored(self, result):
        restored = {row["key"] for row in result if row.get("ok") and "key" in row}
        errors = [str(row.get("error") or "恢复失败") for row in result if not row.get("ok")]
        for row in reversed(range(self.backups.rowCount())):
            if self.backups.item(row, 0).data(Qt.UserRole) in restored:
                self.backups.removeRow(row)
        remaining = len(self._worker.selected) - len(result)
        summary = f"已恢复 {len(result) - len(errors)} 条，失败 {len(errors)} 条。"
        if remaining:
            summary += f"还有 {remaining} 条未确认恢复，请刷新核对。"
        if self._restore_error:
            errors.append(self._restore_error)
        if self._worker._stopped:
            summary = "已停止。" + summary
        self.backup_details.setPlainText("\n".join([summary, *errors]))
        if remaining or any(row.get("ok") or row.get("changed") for row in result):
            events.media_changed.emit([])

    def shutdown(self):
        stop_page(self)

    def _invalidate_migration(self):
        self._migration_items = []
        self._migration_context = None
        self.migration.setRowCount(0)
        self.btn_adopt_legacy.setEnabled(False)

    def _preview_legacy(self):
        if busy(self):
            return
        self._invalidate_migration()
        self.migration_hint.setText("正在匹配当前库及观看用户的旧标签…")
        self._worker = analysis_worker(self.cfg, {})
        self._worker.finished.connect(self._on_legacy_preview)
        start_task(self, self._worker, "采集当前身份并预览旧标签")

    def _on_legacy_preview(self, data):
        if not accept_snapshot(self, data):
            self.migration_hint.setText(str(data.get("error") or "扫描已取消。"))
            return
        from config import DATA_DIR
        from utils.labels import preview_legacy_labels

        try:
            rows = preview_legacy_labels(DATA_DIR / "smart.db", self.cfg, data.get("items", []))
        except ValueError as exc:
            self.migration_hint.setText(str(exc))
            return
        self._migration_items = data.get("items", [])
        self._migration_context = state_context(self.cfg)
        with QSignalBlocker(self.migration):
            self.migration.setRowCount(len(rows))
            for index, row in enumerate(rows):
                checkbox = QTableWidgetItem()
                checkbox.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
                checkbox.setCheckState(Qt.Unchecked)
                checkbox.setData(Qt.UserRole, row["item_id"])
                self.migration.setItem(index, 0, checkbox)
                for column, key in enumerate(("name", "label", "item_id"), 1):
                    self.migration.setItem(index, column, QTableWidgetItem(row[key]))
        self._sync_adoption()
        self.migration_hint.setText(
            f"匹配 {len(rows)} 条旧反馈。已有当前标签的作品不会覆写；未采纳前旧保留/喜欢仍提供安全保护。"
        )

    def _sync_adoption(self):
        selected = any(
            self.migration.item(row, 0).checkState() == Qt.Checked
            for row in range(self.migration.rowCount())
        )
        self.btn_adopt_legacy.setEnabled(selected)

    def _adopt_legacy(self):
        if busy(self, mutating=True):
            return
        if self._migration_context != state_context(self.cfg):
            self._invalidate_migration()
            self.migration_hint.setText("来源或观看用户已改变，请重新预览。")
            return
        ids = [
            self.migration.item(row, 0).data(Qt.UserRole)
            for row in range(self.migration.rowCount())
            if self.migration.item(row, 0).checkState() == Qt.Checked
        ]
        if not ids:
            self.migration_hint.setText("请先勾选准备采纳的旧标签。")
            return
        detail = "\n".join(
            self.migration.item(row, 1).text() + " | " + self.migration.item(row, 2).text()
            for row in range(self.migration.rowCount())
            if self.migration.item(row, 0).checkState() == Qt.Checked
        )
        if (
            QMessageBox.question(
                self,
                "审核旧反馈迁移",
                detail + "\n\n将以上标签采纳到当前库及观看用户，保留旧记录。",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return
        from config import DATA_DIR
        from utils.labels import adopt_legacy_labels

        try:
            count = adopt_legacy_labels(DATA_DIR / "smart.db", self.cfg, self._migration_items, ids)
        except ValueError as exc:
            self.migration_hint.setText(str(exc))
            return
        events.labels_changed.emit()
        self._invalidate_migration()
        self.migration_hint.setText(f"已采纳 {count} 条旧标签；原记录已保留。")
