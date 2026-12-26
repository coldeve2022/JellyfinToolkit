"""删除暂存页 - 建议删除清单 → 一键移入可恢复隔离区(可恢复) + 删除日志。

删除红线：
- 只移入可恢复隔离区，绝不物理删除（失败保留原文件并提示）
- 破坏性操作二次确认
- 全程日志留痕 + 落库记录
"""

from __future__ import annotations

from ui.services import busy, start_task, stop_page, events, state_context, import_media

import os

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QProgressBar,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
    QStackedWidget,
    QHeaderView,
    QAbstractItemView,
    QFileDialog,
)

from config import DATA_DIR, ToolkitConfig
from ui import theme
from ui.widgets import LogPanel, DragDropListWidget, CoverThumbDelegate, ScrollableListDialog
from ui.table_tools import TableSearch, PathNumberItem
from ui.disclosure import Disclosure
from ui.workflow import ActionBar, ActionMenu, PageHeader
from utils import scoring
from utils.labels import LabelStore
from utils.media_filter import normalized_path, protected_media_paths
from utils.trash import DeleteJournal
from ui.services import analysis_worker, finish_analysis, continue_analysis, library_payload, after_stopped
from workers.scorer import AnalyzeWorker
from workers.trash import TrashWorker


def _size_str(n: int | None) -> str:
    if not n:
        return ""
    return f"{n / 1024 / 1024:.0f} MB"


