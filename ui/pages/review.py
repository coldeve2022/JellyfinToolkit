"""快速打标页 - 卡片流(仅待复核) + 主动学习闭环 + 自动分类结果表。

分层：
- 已保留(看过/收藏) = 真值，无需处理
- 可能喜欢 / 建议删除 = 系统已取立场，表格可见
- 待复核(边界/无元数据/CD分卷) = 卡片流人工快判
每打一条回填画像、全库重排；绝不把"没看过"当删除依据。
"""

from __future__ import annotations

from ui.services import busy, start_task, stop_page, events, state_context

import os
import re as _re_num
import subprocess

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QFrame,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QAbstractItemView,
    QProgressBar,
    QListWidgetItem,
)

from config import DATA_DIR, ToolkitConfig
from ui import theme
from ui.widgets import CoverThumb
from utils.metadata_labels import normalize_metadata_labels
from utils.review_facets import FacetIndex, label_key
from utils import scoring
from utils.deck_state import DeckState, ORDER_RANDOM, ORDER_SCORE
from utils.labels import LabelStore
from ui.services import analysis_worker, accept_snapshot, after_stopped, finish_analysis
from ui.services import continue_analysis, send_library, invalidate_scores, current_collection, library_payload
from ui.workflow import ActionMenu
from utils.media_filter import normalized_path, protected_media_paths
from workers.scorer import AnalyzeWorker, RerankWorker

DEC_TEXT = {
    scoring.DEC_KEEP: "已看过 / 收藏",
    scoring.DEC_LIKE: "可能喜欢",
    scoring.DEC_DELETE: "建议删除",
    scoring.DEC_REVIEW: "待复核",
}
DEC_COLOR_KEY = {
    scoring.DEC_KEEP: "success",
    scoring.DEC_LIKE: "success",
    scoring.DEC_DELETE: "danger",
    scoring.DEC_REVIEW: "warning",
}


class NumItem(QTableWidgetItem):
    """数值型单元格：显示原文("74%")，但排序按 UserRole 数值（修"74%"被按字典序排错）。"""

    def __lt__(self, other):
        try:
            return float(self.data(Qt.UserRole) or 0) < float(other.data(Qt.UserRole) or 0)
        except (TypeError, ValueError):
            return super().__lt__(other)


_NUM_RE = _re_num.compile(r"^[-\d.]+(?:\s*(?:%|MB|GB|TB))?$")
ROLE_PATH = Qt.UserRole + 1  # 文件路径专用角色（UserRole 留给数值排序）
ROLE_ITEM_ID = Qt.UserRole + 2  # 身份与路径/排序值分离，重复路径也能安全操作
CARD_PAGE_SIZE = 24