class DeletePage(QWidget):
    """删除暂存页。"""

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._state_context = state_context(cfg)
        self.store = LabelStore(DATA_DIR / "smart.db", context=state_context(self.cfg))
        self.journal = DeleteJournal(DATA_DIR / "trash_journal.db")
        self.analyzer: AnalyzeWorker | None = None
        self.trash_worker: TrashWorker | None = None
        self.ai_worker = None
        self.labels: dict = self.store.all()
        events.labels_changed.connect(self._refresh_labels)
        self._delete_rows: list[dict] = []  # 建议删除(自动+人工标DELETE)
        self._manual_paths: set[str] = set()  # 手动添加的文件
        self._setup_ui()

    # ── UI ──
    def _refresh_labels(self):
        self.store = LabelStore(DATA_DIR / "smart.db", context=state_context(self.cfg))
        self.labels = self.store.all()

    def _setup_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 8)
        root.setSpacing(7)

        root.addWidget(PageHeader("删除暂存", "确认归档后，文件会移入隔离区。可在任务中心恢复。"))
        self.btn_load = QPushButton("加载建议")
        self.btn_load.setProperty("cssClass", "accent")
        self.btn_load.clicked.connect(self._load)
        self.btn_del_sel = QPushButton("归档选中…")
        self.btn_del_sel.setEnabled(False)
        self.btn_del_sel.clicked.connect(lambda: self._trash(selected_only=True))
        self.btn_del_all = QPushButton("归档可见项…")
        self.btn_del_all.clicked.connect(lambda: self._trash(selected_only=False))
        self.btn_sel_all = QPushButton("全选可见项")
        self.btn_sel_all.clicked.connect(self._select_all)
        self.btn_sel_clear = QPushButton("清除选择")
        self.btn_sel_clear.clicked.connect(self._clear_selection)
        self.btn_ai = QPushButton("AI 复核前 25 项")
        self.btn_ai.setToolTip("复核当前可见的前 25 项")
        self.btn_ai.clicked.connect(self._ai_recheck)
        self.override = QPushButton("覆盖 AI 保留…")
        self.override.clicked.connect(self._override_ai_keep)
        self.override.setEnabled(False)
        self.progress = QProgressBar()
        self.progress.setValue(0)

        self.summary = QLabel("尚未加载清单")
        self.summary.setWordWrap(True)
        root.addWidget(self.summary)

        from ui.glass import GlassTabWidget
        tabs = self.tabs = GlassTabWidget()
        # 清单表（含封面列：删除前可放大缩略图肉眼确认，防误删）
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["封面", "番号", "名称", "命中度", "理由", "大小"])
        # 全 Interactive + 固定初始宽：拖任意列只改该列（去掉 Stretch 联动）
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.Interactive)
        h.setSectionsMovable(True)
        h.setDefaultSectionSize(120)
        h.setMinimumSectionSize(70)
        h.setStretchLastSection(False)
        for index, width in enumerate((70, 110, 220, 85, 205, 90)):
            self.table.setColumnWidth(index, width)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setSortingEnabled(True)
        self.table.setItemDelegateForColumn(0, CoverThumbDelegate(self.table))
        self.table_search = TableSearch([self.table])
        self.table_search.input.setPlaceholderText("按名称、编号、理由或路径筛选")
        suggestion = QWidget()
        suggestion_layout = QVBoxLayout(suggestion)
        suggestion_layout.setContentsMargins(0, 6, 0, 0)
        suggestion_layout.addWidget(self.table_search)
        suggestion_layout.addWidget(self.table)
        tabs.addTab(suggestion, "建议清单")

        # 手动添加
        manual = QWidget()
        ml = QVBoxLayout(manual)
        btn_add = QPushButton("添加文件")
        btn_add.clicked.connect(self._add_files)
        btn_add_dir = QPushButton("添加文件夹")
        btn_add_dir.clicked.connect(self._add_dir)
        self.manual_list = DragDropListWidget()
        self.manual_list.paths_changed.connect(self._sync_manual_paths)
        self.manual_list.files_dropped.connect(self._add_paths)
        ml.addWidget(self.manual_list)
        tabs.addTab(manual, "手动添加")

        # 已删记录
        self.journal_tab = QTableWidget(0, 4)
        self.journal_tab.setHorizontalHeaderLabels(["归档时间", "大小", "原因", "路径"])
        jh = self.journal_tab.horizontalHeader()
        jh.setSectionResizeMode(QHeaderView.Interactive)
        jh.setDefaultSectionSize(120)
        jh.setMinimumSectionSize(70)
        jh.setStretchLastSection(False)
        self.journal_tab.setColumnWidth(3, 420)
        self.journal_tab.verticalHeader().setVisible(False)
        self.journal_tab.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tabs.addTab(self.journal_tab, "归档记录")

        self.selection_bar = QWidget()
        row = QHBoxLayout(self.selection_bar)
        row.setContentsMargins(0, 0, 0, 0)
        self.selected_count = QLabel()
        row.addWidget(self.selected_count, 1)
        self.selection_menu = ActionMenu("列表操作", (
            self.btn_sel_all, self.btn_sel_clear, None, self.btn_del_all,
        ))
        row.addWidget(self.selection_menu)
        row.addWidget(self.btn_del_sel)
        # Keep the tab strip under the pointer across all three modes.
        self._list_tools = QStackedWidget()
        self._list_tools.addWidget(self.selection_bar)
        self.journal_search = TableSearch([self.journal_tab])
        self.journal_search.input.setPlaceholderText("搜索归档时间、原因或路径")
        self._list_tools.addWidget(self.journal_search)
        root.addWidget(self._list_tools)
        root.addWidget(tabs, 1)
        self.log = LogPanel()
        self.logs = Disclosure("操作日志", self.log)
        self.logs.hide()
        self.log.textChanged.connect(lambda: self.logs.setVisible(not self.log.document().isEmpty()))
        root.addWidget(self.logs)
        self._action_footer = ActionBar(
            self.btn_load, more=(self.btn_ai, self.override), progress=self.progress
        )
        self._action_stack = QStackedWidget()
        self._action_stack.addWidget(self._action_footer)
        manual_actions = ActionBar(btn_add, secondary=(btn_add_dir,))
        manual_actions.set_leading(QLabel("也可直接拖入文件或文件夹"))
        self._action_stack.addWidget(manual_actions)
        refresh = QPushButton("刷新记录")
        refresh.clicked.connect(self._refresh_journal)
        history_actions = ActionBar(refresh)
        history_actions.set_leading(QLabel("归档文件可在任务中心恢复。"))
        self._action_stack.addWidget(history_actions)
        root.addWidget(self._action_stack)
        self.scope_controls = (self.btn_load,)

        tabs.currentChanged.connect(self._sync_tab)
        self.table.itemSelectionChanged.connect(self._sync_selection)
        self.manual_list.itemSelectionChanged.connect(self._sync_selection)
        self.table_search.input.textChanged.connect(self._sync_selection)
        self._refresh_journal()
        self._sync_tab(0)

    def _sync_selection(self, *_):
        manual = self.tabs.currentIndex() == 1
        view = self.manual_list if manual else self.table
        count = sum(not view.isRowHidden(index.row()) for index in view.selectionModel().selectedRows())
        self.selected_count.setText(f"已选 {count} 项" if count else "尚未选择文件")
        self.btn_del_sel.setEnabled(count > 0)
        self.btn_sel_clear.setEnabled(count > 0)
        if manual:
            any_visible = self.manual_list.count() > 0
        else:
            any_visible = any(not self.table.isRowHidden(row) for row in range(self.table.rowCount()))
        self.btn_sel_all.setEnabled(any_visible)
        self.btn_del_all.setEnabled(any_visible)
        self.btn_ai.setEnabled(any_visible and not manual)

    def _sync_tab(self, index):
        self._action_stack.setCurrentIndex(index)
        self._list_tools.setCurrentIndex(1 if index == 2 else 0)
        self.override.setEnabled(index == 0 and bool(getattr(self, "_ai_keep_nums", None)))
        self.btn_del_all.setText("归档全部手动项…" if index == 1 else "归档全部可见项…")
        self._sync_selection()
        if index == 2:
            self._refresh_journal()

    # ── 加载清单 ──
    def continue_from_library(self, payload):
        if not isinstance(payload, dict) or not payload.get("item_ids"):
            return False
        if not continue_analysis(self, payload, self._on_loaded):
            return False
        self.tabs.setCurrentIndex(0)
        return True

    def _load(self) -> None:
        if busy(self):
            return
        if self.analyzer and self.analyzer.isRunning():
            return
        self._refresh_labels()
        self.btn_load.setEnabled(False)
        self.log.clear()
        self.progress.setValue(0)
        self.analyzer = analysis_worker(
            self.cfg,
            self.labels,
            exclude_keywords=self.cfg.exclude_path_keywords,
            th_keep=self.cfg.score_th_keep / 100,
            th_delete=self.cfg.score_th_delete / 100,
        )
        self.analyzer.log.connect(self.log.log)
        self.analyzer.progress.connect(self.progress.setValue)
        self.analyzer.finished.connect(self._on_loaded)
        if not start_task(self, self.analyzer):
            self.btn_load.setEnabled(True)

    def _on_loaded(self, data: dict) -> None:
        self.btn_load.setEnabled(True)
        if not finish_analysis(self, data, "results"):
            return
        self._ai_override_paths = set()
        self._delete_rows = []
        requested = set(data.get("_requested_items", ()))
        blocked_paths = protected_media_paths(
            (row.item for row in data["results"]), self.labels, data.get("legacy_protection")
        )
        blocked = 0
        skipped = 0
        for r in data["results"]:
            if r.decision != scoring.DEC_DELETE or r.is_seen:
                continue
            it = r.item
            if requested and it.id not in requested:
                continue
            if normalized_path(it.path) in blocked_paths:
                blocked += 1
                continue
            # 排除 Jellyfin 附属文件(theme/缩略图/fanart 等) —— 不是作品，不该删除
            if r.is_junk:
                skipped += 1
                continue
            self._delete_rows.append(
                {
                    "num": it.num or "",
                    "name": it.name,
                    "hit": f"{r.s_content:.0%}",
                    "reason": r.reason,
                    "size": it.size,
                    "path": it.path,
                    "cover": it.cover,
                    "actors": list(it.actors),
                    "studios": list(it.studios),
                    "genres": list(it.genres),
                    "item_id": it.id,
                }
            )
        self._from_review = bool(requested)
        self.btn_load.setText("加载全部建议" if requested else "加载建议")
        if requested or hasattr(self, "_saved_search"):
            if requested and not hasattr(self, "_saved_search"):
                self._saved_search = self.table_search.input.text()
            self.table_search.input.clear()
            if not requested:
                self.table_search.input.setText(self._saved_search)
                del self._saved_search
        self._render_table()
        if requested:
            self.table.selectAll()
            self._sync_selection()
            self.log.log_info(f"已从打标页接收 {len(self._delete_rows)} 项。请复核，归档前可取消选择。")
        if blocked:
            self.log.log_warning(f"同一路径还有观看记录或保留标记，已排除 {blocked} 项。")
        self.log.log_success(f"建议删除 {len(self._delete_rows)} 条（排除附属文件 {skipped} 条）")
        after_stopped(self, self._sync_selection)

    # ── 手动添加 ──
    def _sync_manual_paths(self, paths: list) -> None:
        self._manual_paths = set(paths)
        self._update_summary()
        self._sync_selection()

    def _add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "选择要删除(移入可恢复隔离区)的文件",
            "",
            "视频 (*.mp4 *.mkv *.avi *.ts *.mov *.wmv *.flv *.rmvb);;所有文件 (*.*)",
        )
        self._add_paths(files)

    def _add_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择要删除(移入可恢复隔离区)的文件夹")
        if d:
            self._add_paths([d])

    def _add_paths(self, paths: list) -> None:
        if busy(self):
            return
        if import_media(self, paths, self._add_paths):
            return
        if paths:
            self.tabs.setCurrentIndex(1)
        previous = self.manual_list.count()
        self.manual_list.add_items(
            (os.path.basename(p), os.path.normpath(p)) for p in paths if os.path.isfile(p)
        )
        self.log.log_info(f"手动添加 {self.manual_list.count() - previous} 项")

    # ── 删除执行 ──
    def _trash(self, selected_only: bool) -> None:
        if busy(self, mutating=True):
            return
        if self.tabs.currentIndex() == 0 and getattr(self, "_library_generation", None) and not library_payload(self):
            self.summary.setText("库或反馈已更新，请重新加载建议再审阅。")
            return
        targets = self._planned_targets(selected_only)
        if not targets:
            QMessageBox.information(
                self, "没有待执行项", "当前范围没有可删除文件；AI建议保留项已排除。"
            )
            return
        total = sum(size or 0 for _, size in targets)
        size_note = f"（约 {_size_str(total)}）" if total else ""
        if not ScrollableListDialog.ask(
            self, title="审核归档计划",
            headline=f"将 {len(targets)} 项移入可恢复隔离区{size_note}",
            lines=[path for path, _ in targets], notes="可在任务中心恢复。", ok_text="确认归档",
        ):
            return
        if busy(self, mutating=True) or targets != self._planned_targets(selected_only):
            self.log.log_warning("选中范围、保护标记或任务状态已变化，请重新审阅归档计划。")
            return
        self.btn_del_sel.setEnabled(False)
        self.btn_del_all.setEnabled(False)
        self.progress.setValue(0)
        self.trash_worker = TrashWorker(targets, journal=self.journal, reason="删除暂存")
        self.trash_worker.log.connect(self.log.log)
        self.trash_worker.progress.connect(self.progress.setValue)
        self.trash_worker.finished.connect(self._on_trashed)
        if not start_task(self, self.trash_worker):
            self.btn_del_sel.setEnabled(True)
            self.btn_del_all.setEnabled(True)

    def _planned_targets(self, selected_only: bool) -> list:
        targets: list = []
        scope = self.tabs.currentIndex()
        if scope == 2 or (
            scope == 0 and getattr(self, "_library_generation", None) and not library_payload(self)
        ):
            return []
        if scope == 0:
            self.table_search.ensure_current()
        if scope == 1:
            paths = (
                [item.data(Qt.UserRole) for item in self.manual_list.selectedItems()]
                if selected_only
                else self.manual_list.get_all_paths()
            )
            targets = [(path, None) for path in paths]
        elif selected_only:
            sizes = {entry["path"]: entry["size"] for entry in self._delete_rows}
            for index in self.table.selectionModel().selectedRows():
                row = index.row()
                if self.table.isRowHidden(row):
                    continue
                item = self.table.item(row, 0)
                path = item.data(Qt.UserRole) if item else None
                if path:
                    targets.append((path, sizes.get(path)))
        else:
            targets = [(entry["path"], entry["size"]) for entry in self._delete_rows]
            if self.table_search.input.text().strip():
                visible = {self.table.item(row, 0).data(Qt.UserRole)
                           for row in range(self.table.rowCount())
                           if not self.table.isRowHidden(row) and self.table.item(row, 0)}
                targets = [(path, size) for path, size in targets if path in visible]
        protected = {
            row["path"]
            for row in self._delete_rows
            if row.get("num") in getattr(self, "_ai_keep_nums", set())
        }
        protected -= getattr(self, "_ai_override_paths", set())
        from utils import scoring

        fresh_labels = self.store.all()
        protected |= {
            row["path"]
            for row in self._delete_rows
            if fresh_labels.get(row.get("item_id")) in scoring.POSITIVE_LABELS
        }
        targets = [(path, size) for path, size in targets if path and path not in protected]
        # 去重
        seen = set()
        uniq = []
        for p, s in targets:
            if p not in seen:
                seen.add(p)
                uniq.append((p, s))
        return uniq

    def _override_ai_keep(self):
        if busy(self):
            return
        paths = {
            item.data(Qt.UserRole) for item in self.table.selectedItems() if item.data(Qt.UserRole)
        }
        paths &= {
            row["path"]
            for row in self._delete_rows
            if row.get("num") in getattr(self, "_ai_keep_nums", set())
        }
        if not paths:
            self.log.log_warning("请先选择带有 AI 保留建议的作品。")
            return
        if (
            QMessageBox.question(
                self,
                "明确覆盖AI保留建议",
                "\n".join(sorted(paths))
                + "\n\n这些项将重新允许进入删除计划；之后仍需审核执行。确认覆盖？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            == QMessageBox.Yes
        ):
            self._ai_override_paths = getattr(self, "_ai_override_paths", set()) | paths

    def _on_trashed(self, stats: dict) -> None:
        if stats.get("ok"):
            events.media_changed.emit([])
        self.progress.setValue(
            0 if stats.get("error") or stats.get("fail") or stats.get("cancelled") else 100
        )
        if stats.get("error") or stats.get("fail"):
            QMessageBox.warning(
                self,
                "归档部分失败",
                str(stats.get("error") or stats.get("fails") or "部分文件归档失败，原文件已保留。"),
            )
        # 从清单移除已移入可恢复隔离区的（按存在性过滤）
        self._delete_rows = [d for d in self._delete_rows if os.path.exists(d["path"])]
        self._manual_paths = {p for p in self._manual_paths if os.path.exists(p)}
        for idx in range(self.manual_list.count() - 1, -1, -1):
            if not os.path.exists(self.manual_list.item(idx).data(Qt.UserRole)):
                self.manual_list.takeItem(idx)
        self._render_table()
        self._refresh_journal()
        after_stopped(self, self._sync_selection)

    # ── AI 二次复核 ──
    def _select_all(self) -> None:
        if self.tabs.currentIndex() == 1:
            self.manual_list.selectAll()
        elif self.tabs.currentIndex() == 0:
            self.table.selectAll()

    def _clear_selection(self):
        (self.table, self.manual_list, self.journal_tab)[self.tabs.currentIndex()].clearSelection()

    def _ai_recheck(self) -> None:
        if busy(self):
            return
        from workers.ai import AIRecheckWorker

        if not self._delete_rows:
            QMessageBox.information(self, "提示", "请先加载建议删除清单")
            return
        if not self.cfg.ai_enabled:
            QMessageBox.information(
                self,
                "未启用 AI",
                "请在「设置」→「本地 AI 二次校验」启用并配置本地 LLM（如 Ollama）。",
            )
            return
        self.table_search.ensure_current()
        by_path = {d["path"]: d for d in self._delete_rows}
        visible = [
            by_path[cell.data(Qt.UserRole)]
            for row in range(self.table.rowCount())
            if not self.table.isRowHidden(row) and (cell := self.table.item(row, 0))
            and cell.data(Qt.UserRole) in by_path
        ]
        if not visible:
            self.log.log_warning("当前筛选没有可复核的作品。")
            return
        candidates = [
            {
                "item_id": d.get("item_id") or d["path"],
                "num": d["num"],
                "name": d["name"],
                "hit": d["hit"],
                "reason": d["reason"],
                "actors": d.get("actors", []) or [],
                "studios": d.get("studios", []) or [],
                "genres": d.get("genres", []) or [],
            }
            for d in visible[:25]
        ]
        self.btn_ai.setEnabled(False)
        self._ai_keep_nums = set(getattr(self, "_ai_keep_nums", ()))
        self._ai_override_paths = set()
        self.log.log_info(f"🤖 正在请求本地 LLM 复核前 {min(len(candidates), 25)} 条（防误删）…")
        self.ai_worker = AIRecheckWorker(
            candidates, self.cfg.ai_base_url, self.cfg.ai_key, self.cfg.ai_model
        )
        self.ai_worker.log.connect(self.log.log)
        self.ai_worker.result.connect(self._collect_keep)
        self.ai_worker.verdict.connect(self._collect_keep_verdict)
        self.ai_worker.finished.connect(self._on_ai_recheck_done)
        start_task(self, self.ai_worker)

    def _collect_keep(self, text: str) -> None:
        import re as _re

        for line in _re.split(r"[\r\n]+", str(text)) if text else []:
            m = _re.match(r"\s*([A-Za-z0-9\-]+)\s*[:：]\s*KEEP\b", line.strip().upper())
            if m:
                num = line.strip().split(":")[0].strip().split("：")[0].strip()
                self._ai_keep_nums.add(num)

    def _collect_keep_verdict(self, data):
        if data.get("verdict") == "KEEP":
            item_id = data.get("item_id")
            for row in self._delete_rows:
                if (row.get("item_id") or row["path"]) == item_id:
                    self._ai_keep_nums.add(row.get("num", ""))

    def _on_ai_recheck_done(self, data=None) -> None:
        self.btn_ai.setEnabled(True)
        self._sync_tab(self.tabs.currentIndex())
        if isinstance(data, dict) and data.get("cancelled"):
            self.log.log_warning("AI 复核已取消。")
            return
        if isinstance(data, dict) and data.get("error"):
            self.log.log_error("AI 复核失败：" + str(data["error"]))
            return
        keeps = [num for num in self._ai_keep_nums]
        if keeps:
            warning = QColor(theme.color("warning"))
            # 按"文件路径"匹配行（表格可排序，行号≠原索引，否则会标黄错行）
            keep_paths = {d["path"] for d in self._delete_rows if d["num"] in self._ai_keep_nums}
            for r in range(self.table.rowCount()):
                if self.table.item(r, 0) and self.table.item(r, 0).data(Qt.UserRole) in keep_paths:
                    for c in range(self.table.columnCount()):
                        it = self.table.item(r, c)
                        if it:
                            it.setForeground(warning)
                            if c == 0:
                                it.setText((it.text() or "") + " ⚠AI建议保留")
            self.log.log_warning(
                f"AI 误删过滤：{len(keeps)} 条被判为「可能有用/别删」已标黄——"
                "删除前请在「删除选中」时避开这些行，或取消它们的勾选。"
            )
            QMessageBox.warning(
                self,
                "AI 误删过滤提醒",
                f"AI 判定以下 {len(keeps)} 条建议删除作品可能其实有用(已标黄)：\n"
                f"{', '.join(keeps[:20])}\n\n删除时请避开这些行，避免误删。",
            )
        else:
            self.log.log_success("AI 复核完成：未发现明显误删。")

    # ── 渲染 ──
    def _render_table(self) -> None:
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        self.table.setRowCount(len(self._delete_rows))
        for r, d in enumerate(self._delete_rows):
            # 封面列(0) 用 CoverThumbDelegate，把路径放 DecorationRole
            cover_it = QTableWidgetItem()
            cover_it.setData(Qt.DecorationRole, d.get("cover") or "")
            cover_it.setData(Qt.UserRole, d["path"])
            self.table.setItem(r, 0, cover_it)
            vals = [d["num"], d["name"], d["hit"], d["reason"], _size_str(d["size"])]
            for c, v in enumerate(vals, start=1):
                if c in (3, 5):
                    try:
                        number = float(str(d["hit"]).rstrip("%")) if c == 3 else d["size"]
                    except (ValueError, TypeError):
                        number = 0
                    it = PathNumberItem(v, number, d["path"])
                else:
                    it = QTableWidgetItem(str(v))
                    it.setData(Qt.UserRole, d["path"])
                it.setToolTip(d["path"])
                self.table.setItem(r, c, it)
        self.table.setSortingEnabled(True)
        self.table_search.apply()
        self._update_summary()
        self._sync_tab(self.tabs.currentIndex())

    def _update_summary(self):
        total = sum(d["size"] or 0 for d in self._delete_rows)
        total_text = f"（约 {_size_str(total)}）" if total else ""
        history = self._journal_size
        history_text = f"（约 {_size_str(history)}）" if history else ""
        self.summary.setText(
            ("来自快速打标　" if getattr(self, "_from_review", False) else "")
            + f"建议删除 {len(self._delete_rows)} 条{total_text}"
            f" ｜ 手动添加 {len(self._manual_paths)} 项"
            f" ｜ 已归档记录 {self.journal_tab.rowCount()} 条{history_text}"
        )

    def _refresh_journal(self) -> None:
        self.journal_tab.setRowCount(0)
        records = self.journal.all()
        self._journal_size = sum(row["size_bytes"] or 0 for row in records)
        self.journal_tab.setRowCount(len(records))
        for r, rec in enumerate(records):
            vals = [rec["deleted_at"], _size_str(rec["size_bytes"]), rec["reason"], rec["path"]]
            for c, v in enumerate(vals):
                self.journal_tab.setItem(r, c, QTableWidgetItem(str(v)))
        self._update_summary()

    def shutdown(self) -> None:
        stop_page(self)

    def on_context_changed(self):
        if hasattr(self, "_saved_search"):
            del self._saved_search
        self.table_search.input.clear()
        self._from_review = False
        self.btn_load.setText("加载建议")
        self._ai_keep_nums = set()
        self._ai_override_paths = set()
        self._manual_paths.clear()
        self.manual_list.clear()
        self._render_table()