class ReviewPage(QWidget):
    """快速打标页。"""

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._state_context = state_context(cfg)
        self._last_action_context = self._state_context
        self._adoption_context = self._state_context
        self.store = LabelStore(DATA_DIR / "smart.db", context=state_context(self.cfg))
        self.deck_state = DeckState(DATA_DIR / "smart.db", context=state_context(self.cfg))
        self.analyzer: AnalyzeWorker | None = None
        self.reranker: RerankWorker | None = None

        self.items: list = []
        self.results: list = []
        self.labels: dict = self.store.all()
        events.labels_changed.connect(self._refresh_labels)
        self.deck_ids: list = []
        self.pos: int = 0
        self._label_anchor: str | None = None  # 打标后重排的定位锚点（当前这张的下一张）
        self._order_mode: str = self.deck_state.get_order()  # score / random
        self._skipped: set = self.deck_state.skipped()  # 跳过(搁置)的 item_id 集合
        self._last_action: tuple | None = None  # (item_id, old_label_or_None)
        self._rerank_pending: bool = False  # 连按时只保留最后一次重排
        self._last_counts: dict | None = None
        self._tab_rows: dict = {"like": [], "del": [], "done": []}
        # AI 批量预判待复核用
        self._ai_review_pool: list = []
        self._ai_review_num2id: dict = {}
        self._ai_review_marks: list = []
        self._ai_review_idx = 0
        self._ai_suggestions = {}
        self._metadata_facets = set()
        self._filter_index = {}
        self._protected_paths = set()
        self._facet_index = FacetIndex([])
        self._facet_page_state = {}
        self._facet_tab = 0
        self._facet_order = ()
        self._facet_cells = {}
        self._facet_options = {}

        self._setup_ui()
        self.setFocusPolicy(Qt.StrongFocus)

    # ── UI ──
    def _refresh_labels(self):
        self.store = LabelStore(DATA_DIR / "smart.db", context=state_context(self.cfg))
        self.labels = self.store.all()

    def _setup_ui(self) -> None:
        from ui.review_workspace import build_review_workspace
        build_review_workspace(self)

    def _make_table(self, headers: list) -> QTableWidget:
        from ui.review_workspace import ResultTable
        t = ResultTable(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        h = t.horizontalHeader()
        # 全部 Interactive + 固定初始宽：拖任意一列只改该列，不带动其它列。
        # 不用 Stretch/stretchLastSection（伸缩列会导致"调一列其余跟着动"）。
        h.setSectionResizeMode(QHeaderView.Interactive)
        h.setSectionsMovable(True)
        h.setDefaultSectionSize(130)
        h.setMinimumSectionSize(80)
        h.setStretchLastSection(False)
        if t.columnCount() > 1:
            t.setColumnWidth(1, 300)
        if t.columnCount() == 5:
            for column, width in enumerate((130, 300, 100, 330, 240)):
                t.setColumnWidth(column, width)
        t.verticalHeader().setVisible(False)
        t.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSortingEnabled(True)
        t.model().layoutChanged.connect(self._apply_filters)
        t.itemDoubleClicked.connect(self._open_row_file)
        return t

    def _index_filters(self):
        """Cache searchable metadata once per snapshot, never per keystroke."""
        self._items_by_id = {it.id: it for it in self.items}
        reasons = {r.item.id: str(getattr(r, "reason", "") or "") for r in self.results}
        self._facet_index = FacetIndex(self.items)
        self._filter_index = {}
        for it in self.items:
            facets = self._facet_index.by_item.get(it.id, set())
            text = " ".join(str(v) for v in
                            [it.id, it.name, it.num or "", it.path, it.bucket, it.year or "",
                             *it.tags, *it.genres, *it.actors, *it.studios, reasons.get(it.id, "")])
            self._filter_index[it.id] = (label_key(text), it.bucket, facets)
        previous = self.filter_bucket.currentData()
        self.filter_bucket.blockSignals(True)
        self.filter_bucket.clear()
        self.filter_bucket.addItem("全部分类", "")
        for bucket in sorted({it.bucket for it in self.items}):
            self.filter_bucket.addItem(bucket, bucket)
        self.filter_bucket.setCurrentIndex(max(0, self.filter_bucket.findData(previous)))
        self.filter_bucket.blockSignals(False)
        # Facet dictionaries are built later from actual rows of the active tab.

    def _save_facet_state(self):
        self._facet_page_state[self._facet_tab] = {
            "selected": set(self._metadata_facets), "mode": self.filter_mode.currentIndex(),
            "single": self.facet_selection.currentIndex(), "group": self.facet_group.currentIndex(),
            "search": self.facet_search.text(), "sort": self.facet_sort.currentIndex(),
        }

    def _page_facets(self, page_index):
        if page_index is None or page_index == self._facet_tab:
            return self._metadata_facets, self.filter_mode.currentIndex()
        state = self._facet_page_state.get(page_index, {})
        return state.get("selected", set()), state.get("mode", 0)

    def _facet_tab_changed(self, index):
        self._sync_view_button()
        self._save_facet_state()
        self._facet_tab = index
        state = self._facet_page_state.get(index, {})
        self._metadata_facets = set(state.get("selected", ()))
        for widget, value in ((self.filter_mode, state.get("mode", 0)),
                              (self.facet_selection, state.get("single", 1)),
                              (self.facet_group, state.get("group", 0)),
                              (self.facet_sort, state.get("sort", 0))):
            widget.blockSignals(True)
            widget.setCurrentIndex(value)
            widget.blockSignals(False)
        self.facet_search.blockSignals(True)
        self.facet_search.setText(state.get("search", ""))
        self.facet_search.blockSignals(False)
        self.filter_facets.single_choice = self.facet_selection.currentIndex() == 0
        self._apply_filters()

    def _base_facet_ids(self):
        if self._facet_tab == 0:
            ids = {r.item.id for r in self.results if r.decision == scoring.DEC_REVIEW
                   and not r.is_seen and r.item.id not in self.labels and r.item.id not in self._skipped}
            return {sid for sid in ids if self._matches_filters(sid, include_facets=False)}
        return self._active_base_ids

    def _refresh_facets(self):
        base_ids = self._base_facet_ids()
        options = self._facet_index.options(base_ids, self._metadata_facets,
                    'AND' if self.filter_mode.currentIndex() == 0 else 'OR',
                    single=self.facet_selection.currentIndex() == 0)
        if self.facet_sort.currentData() == 'name':
            options.sort(key=lambda o: o.key[1])
        elif self.facet_sort.currentData() == 'selected':
            options.sort(key=lambda o: (o.key not in self._metadata_facets, -o.total, o.key))
        self._facet_options = {o.key: o for o in options}
        order = tuple(o.key for o in options)
        cloud = self.filter_facets
        scroll = cloud.verticalScrollBar().value()
        cloud.blockSignals(True)
        if order != self._facet_order:
            cloud.clear()
            self._facet_cells = {}
            for option in options:
                cell = QListWidgetItem()
                cell.setData(Qt.UserRole, option.key)
                cell.setFlags(cell.flags() | Qt.ItemIsUserCheckable)
                cloud.addItem(cell)
                self._facet_cells[option.key] = cell
            self._facet_order = order
        for option in options:
            cell = self._facet_cells[option.key]
            kind = "类型" if option.key[0] == 'genre' else "标签"
            cell.setText(f"{kind}: {option.label} ({option.count})")
            cell.setData(Qt.UserRole + 10, option.count)
            cell.setData(Qt.UserRole + 11, option.label)
            cell.setCheckState(Qt.Checked if option.key in self._metadata_facets else Qt.Unchecked)
            variants = " / ".join(option.aliases)
            cell.setToolTip(f"{kind}: {option.label}\n当前页基础作品：{option.total} 部\n"
                            f"{'当前条件命中' if option.key in self._metadata_facets else '点击后命中'}：{option.count} 部\n原始写法：{variants}")
        cloud.blockSignals(False)
        self.selected_facets.blockSignals(True)
        self.selected_facets.clear()
        for key in sorted(self._metadata_facets):
            option = self._facet_options[key]
            cell = QListWidgetItem(option.label)
            cell.setData(Qt.UserRole, key)
            cell.setData(Qt.UserRole + 10, option.count)
            cell.setData(Qt.UserRole + 11, option.label)
            cell.setCheckState(Qt.Checked)
            cell.setToolTip("点击取消：" + option.label)
            self.selected_facets.addItem(cell)
        self.selected_facets.blockSignals(False)
        self.selected_facets.setVisible(bool(self._metadata_facets))
        hits = self._facet_index.match(base_ids, self._metadata_facets,
                                       'AND' if self.filter_mode.currentIndex() == 0 else 'OR')
        title = self.main_tabs.tabText(self._facet_tab)
        self.facet_context.setText(f"{title} · {len(hits)} / {len(base_ids)} 部")
        self.facet_context.setToolTip("仅统计此结果页中符合搜索和分类的作品；标签数字表示点击后的命中数量。")
        groups = {'content': 0, 'genre': 0, 'technical': 0}
        for option in options:
            if option.count > 0 or option.key in self._metadata_facets:
                groups[option.group] += 1
        for i, (name, group) in enumerate((("内容标签", 'content'), ("类型", 'genre'), ("技术/版本", 'technical'), ("全部", 'all'))):
            self.facet_group.setItemText(i, f"{name} ({sum(groups.values()) if group == 'all' else groups[group]})")
        self._search_facets()
        cloud.verticalScrollBar().setValue(scroll)

    def _search_facets(self, *_):
        query = label_key(self.facet_search.text()).split()
        group = self.facet_group.currentData()
        shown = 0
        for key, cell in self._facet_cells.items():
            option = self._facet_options[key]
            text = label_key(' '.join([option.label, *option.aliases]))
            # Searching includes all groups so a technical tag can always be found.
            match = (bool(query) or group == 'all' or option.group == group)
            match = match and all(word in text for word in query)
            match = match and (option.count > 0 or key in self._metadata_facets)
            cell.setHidden(not match)
            shown += int(match)
        self.facet_empty.setText("没有匹配的标签；可换分组、修改搜索或取消已选条件。")
        self.facet_empty.setVisible(shown == 0)

    def _facets_changed(self, *_):
        self._metadata_facets = {
            tuple(self.filter_facets.item(i).data(Qt.UserRole))
            for i in range(self.filter_facets.count())
            if self.filter_facets.item(i).checkState() == Qt.Checked
        }
        self._apply_filters()

    def _set_metadata_facets(self, facets):
        self._metadata_facets = {(kind, label_key(value)) for kind, value in facets}
        self._apply_filters()

    def _clear_filters(self):
        previous = getattr(self, '_updating_tables', False)
        self._updating_tables = True
        self.filter_text.clear()
        self.filter_bucket.setCurrentIndex(0)
        self.facet_search.clear()
        self._metadata_facets = set()
        self._updating_tables = previous
        self._apply_filters()

    def _matches_filters(self, item_id, extra_text="", page_index=None, include_facets=True):
        # Queue-only unit callers construct this page without its QWidget UI.
        if "_filter_index" not in self.__dict__ or not self._filter_index:
            return True
        indexed = self._filter_index.get(item_id)
        if indexed is None:
            return False
        text, bucket, facets = indexed
        wanted_bucket = self.filter_bucket.currentData()
        if wanted_bucket and bucket != wanted_bucket:
            return False
        wanted, mode = self._page_facets(page_index)
        if include_facets and wanted and not (wanted <= facets if mode == 0 else wanted & facets):
            return False
        corpus = text + " " + label_key(extra_text)
        return all(word in corpus for word in label_key(self.filter_text.text()).split())

    def _apply_filters(self, *_):
        if "ai_suggestions" not in self.__dict__ or getattr(self, "_updating_tables", False):
            return
        self._save_facet_state()
        parts = []
        words = label_key(self.filter_text.text()).split()
        bucket = self.filter_bucket.currentData()
        self._active_base_ids = set()
        self._matched_ids = {}
        for page_index, (table, title) in enumerate(((self.tab_like, "可能喜欢"), (self.tab_del, "建议删除"),
                             (self.tab_done, "已打标"), (self.ai_suggestions, "AI建议")), start=1):
            visible = 0
            wanted, mode = self._page_facets(page_index)
            active = page_index == self._facet_tab
            hits = self._matched_ids[page_index] = set()
            extra_text = getattr(table, "_search_text", {})
            for row in range(table.rowCount()):
                cell = table.item(row, 0)
                sid = cell.data(ROLE_ITEM_ID) if cell else None
                indexed = self._filter_index.get(sid)
                match = bool(cell) and (indexed is not None or not self._filter_index)
                if match and indexed:
                    text, category, facets = indexed
                    match = not bucket or bucket == category
                    if match and words:
                        extra = extra_text.get(sid, "")
                        if table is self.ai_suggestions:
                            extra = label_key(" ".join(table.item(row, c).text()
                                for c in range(table.columnCount()) if table.item(row, c)))
                        match = all(word in text or word in extra for word in words)
                    if match:
                        if active:
                            self._active_base_ids.add(sid)
                        if wanted:
                            match = bool(wanted <= facets if mode == 0 else wanted & facets)
                if match:
                    hits.add(sid)
                if table.isRowHidden(row) == match:
                    table.setRowHidden(row, not match)
                visible += int(match)
            table.show_empty_state(visible == 0, filtered=table.rowCount() > 0)
            parts.append(f"{title}: {visible} / {table.rowCount()}")
        anchor = self.deck_ids[self.pos] if self.deck_ids and self.pos < len(self.deck_ids) else None
        self._rebuild_deck(anchor)
        review_total = sum(r.decision == scoring.DEC_REVIEW and not r.is_seen
                           and r.item.id not in self.labels and r.item.id not in self._skipped
                           for r in self.results)
        parts.insert(0, f"待复核: {len(self.deck_ids)} / {review_total}")
        summary = "筛选后 / 分类总数 ｜ " + " ｜ ".join(parts)
        active = self.main_tabs.currentIndex()
        if active in (2, 3):
            self.filter_counts.setText(f"筛选后 / 分类总数　{parts[active]}")
        else:
            self.filter_counts.setText(summary)
        self.filter_counts.setToolTip(summary)
        self._sync_view_button()
        self.filter_toggle.setText(f"标签筛选 ({len(self._metadata_facets)})" if self._metadata_facets else "标签筛选")
        self._refresh_facets()
        self._sync_adoption_buttons()
        selected_text = "、".join(sorted(self._facet_index.labels.get(key, key[1]) for key in self._metadata_facets))
        self.facet_status.setText(f"已选 {len(self._metadata_facets)} 项 · 上方标签可直接取消"
                                  if self._metadata_facets else "数字=点击后命中数 · 点击可选/取消")
        self.facet_status.setToolTip(selected_text)
        key = self._current_list_key()
        if key and self._list_stack[key].currentIndex() == 1:
            self._rebuild_cards(key)
        self._sync_archive_review()

    @staticmethod
    def _selected_item_ids(table):
        return [table.item(row, 0).data(ROLE_ITEM_ID)
                for row in sorted({index.row() for index in table.selectedIndexes()})
                if not table.isRowHidden(row) and table.item(row, 0)]

    def continue_from_library(self, payload):
        return continue_analysis(self, payload, self._on_analyzed)

    def _archive_ids(self):
        key = self._current_list_key()
        if key not in ("del", "done"):
            return [], False
        table = self.tab_del if key == "del" else self.tab_done
        # A selection in a hidden table must not affect the visible card list.
        if self._list_stack[key].currentIndex() == 1:
            view = self._card_views[key]
            start = view["start"]
            ids = [row[-2] for row in view["rows"][start:start + CARD_PAGE_SIZE]]
            selected = []
        else:
            selected = self._selected_item_ids(table)
            ids = selected or [
                table.item(row, 0).data(ROLE_ITEM_ID)
                for row in range(table.rowCount())
                if not table.isRowHidden(row) and table.item(row, 0)
            ]
        if key == "done":
            eligible = {
                r.item.id for r in self.results
                if r.decision == scoring.DEC_DELETE and not r.is_seen and not r.is_junk
                and self.labels.get(r.item.id) == scoring.LABEL_DELETE
                and normalized_path(r.item.path) not in self._protected_paths
            }
            ids = [sid for sid in ids if sid in eligible]
        return ids, bool(selected)

    def _sync_archive_review(self):
        if getattr(self, "_updating_tables", False):
            return
        ids, selected = self._archive_ids()
        self.btn_archive_review.setVisible(
            bool(ids) and callable(getattr(self.window(), "continue_library", None))
        )
        scope = "选中" if selected else "可见"
        key = self._current_list_key()
        if key and self._list_stack[key].currentIndex() == 1:
            scope = "本页"
        self.btn_archive_review.setText(f"到暂存页审阅{scope}的 {len(ids)} 项")

    def _send_archive_review(self):
        ids, _selected = self._archive_ids()
        if ids and not busy(self):
            send_library(self, "删除暂存", item_ids=ids)

    # ── 分析 ──
    def _start(self) -> None:
        self._refresh_labels()
        if self.analyzer and self.analyzer.isRunning():
            return
        self.btn_analyze.setEnabled(False)
        self.progress.setValue(0)
        self.log.clear()
        self.analyzer = analysis_worker(
            self.cfg,
            self.labels,
            exclude_keywords=self.cfg.exclude_path_keywords,
            th_keep=self.cfg.score_th_keep / 100,
            th_delete=self.cfg.score_th_delete / 100,
        )
        self.analyzer.log.connect(self.log.log)
        self.analyzer.progress.connect(self.progress.setValue)
        self.analyzer.finished.connect(self._on_analyzed)
        if not start_task(self, self.analyzer):
            self.btn_analyze.setEnabled(True)

    def _on_analyzed(self, data: dict) -> None:
        self.btn_analyze.setEnabled(True)
        if not finish_analysis(self, data, "items", "results"):
            return
        self.items = data["items"]
        self.results = data["results"]
        self.btn_analyze.setText("重新分析")
        self.log.log_success(f"分析完成：{len(self.items)} 部。")
        self._rebuild_deck()
        self._render_counts(data.get("counts"))
        self._fill_tables()

    # ── 打标闭环 ──
    def _toggle_order(self) -> None:
        """在「命中度排序」和「随机」之间切换，持久化到 smart.db。"""
        self._order_mode = ORDER_RANDOM if self._order_mode == ORDER_SCORE else ORDER_SCORE
        self.deck_state.set_order(self._order_mode)
        self._sync_order_ui()
        self.log.log_success(
            f"队列顺序已切换为「{'随机' if self._order_mode == ORDER_RANDOM else '命中度'}」。"
        )
        if self.results:
            self._rebuild_deck()

    def _restore_skipped(self) -> None:
        """把跳过的(搁置)作品全部恢复进队列。"""
        if not self._skipped:
            QMessageBox.information(self, "没有跳过的", "当前没有处于「跳过/搁置」状态的作品。")
            return
        n = len(self._skipped)
        self._skipped.clear()
        self.deck_state.clear_skipped()
        if self._last_action and self._last_action[1] == "_skip":
            self._last_action = None
            self.btn_undo.setEnabled(False)
        if self.results:
            self._apply_filters()
            self._render_counts(self._last_counts)
        self.log.log_success(f"已恢复 {n} 部跳过的作品到队列。")

    def _sync_order_ui(self) -> None:
        if not hasattr(self, "_order_btn"):
            return
        random = self._order_mode == ORDER_RANDOM
        self._order_btn.setText("改为按命中度排序" if random else "改为随机排序")
        self._order_btn.setToolTip(
            "当前：随机（每次打开/重排都重新洗牌）"
            if random
            else "当前：命中度升序（先处理不太可能喜欢的）"
        )

    def _rebuild_deck(self, anchor_id: str | None = None) -> None:
        """卡片队列 = 未打标且未搁置(跳过)的「待复核」作品。

        anchor_id: 打标后希望定位到的目标作品 id。若在队列里就定位到它，
        否则退回开头（队列已变，原目标可能已被重排移除/打标掉）。
        解决"打标回开头 / 跳过的又冒出来"：重排不再强制 pos=0，
        而是锚定到当前这张之后的下一张，让打标自然前进。
        """
        seen_labeled = set(self.labels.keys())
        deck = [
            r
            for r in self.results
            if r.decision == scoring.DEC_REVIEW
            and not r.is_seen
            and r.item.id not in seen_labeled
            and r.item.id not in self._skipped  # 跳过(搁置)的不再出现
            and self._matches_filters(r.item.id, page_index=0)
        ]
        if self._order_mode == ORDER_RANDOM:
            import random as _r

            _r.shuffle(deck)  # 随机洗牌；配合 skip 持久化，避免反复按同一顺序处理
        else:
            deck.sort(key=lambda r: r.s_content)
        self.deck_ids = [r.item.id for r in deck]
        # 定位锚点：优先当前这一张之后的下一张(anchor_id)，否则回退到队列开头。
        if anchor_id and anchor_id in self.deck_ids:
            self.pos = self.deck_ids.index(anchor_id)
        else:
            self.pos = 0
        self._show_current()

    def _current_index(self) -> int:
        if not self.deck_ids:
            return -1
        return min(self.pos, len(self.deck_ids) - 1)

    def _show_current(self) -> None:
        idx = self._current_index()
        if idx < 0:
            self._clear_card("当前筛选下没有待复核作品。可清除筛选，或切换到其他分类查看结果。")
            return
        sid = self.deck_ids[idx]
        r = next(x for x in self.results if x.item.id == sid)
        self._render_card(r, idx, len(self.deck_ids))

    def _label(self, action: str) -> None:
        if getattr(self, "_library_generation", None) and not library_payload(self):
            self._clear_card("分析依据已变化，请重新分析后再打标。")
            return
        idx = self._current_index()
        if idx < 0:
            return
        item_id = self.deck_ids[idx]
        item = next(x for x in self.items if x.id == item_id)
        old = self.store.get(item_id)
        self._last_action_context = state_context(self.cfg)
        if action == "keep":
            new = scoring.LABEL_LIKE
        elif action == "protect":
            new = scoring.LABLE_KEEP
        elif action == "delete":
            new = scoring.LABEL_DELETE
        else:  # skip -> 搁置(跳过)：落库，暂不再出现；可随时「恢复跳过的」
            self._skipped.add(item_id)
            self.deck_state.add_skipped(item_id)
            self._last_action = (item_id, "_skip")
            self.btn_undo.setEnabled(True)
            self.log.log_warning(
                f"跳过(搁置) {item.name[:30]} —— 已记录，不再按原顺序出现；可点「恢复跳过的」再浏览。"
            )
            # 直接从当前队列移除，定位到下一张；若清空则重排
            self.deck_ids.pop(idx)
            if self.deck_ids:
                self.pos = min(self.pos, len(self.deck_ids) - 1)
            self._apply_filters()
            self._render_counts(self._last_counts)
            return
        # 记录"当前这张之后的第一张"作为重排后的定位锚点，
        # 避免打标后重排把 pos 归零导致"回到开头 / 跳过的又冒出来"。
        self._label_anchor = self.deck_ids[idx + 1] if idx + 1 < len(self.deck_ids) else None
        self.store.set(item_id, new)
        self.labels[item_id] = new
        events.labels_changed.emit()
        self._last_action = (item_id, old)
        self.btn_undo.setEnabled(True)
        self.log.log_success(f"打标 {item.name[:30]} → {new}")
        self._refresh_after_change()

    def _undo(self) -> None:
        self.btn_undo.setEnabled(False)
        if not self._last_action or self._last_action_context != state_context(self.cfg):
            self._last_action = None
            return
        item_id, old = self._last_action
        # 撤销"跳过(搁置)"：把该作品从 skip 集合移除并恢复进队列
        if old == "_skip":
            self._skipped.discard(item_id)
            self.deck_state.remove_skipped(item_id)
            self._label_anchor = item_id
            self._last_action = None
            self.log.log_warning("已撤销上一条「跳过」，作品恢复到队列。")
            self._refresh_after_change()
            return
        if old is None:
            self.store.remove(item_id)
            self.labels.pop(item_id, None)
        else:
            self.store.set(item_id, old)
            self.labels[item_id] = old
        # 撤销后回到被撤销的那部（它回到待复核队列，重排后定位到它）
        self._label_anchor = item_id
        self._last_action = None
        self.log.log_warning("已撤销上一条打标")
        events.labels_changed.emit()
        self._refresh_after_change()

    def _refresh_after_change(self) -> None:
        """标签变化后后台重排。连按时不阻塞界面，只标记待重排。"""
        if getattr(self, "_library_generation", None) and not current_collection(self):
            self._clear_card("媒体库已更新，请重新分析。")
            return
        if self.reranker and self.reranker.isRunning():
            self._rerank_pending = True
            return
        self._rerank_pending = False
        self.reranker = RerankWorker(
            self.items,
            self.labels,
            th_keep=self.cfg.score_th_keep / 100,
            th_delete=self.cfg.score_th_delete / 100,
            source=self.cfg,
        )
        self.reranker.finished.connect(self._on_reranked)
        start_task(self, self.reranker)

    def _on_reranked(self, data: dict) -> None:
        if data.get("error") or data.get("cancelled"):
            self._rerank_pending = False
            self.log.log_warning(str(data.get("error") or "重排已取消"))
            return
        if not accept_snapshot(self, data):
            self.log.log_warning(str(data.get("error") or "重排结果已失效"))
            if self._rerank_pending:
                self._rerank_pending = False
                after_stopped(self, self._refresh_after_change)
            return
        self.results = data["results"]
        self._rebuild_deck(anchor_id=self._label_anchor)
        self._label_anchor = None
        self._render_counts(data.get("counts"))
        self._fill_tables()
        # 若打标期间又产生了新标签，补一次重排
        if self._rerank_pending:
            self._rerank_pending = False
            self._refresh_after_change()

    # ── AI 语义打分（对边界作品做内容相似度打分并缓存）──
    @staticmethod
    def _profile_line(items, labels=None) -> str:
        """从"已看/收藏"正样本构建画像主线（喂给 AI 打分用）。"""
        from utils.scoring import positive_weight

        labels = labels or {}
        pos = [it for it in items if positive_weight(it, labels.get(it.id)) > 0]
        if not pos:
            return "（暂无已看样本，仅按元数据保守判断）"
        from collections import Counter

        actors = Counter(a for it in pos for a in it.actors if a)
        studios = Counter(s for it in pos for s in it.studios if s)
        genres = Counter(g for it in pos for g in it.genres if g)
        tags = Counter(t for it in pos for t in it.tags if t)
        parts = []
        if actors:
            parts.append("Top演员:" + "、".join(a for a, _ in actors.most_common(6)))
        if studios:
            parts.append("Top厂商:" + "、".join(s for s, _ in studios.most_common(5)))
        if genres:
            parts.append("Top类型:" + "、".join(g for g, _ in genres.most_common(6)))
        if tags:
            parts.append("Top标签:" + "、".join(t for t, _ in tags.most_common(8)))
        unc = sum(1 for it in pos if it.is_uncensored)
        parts.append(f"无码偏好:{unc / len(pos):.0%}")
        return "；".join(parts)

    def _ai_score_all(self) -> None:
        if busy(self):
            return
        self._refresh_labels()
        if not self.cfg.ai_enabled:
            QMessageBox.information(
                self, "未启用 AI", "请在「设置」→「本地 AI 二次校验」启用本地 LLM（如 Ollama）。"
            )
            return
        if not self.results:
            QMessageBox.information(self, "无候选", "请先点击「🚀 开始分析」加载全库评分。")
            return
        if getattr(self, "_score_worker", None) and self._score_worker.isRunning():
            return
        # 候选 = 未看 + 待复核 + 有元数据（非 featureless/junk）
        cand = [
            r.item
            for r in self.results
            if not r.is_seen
            and r.item.id not in self.labels
            and not r.is_junk
            and not r.featureless
            and r.decision == scoring.DEC_REVIEW
        ]
        if not cand:
            QMessageBox.information(self, "无待打分项", "当前没有待复核作品可做语义打分。")
            return
        # 按桶分组，避免 prompt 里混桶造成画像混乱
        from collections import defaultdict

        by_bucket = defaultdict(list)
        for it in cand:
            by_bucket[it.bucket].append(it)
        bucket_cn = {
            "jav": "常规番号 JAV",
            "uncensored": "无码/FC2/PPV",
            "hentai": "里番H动画",
            "other": "其它",
        }.get
        line = {
            bucket: self._profile_line(
                [it for it in self.items if it.bucket == bucket], self.labels
            )
            for bucket in by_bucket
        }
        from ui.services import _snapshot_key

        self._score_request_key = _snapshot_key(self.cfg)
        self._score_labels = dict(self.labels)
        self._score_context = state_context(self.cfg)
        self._score_fingerprint_value = self._score_fingerprint()
        self._score_parameters = (self.cfg.ai_base_url, self.cfg.ai_key, self.cfg.ai_model)
        self._score_total = 0
        self.btn_ai_score.setEnabled(False)
        # 每个桶最多 60 条，总计最多 200 条；其它桶放最后，避免混桶画像
        self._score_pending = []
        buckets_ordered = sorted(by_bucket.keys(), key=lambda b: (b == "other", b))
        for b in buckets_ordered:
            for it in by_bucket[b][:60]:
                self._score_pending.append(
                    {
                        "item_id": it.id,
                        "num": it.num or "",
                        "name": it.name,
                        "actors": list(it.actors[:4]),
                        "studios": list(it.studios[:3]),
                        "genres": list(it.genres[:4]),
                        "tags": list(it.tags[:5]),
                        "bucket": b,
                        "bucket_cn": bucket_cn(b) or "其它",
                    }
                )
        self._score_pending = self._score_pending[:200]
        self.log.log_success(
            f"启动 AI 语义打分：{len(self._score_pending)} 条（分桶分批，连不上自动退回纯规则）"
        )
        self._run_score_batch(line)

    def _run_score_batch(self, profile_line: dict | str) -> None:
        from workers.ai_score import AIScoreWorker

        batch = self._score_pending[:25]
        self._score_pending = self._score_pending[25:]
        self._score_worker = AIScoreWorker(
            batch,
            profile_line,
            batch[0]["bucket_cn"] if batch else "其它",
            DATA_DIR / "smart.db",
            *self._score_parameters,
            context=self._score_context,
            fingerprint=self._score_fingerprint_value,
        )
        self._score_worker.log.connect(self.log.log)
        self._score_worker.finished.connect(lambda d: self._on_score_batch_done(d, profile_line))
        start_task(self, self._score_worker)

    def _on_score_batch_done(self, data: dict, profile_line: dict | str) -> None:
        self._score_total += data.get("scored", 0)
        if data.get("scored"):
            invalidate_scores()
        from ui.services import _snapshot_key

        if (
            self._score_request_key != _snapshot_key(self.cfg)
            or self._score_labels != self.store.all()
            or data.get("cancelled")
        ):
            self._score_pending = []
            self.btn_ai_score.setEnabled(True)
            self.log.log_warning(
                "AI任务已取消，或配置/反馈已变更。旧任务缓存保持原范围，重新分析后可重新评分。"
            )
            return
        if data.get("error"):
            self.btn_ai_score.setEnabled(True)
            self.log.log_warning(
                f"AI 打分中断（{data['error'][:60]}），已打分的保留，评分退回纯规则。"
            )
            self._refresh_after_change()
            return
        if self._score_pending:
            self._run_score_batch(profile_line)
            return
        self.btn_ai_score.setEnabled(True)
        self.log.log_success(
            f"AI 语义打分完成：{self._score_total} 条已缓存。触发一次重排以融合进评分…"
        )
        self._refresh_after_change()
        QMessageBox.information(
            self,
            "AI 语义打分完成",
            f"已对 {self._score_total} 条作品做内容相似度打分并缓存。\n"
            "下次「开始分析」或打标重排会自动与规则命中度融合。\n"
            "连不上本地 LLM 时评分为纯规则，不受影响。",
        )

    # ── AI 二次复核 ──
    def _build_candidates(self, context: str) -> list:
        cand = []
        for r in self.results:
            it = r.item
            if r.is_seen or it.id in self.labels:
                continue
            if context == "like":
                if r.decision != scoring.DEC_LIKE:
                    continue
            else:
                if r.decision != scoring.DEC_DELETE or r.is_junk:
                    continue
            cand.append(
                {
                    "item_id": it.id,
                    "num": it.num or "",
                    "name": it.name,
                    "hit": f"{r.s_content:.0%}",
                    "reason": r.reason,
                    "actors": list(it.actors[:4]),
                    "studios": list(it.studios[:4]),
                    "genres": list(it.genres[:4]),
                }
            )
        return cand[:25]

    def _ai_recheck(self, context: str) -> None:
        if not self.cfg.ai_enabled:
            QMessageBox.information(
                self,
                "未启用 AI",
                "请在「设置」→「本地 AI 二次校验」勾选启用并配置本地 LLM（如 Ollama）。\n"
                "未启用 AI 时，规则结果照常可用。",
            )
            return
        if not self.results:
            QMessageBox.information(self, "无候选", "请先点击「🚀 开始分析」加载全库评分。")
            return
        if getattr(self, "_ai_worker", None) and self._ai_worker.isRunning():
            return
        cand = self._build_candidates(context)
        if not cand:
            QMessageBox.information(
                self,
                "无候选",
                f"当前没有「{'可能喜欢' if context == 'like' else '建议删除'}」候选可复核。",
            )
            return
        tag = "可能喜欢" if context == "like" else "建议删除"
        self.log.log_success(f"启动 AI 复核：{len(cand)} 条（{tag}）")
        if context == "like":
            self.btn_ai_like.setEnabled(False)
        else:
            self.btn_ai_del.setEnabled(False)
        from workers.ai import AIRecheckWorker

        self._ai_worker = AIRecheckWorker(
            cand, self.cfg.ai_base_url, self.cfg.ai_key, self.cfg.ai_model, context=context
        )
        self._ai_worker.result.connect(lambda s: self.log.log(str(s)[:300]))
        self._ai_worker.log.connect(self.log.log)
        self._ai_worker.verdict.connect(self._collect_ai_suggestion)
        self._ai_worker.finished.connect(lambda d: self._on_ai_done(d, context))
        start_task(self, self._ai_worker)

    def _on_ai_done(self, data: dict, context: str) -> None:
        if context == "like":
            self.btn_ai_like.setEnabled(True)
        else:
            self.btn_ai_del.setEnabled(True)
        if data.get("cancelled"):
            self.log.log_warning("AI 复核已取消。")
            return
        if data.get("error"):
            self.log.log_error(f"AI 复核失败: {data['error']}")
            QMessageBox.warning(self, "AI 复核失败", str(data["error"]))
            return
        QMessageBox.information(
            self,
            "AI 复核完成",
            f"已复核 {data.get('ok', 0)}/{data.get('total', 0)} 条，判定详情见日志。",
        )

    # ── AI 批量预判待复核 ──
    def _ai_review_and_mark(self) -> None:
        if not self.cfg.ai_enabled:
            QMessageBox.information(
                self, "未启用 AI", "请在「设置」→「本地 AI 二次校验」启用本地 LLM 后使用。"
            )
            return
        if not self.results:
            QMessageBox.information(self, "无候选", "请先点击「🚀 开始分析」。")
            return
        cand = [
            r
            for r in self.results
            if not r.is_seen
            and r.item.id not in self.labels
            and not r.is_junk
            and not r.featureless
            and r.decision == scoring.DEC_REVIEW
        ]
        if not cand:
            QMessageBox.information(self, "无待复核", "当前没有待复核作品。")
            return
        if getattr(self, "_ai_review_worker", None) and self._ai_review_worker.isRunning():
            return
        # 分批（每批 25），串行跑
        self._ai_review_num2id = {r.item.num or "": r.item.id for r in cand}
        self._ai_review_pool = [
            [
                {
                    "item_id": r.item.id,
                    "num": r.item.num or "",
                    "name": r.item.name,
                    "hit": f"{r.s_content:.0%}",
                    "reason": r.reason or "",
                    "actors": list(r.item.actors[:4]),
                    "studios": list(r.item.studios[:4]),
                    "genres": list(r.item.genres[:4]),
                }
                for r in cand[i : i + 25]
            ]
            for i in range(0, len(cand), 25)
        ]
        # 只处理一个有意义的量（防止几十批串行太久）：一次最多 8 批(200部)
        self._ai_review_pool = self._ai_review_pool[:8]
        self._ai_review_marks = []
        self._ai_review_idx = 0
        self.btn_ai_review.setEnabled(False)
        self.log.log_success(
            f"AI 批量预判待复核：共 {len(cand)} 部，将处理前 {min(len(cand), len(self._ai_review_pool) * 25)} 部。"
        )
        self._run_review_batch()

    def _run_review_batch(self) -> None:
        from workers.ai import AIRecheckWorker

        batch = self._ai_review_pool[self._ai_review_idx]
        self._ai_review_worker = AIRecheckWorker(
            batch, self.cfg.ai_base_url, self.cfg.ai_key, self.cfg.ai_model, context="review"
        )
        self._ai_review_worker.log.connect(self.log.log)
        self._ai_review_worker.verdict.connect(self._collect_ai_suggestion)
        self._ai_review_worker.finished.connect(self._on_review_batch_done)
        start_task(self, self._ai_review_worker)

    def _collect_review_verdicts(self, text: str) -> None:
        import re as _re

        for line in _re.split(r"[\r\n]+", str(text)) if text else []:
            m = _re.match(
                r"\s*([A-Za-z0-9\-]+)\s*[:：]\s*(KEEP|DELETE|UNSURE)", line.strip().upper()
            )
            if m and m.group(2) == "DELETE":
                num = line.strip().split(":")[0].strip().split("：")[0].strip()
                item_id = self._ai_review_num2id.get(num)
                if item_id and item_id not in self._ai_review_marks:
                    self._ai_review_marks.append(item_id)

    def _on_review_batch_done(self, data: dict) -> None:
        if data.get("cancelled"):
            self.btn_ai_review.setEnabled(True)
            self._ai_review_pool = []
            self.log.log_warning("批量预判已取消，未启动后续批次。")
            return
        if data.get("error"):
            self.btn_ai_review.setEnabled(True)
            QMessageBox.warning(self, "AI 预判中断", data["error"])
            return
        self._ai_review_idx += 1
        if self._ai_review_idx < len(self._ai_review_pool):
            self._run_review_batch()
            return
        self.btn_ai_review.setEnabled(True)
        n = len(self._ai_review_marks)
        self.log.log_warning(f"AI 预判完成：{n} 部删除建议，请审阅并勾选采纳；尚未改变人工标签。")
        QMessageBox.information(
            self,
            "AI 批量预判完成",
            f"已处理 {self._ai_review_idx} 批，{n} 部删除建议。\n请在AI建议列表审阅并明确采纳，机器建议不会自动写为人工标签。",
        )

    def _score_fingerprint(self):
        from utils.state_context import score_fingerprint

        return score_fingerprint(self.items, self.labels, self.cfg)

    def _collect_ai_suggestion(self, data):
        item_id = str(data.get("item_id") or "")
        verdict = data.get("verdict")
        if item_id not in {item.id for item in self.items} or verdict not in (
            "KEEP",
            "DELETE",
            "UNSURE",
        ):
            return
        self._ai_suggestions[item_id] = dict(
            data, context=state_context(self.cfg), fingerprint=self._score_fingerprint()
        )
        if verdict == "DELETE" and item_id not in self._ai_review_marks:
            self._ai_review_marks.append(item_id)
        self.ai_suggestions.setSortingEnabled(False)
        self.ai_suggestions.setRowCount(0)
        by_id = {item.id: item for item in self.items}
        for sid, suggestion in self._ai_suggestions.items():
            row = self.ai_suggestions.rowCount()
            self.ai_suggestions.insertRow(row)
            check = QTableWidgetItem("")
            check.setFlags(check.flags() | Qt.ItemIsUserCheckable)
            check.setCheckState(Qt.Unchecked)
            check.setData(Qt.UserRole, sid)
            check.setData(ROLE_ITEM_ID, sid)
            check.setData(ROLE_PATH, by_id[sid].path)
            self.ai_suggestions.setItem(row, 0, check)
            for col, text in enumerate(
                (by_id[sid].name, suggestion["verdict"], suggestion.get("reason", ""), self._feat_summary(by_id[sid])), start=1
            ):
                item = QTableWidgetItem(str(text))
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                item.setData(ROLE_ITEM_ID, sid)
                item.setData(ROLE_PATH, by_id[sid].path)
                item.setToolTip(f"{suggestion.get('reason', '')}\n{self._feat_summary(by_id[sid])}\n{by_id[sid].path}")
                self.ai_suggestions.setItem(row, col, item)
        self.ai_suggestions.setSortingEnabled(True)
        if set(self._filter_index) != {it.id for it in self.items}:
            self._index_filters()
        self._apply_filters()

    def _sync_adoption_buttons(self, *_):
        table = self.ai_suggestions
        self.btn_adopt.setEnabled(any(
            not table.isRowHidden(row) and (item := table.item(row, 0)) is not None
            and item.checkState() == Qt.Checked
            for row in range(table.rowCount())
        ))
        self.btn_undo_ai.setEnabled(bool(getattr(self, "_last_ai_adoption", [])))

    def _adopt_ai_suggestions(self):
        if busy(self):
            return
        selected = []
        for row in range(self.ai_suggestions.rowCount()):
            if self.ai_suggestions.isRowHidden(row):
                continue
            item = self.ai_suggestions.item(row, 0)
            if item.checkState() == Qt.Checked:
                suggestion = self._ai_suggestions[item.data(Qt.UserRole)]
                if (
                    suggestion.get("context") != state_context(self.cfg)
                    or suggestion.get("fingerprint") != self._score_fingerprint()
                    or suggestion["item_id"] not in {it.id for it in self.items}
                ):
                    self.log.log_warning("AI建议已因来源、用户或反馈变化失效，请重新生成。")
                    continue
                if suggestion["verdict"] != "UNSURE":
                    selected.append(suggestion)
        if not selected:
            return
        if (
            QMessageBox.question(
                self,
                "确认采纳AI建议",
                f"把明确勾选的 {len(selected)} 条建议转为你的人工决定。文件不会在这里删除。继续？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return
        self._adoption_context = state_context(self.cfg)
        self._last_ai_adoption = [
            (suggestion["item_id"], self.labels.get(suggestion["item_id"]))
            for suggestion in selected
        ]
        self._sync_adoption_buttons()
        for suggestion in selected:
            self.store.set(
                suggestion["item_id"],
                scoring.LABLE_KEEP if suggestion["verdict"] == "KEEP" else scoring.LABEL_DELETE,
            )
        self._refresh_labels()
        events.labels_changed.emit()
        self._refresh_after_change()

    def _undo_ai_adoption(self):
        if self._adoption_context != state_context(self.cfg):
            self._last_ai_adoption = []
            return
        if busy(self) or not getattr(self, "_last_ai_adoption", ()):
            return
        for item_id, label in getattr(self, "_last_ai_adoption", []):
            if label is None:
                self.store.remove(item_id)
            else:
                self.store.set(item_id, label)
        self._last_ai_adoption = []
        self._sync_adoption_buttons()
        self._refresh_labels()
        events.labels_changed.emit()
        self._refresh_after_change()

    # ── 表格 ──
    @staticmethod
    def _feat_summary(it):
        a = ", ".join(str(x) for x in it.actors) if it.actors else ""
        s = ", ".join(str(x) for x in it.studios) if it.studios else ""
        g = ", ".join(str(x) for x in it.genres) if it.genres else ""
        t = ", ".join(str(x) for x in it.tags) if it.tags else ""
        if not (a or s or g or t):
            return "无任何元数据（仅标题，无演员/厂商/类型/标签——只能凭标题/大小判断）"
        parts = []
        if t:
            parts.append(f"标签:{t}")
        if g:
            parts.append(f"类型:{g}")
        if a:
            parts.append(f"演员:{a}")
        if s:
            parts.append(f"厂商:{s}")
        return " ｜ ".join(parts)

    def _prepare_evidence(self):
        """Display actual overlaps against the same cleaned, bucket-scoped profiles.

        These contextual overlaps supplement the original scorer reason; they do
        not recompute the score or claim an overlap alone caused the verdict.
        """
        self._profile_overlaps = {}
        for bucket in {it.bucket for it in self.items}:
            items = [it for it in self.items if it.bucket == bucket]
            features = {it.id: scoring.item_features(it) for it in items}
            liked, disliked = scoring._build_feature_sets_from_map(
                items, self.labels, features, idf=scoring.idf_weights(features))
            for it in items:
                parts = []
                for title, wanted in (("喜欢特征重合", liked), ("不喜欢特征重合", disliked)):
                    matches = [f"{scoring.KIND_CN[kind]}:{value}" for kind, value in features[it.id]
                               if kind in ("actor", "tag", "genre") and (kind, value) in wanted]
                    parts.append(f"{title}：{'、'.join(matches) if matches else '无'}")
                self._profile_overlaps[it.id] = "当前同分类画像 · " + "；".join(parts)

    def _reason_details(self, result):
        original = result.reason or "评分器未提供具体依据；请人工核对"
        overlap = getattr(self, "_profile_overlaps", {}).get(result.item.id, "")
        detail = f"{original} ｜ 内容命中度 {result.s_content:.1%}"
        if overlap:
            detail += " ｜ " + overlap
        return detail

    def _fill_tables(self) -> None:
        # Normalize restored snapshots too, before scoring evidence and facets.
        seen = set()
        for it in [*self.items, *(r.item for r in self.results)]:
            if id(it) in seen:
                continue
            seen.add(id(it))
            it.tags = normalize_metadata_labels(it.tags)
            it.genres = normalize_metadata_labels(it.genres)
        self._prepare_evidence()
        self._index_filters()
        self._updating_tables = True
        self._protected_paths = protected_media_paths(self.items, self.labels)
        like_rows, del_rows, done_rows = [], [], []

        for r in self.results:
            it = r.item
            mb = f"{it.size_mb} MB" if it.size_mb else ""
            if r.item.id in self.labels:
                done_rows.append((it.num or "", it.name, self.labels[r.item.id], mb, it.id, it.path))
            elif r.decision == scoring.DEC_LIKE and not r.is_seen:
                like_rows.append(
                    (
                        it.num or "",
                        it.name,
                        f"{r.s_content:.0%}",
                        self._reason_details(r),
                        self._feat_summary(it),
                        it.id,
                        it.path,
                    )
                )
            elif (r.decision == scoring.DEC_DELETE and not r.is_seen and not r.is_junk
                  and normalized_path(it.path) not in self._protected_paths):
                # 排除 Jellyfin 附属文件(theme/缩略图)，它们不是作品，不该进删除建议
                del_rows.append(
                    (
                        it.num or "",
                        it.name,
                        f"{r.s_content:.0%}",
                        self._reason_details(r),
                        self._feat_summary(it),
                        it.id,
                        it.path,
                    )
                )
        self._set_table(self.tab_like, like_rows)
        self._set_table(self.tab_del, del_rows)
        self._set_table(self.tab_done, done_rows)
        # 存行供卡片视图用
        self._tab_rows = {"like": like_rows, "del": del_rows, "done": done_rows}
        # 路径 → 封面 映射（卡片视图缩略图用）
        self._tab_covers = {it.path: it.cover for it in self.items if it.cover}
        self._updating_tables = False
        self._apply_filters()

    def _set_table(self, table: QTableWidget, rows: list) -> None:
        # 必须先关排序再填充：排序开启时逐行 setItem 会因首列排序移行，导致错位/空白
        table.setSortingEnabled(False)
        table.setRowCount(0)
        table.setRowCount(len(rows))
        ncols = table.columnCount()
        by_id = {it.id: it for it in self.items}
        table._search_text = {}
        for r, row in enumerate(rows):
            item_id = row[-2] if len(row) >= ncols + 2 else None
            source = by_id.get(item_id)
            metadata = row[4] if ncols == 5 else self._feat_summary(source) if source else ""
            table._search_text[item_id] = label_key(" ".join(str(v) if v else "—" for v in row[:ncols]))
            for c in range(ncols):
                v = row[c] if c < len(row) else ""
                s = str(v) if str(v) else "—"
                if _NUM_RE.match(s):
                    # 数值列(命中度/大小)：显示原文、按数值排序
                    item = NumItem(s)
                    try:
                        item.setData(Qt.UserRole, float(s.split()[0].rstrip("%")))
                    except (TypeError, ValueError):
                        item.setData(Qt.UserRole, 0.0)
                else:
                    item = QTableWidgetItem(s)
                item.setData(ROLE_PATH, row[-1])  # 文件路径（自定义角色，不占 UserRole）
                item.setData(ROLE_ITEM_ID, item_id)
                item.setToolTip("\n".join([str(v), metadata, str(row[-1])]))
                table.setItem(r, c, item)
        table.setSortingEnabled(True)

    # ── 表格/卡片视图切换（列表 tab）──
    def _current_list_key(self):
        idx = self.main_tabs.currentIndex()
        if idx == 0 or idx > 3:
            return None
        return ("like", "del", "done")[idx - 1]

    def _sync_view_button(self):
        key = self._current_list_key()
        self.btn_view.setVisible(bool(key))
        if key:
            self.btn_view.setText(
                "表格视图" if self._list_stack[key].currentIndex() else "卡片视图"
            )

    def _toggle_view(self) -> None:
        key = self._current_list_key()
        if not key:
            return
        stack = self._list_stack[key]
        if stack.currentIndex() == 0:
            stack.setCurrentIndex(1)
            self.btn_view.setText("表格视图")
            self._rebuild_cards(key)
        else:
            stack.setCurrentIndex(0)
            self.btn_view.setText("卡片视图")
        self._sync_archive_review()

    def _rebuild_cards(self, key: str | None = None) -> None:
        key = key or self._current_list_key()
        if not key:
            return
        rows = (getattr(self, "_tab_rows", {}) or {}).get(key, []) or []
        ids = getattr(self, "_matched_ids", {}).get({"like": 1, "del": 2, "done": 3}[key], set())
        filtered = [row for row in rows if row[-2] in ids]
        view = self._card_views[key]
        if view["rows"] != filtered:
            view["start"] = 0
        view["rows"] = filtered
        self._turn_cards(key, "refresh")

    def _turn_cards(self, key, command):
        view = self._card_views[key]
        rows = view["rows"]
        last = max(0, (len(rows) - 1) // CARD_PAGE_SIZE * CARD_PAGE_SIZE)
        start = view["start"]
        start = {"first": 0, "back": max(0, start - CARD_PAGE_SIZE),
                 "forward": min(last, start + CARD_PAGE_SIZE), "last": last}.get(command, start)
        end = min(len(rows), start + CARD_PAGE_SIZE)
        view["start"] = start
        view["pager"].setVisible(len(rows) > CARD_PAGE_SIZE)
        for name in ("first", "back"):
            view[name].setEnabled(start > 0)
        for name in ("forward", "last"):
            view[name].setEnabled(end < len(rows))
        view["status"].setText(f"{start + 1}–{end} / {len(rows)}")
        lay = self._list_cardlay[key]
        self._clear_layout(lay)
        if not rows:
            lbl = QLabel("当前分类无数据。")
            lbl.setProperty("cssClass", "text-muted")
            lay.addWidget(lbl)
        else:
            for row in rows[start:end]:
                lay.addWidget(self._make_result_card(row))
        lay.addStretch()
        view["scroll"].verticalScrollBar().setValue(0)
        self._sync_archive_review()

    def _make_result_card(self, row: tuple) -> QFrame:
        card = QFrame()
        card.setProperty("cssClass", "panel-card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(4)
        num, name = row[0], row[1]
        meta2 = row[2] if len(row) > 2 else ""
        meta3 = row[3] if len(row) > 3 else ""
        path = row[-1] if len(row) >= 5 else ""
        top = QHBoxLayout()
        top.setSpacing(10)
        cover = CoverThumb(size=64)
        cover.set_cover((getattr(self, "_tab_covers", {}) or {}).get(path))
        top.addWidget(cover, 0, Qt.AlignTop)
        title = QLabel(f"{num or '—'}　{name or ''}")
        title.setWordWrap(True)
        top.addWidget(title, 1)
        tag = QLabel(str(meta2))
        top.addWidget(tag)
        lay.addLayout(top)
        detail = QLabel(str(meta3))
        detail.setWordWrap(True)
        lay.addWidget(detail)
        item_id = row[-2]
        source = self._items_by_id.get(item_id)
        if source:
            metadata = QLabel(self._feat_summary(source))
            metadata.setWordWrap(True)
            lay.addWidget(metadata)
        card.setToolTip("双击打开文件所在位置" if path else "")
        if path:

            def _open(ev, p=path):
                if ev.button() == Qt.LeftButton and os.path.exists(p):
                    subprocess.Popen(f'explorer /select,"{os.path.normpath(p)}"')

            card.mouseDoubleClickEvent = _open
        return card

    def _open_row_file(self, item: QTableWidgetItem) -> None:
        path = item.data(ROLE_PATH)
        if path and os.path.exists(path):
            subprocess.Popen(f'explorer /select,"{os.path.normpath(path)}"')

    # ── 渲染 ──
    @staticmethod
    def _clear_layout(lay) -> None:
        """递归清空一个布局，连嵌套子布局里的 widget 也一起删干净。

        卡片叠加的根因：旧代码只 takeAt(0) 后对 it.widget() 删 widget，
        但内容被放进嵌套子布局(body/detail)时，it.widget() 对子布局返回 None，
        子布局里的旧 QLabel 永远不会被删除，于是新旧卡片层层叠在一起。
        """
        while lay.count():
            it = lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
                continue
            sub = it.layout()
            if sub is not None:
                # 递归清空子布局内的所有 widget
                ReviewPage._clear_layout(sub)

    def _clear_card(self, text: str = "点击「开始分析」加载全库评分…") -> None:
        self.decisions.hide()
        self._clear_layout(self.card_lay)
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        self.card_lay.addWidget(lbl)

    def _render_card(self, r, idx: int, total: int) -> None:
        self.decisions.show()
        self.card_scroll.verticalScrollBar().setValue(0)
        self._clear_layout(self.card_lay)
        it = r.item
        muted = theme.color("text_muted")
        txt = theme.color("text_primary")

        pos = QLabel(f"待复核　{idx + 1} / {total}　·　剩余 {total - idx - 1} 部")
        pos.setStyleSheet(f"font-size:12px; color:{muted};")
        card_header = QHBoxLayout()
        card_header.addWidget(pos, 1)
        self.play_button = QPushButton("播放　Enter")
        self.play_button.clicked.connect(self._play_current)
        self.folder_button = QPushButton("打开文件位置　空格")
        self.folder_button.clicked.connect(self._open_current_folder)
        self.file_menu = ActionMenu("文件", (self.play_button, self.folder_button))
        self.file_menu.setEnabled(bool(it.path))
        card_header.addWidget(self.file_menu)
        self.card_lay.addLayout(card_header)

        # 左侧封面 + 右侧信息
        body = QHBoxLayout()
        body.setSpacing(14)
        cover = CoverThumb(size=112)
        cover.set_cover(it.cover)
        body.addWidget(cover, 0, Qt.AlignTop)
        detail = QVBoxLayout()
        detail.setSpacing(6)

        name = QLabel(it.name)
        name.setStyleSheet(f"font-size:16px; font-weight:bold; color:{txt};")
        name.setWordWrap(True)
        detail.addWidget(name)

        meta = (
            f"番号: {it.num or '—'}　|　年份: {it.year or '—'}　|　大小: {it.size_mb if it.size_mb else '—'} MB\n"
            f"分类: {it.bucket}　|　无码: {'是' if it.is_uncensored else '否'}　|　"
            f"CD分卷: {'是' if it.is_cd else '否'}"
        )
        m = QLabel(meta)
        m.setStyleSheet(f"font-size:12px; color:{muted};")
        m.setWordWrap(True)
        detail.addWidget(m)

        for label, vals in [
            ("演员", it.actors),
            ("厂商", it.studios),
            ("类型", it.genres),
            ("标签", it.tags),
        ]:
            if vals:
                suffix = f" …（共 {len(vals)} 项，悬停查看全部）" if len(vals) > 8 else ""
                v = QLabel(f"{label}: {', '.join(str(x) for x in vals[:8])}{suffix}")
                v.setToolTip(f"{label}: {', '.join(str(x) for x in vals)}")
                v.setWordWrap(True)
                detail.addWidget(v)

        if r.featureless:
            bar_label = QLabel("该条没有任何可用元数据（无法预测），只能人工判断")
            bar_label.setWordWrap(True)
            bar_label.setStyleSheet(f"color:{theme.color('warning')};")
            detail.addWidget(bar_label)
        else:
            pct = int(r.s_content * 100)
            bar = QProgressBar()
            bar.setFormat("命中度 %p%")
            bar.setRange(0, 100)
            bar.setValue(pct)
            detail.addWidget(bar)

        reason = QLabel(f"依据：{self._reason_details(r)}")
        reason.setStyleSheet(f"font-size:12px; color:{theme.color('text_muted')};")
        reason.setWordWrap(True)
        detail.addWidget(reason)

        body.addLayout(detail, 1)
        self.card_lay.addLayout(body)

    def _play_current(self) -> None:
        idx = self._current_index()
        if idx < 0:
            return
        sid = self.deck_ids[idx]
        item = next(x for x in self.items if x.id == sid)
        if item.path and os.path.exists(item.path):
            os.startfile(item.path)  # 用系统默认播放器打开

    def _render_counts(self, counts: dict | None) -> None:
        self._restore_skipped_btn.setEnabled(bool(self._skipped))
        if counts:
            self._last_counts = counts
        else:
            self.counts_label.setText(
                f"已人工打标: {len(self.labels)} ｜ 待复核: {len(self.deck_ids)}"
                f" ｜ 跳过(搁置): {len(self._skipped)}"
            )
            self.counts_label.setToolTip(self.counts_label.text())
            return
        text = (f"已保留 {counts.get('keep', 0)}　可能喜欢 {counts.get('like', 0)}"
                f"　建议删除 {counts.get('delete', 0)}　待复核 {counts.get('review', 0)}"
                f"　人工打标 {len(self.labels)}　跳过 {len(self._skipped)}")
        self.counts_label.setText(text)
        self.counts_label.setToolTip(text)

    def apply_theme(self) -> None:
        """主题切换后重渲染动态色部分。"""
        if self.results:
            self._render_counts(self._last_counts)
            self._show_current()

    # ── 键盘 ──
    def keyPressEvent(self, event):
        if self.focusWidget() in (self.filter_text, self.facet_search, self.filter_bucket,
                                  self.filter_mode, self.facet_selection, self.filter_facets,
                                  self.selected_facets, self.facet_group, self.facet_sort, self.tab_like,
                                  self.tab_del, self.tab_done, self.ai_suggestions):
            super().keyPressEvent(event)
            return
        if busy(self):
            event.ignore()
            return
        key = event.key()
        if key == Qt.Key_Z and (event.modifiers() & Qt.ControlModifier):
            self._undo()
            return
        if self.main_tabs.currentIndex() != 0:
            # The review deck remains intact while another result page is active.
            # Never apply its card shortcuts to an invisible work item.
            super().keyPressEvent(event)
            return
        if key == Qt.Key_Right:
            self._label("keep")
            return
        if key == Qt.Key_Left:
            self._label("delete")
            return
        if key == Qt.Key_Down:
            self._label("skip")
            return
        if key in (Qt.Key_Return, Qt.Key_Enter):
            self._play_current()
            return
        if key == Qt.Key_Space and not (event.modifiers() & Qt.ControlModifier):
            self._open_current_folder()
            return
        super().keyPressEvent(event)

    def _open_current_folder(self) -> None:
        idx = self._current_index()
        if idx < 0:
            return
        sid = self.deck_ids[idx]
        item = next(x for x in self.items if x.id == sid)
        if item.path and os.path.exists(item.path):
            subprocess.Popen(f'explorer /select,"{os.path.normpath(item.path)}"')

    def _close_auxiliary_windows(self):
        self.log_dialog.close()
        for button in self.findChildren(ActionMenu):
            button.menu().close()

    def hideEvent(self, event):
        self._close_auxiliary_windows()
        super().hideEvent(event)

    def shutdown(self) -> None:
        self._close_auxiliary_windows()
        stop_page(self)

    def on_context_changed(self):
        self._last_action = None
        self.btn_analyze.setText("开始分析")
        self.btn_undo.setEnabled(False)
        self._last_counts = None
        self._render_counts(None)
        self.progress.setValue(0)
        self._last_ai_adoption = []
        self._ai_suggestions = {}
        self._ai_review_marks = []
        self._ai_review_pool = []
        self._label_anchor = None
        self.ai_suggestions.setRowCount(0)
        self._filter_index = {}
        self._facet_index = FacetIndex([])
        self._facet_page_state = {}
        self._profile_overlaps = {}
        self._clear_filters()
