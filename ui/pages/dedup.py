"""重复版本处理页 - 同番号分组，留优删差(移入可恢复隔离区)；CD 分卷保护。

依据 scoring.dedup_groups：
- 真重复（同番号 >=2 且非全 CD）→ 组内按 无码/完整/大/新 排序，差版本一键可恢复隔离区
- CD 全分卷组 → 保护，不自动处理，提示整体查看

本页改进（修复"无法手动选 + 只显示名称 + 误识别附属文件"）：
1. `dedup_groups` 已排除 theme/fanart/backdrop/trailer/极小占位等 Jellyfin 附属文件，
   不再把片头/背景当成"同番号重复版本"而误删正片。
2. 每组每一版本行都带【勾选框】+ 完整【标签/演员/类型】辅助信息 + 封面，
   默认勾选"建议删差"版本；可手动勾选/取消，删除只删勾选版本。
"""

from __future__ import annotations

from ui.services import busy, start_task, stop_page, events, state_context

import os

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QLabel,
    QPushButton,
    QProgressBar,
    QMessageBox,
    QTreeWidget,
    QTreeWidgetItem,
    QHeaderView,
    QAbstractItemView,
)

from config import DATA_DIR, ToolkitConfig
from ui import theme
from ui.widgets import LogPanel, ScrollableListDialog
from ui.workflow import ActionBar, PageHeader
from ui.disclosure import Disclosure
from utils import scoring
from utils.labels import LabelStore
from utils.media_filter import normalized_path, protected_media_paths
from utils.trash import DeleteJournal
from ui.services import analysis_worker, finish_analysis, continue_analysis, library_payload, after_stopped
from shiboken6 import isValid
from workers.scorer import AnalyzeWorker
from workers.trash import TrashWorker

ROLE_ITEM_ID = Qt.UserRole + 1  # 版本 item id
ROLE_PATH = Qt.UserRole + 2  # 版本文件路径
ROLE_SIZE = Qt.UserRole + 3  # 版本字节数
ROLE_IS_LOSER = Qt.UserRole + 4  # 是否系统建议删差


def _size_str(n: int | None) -> str:
    return f"{n / 1024 / 1024:.0f} MB" if n else "—"


def _feat_summary(it) -> str:
    """版本辅助信息：演员/厂商/类型/标签（供用户区分保留哪个）。"""
    a = ", ".join(str(x) for x in it.actors[:4]) if it.actors else ""
    s = ", ".join(str(x) for x in it.studios[:2]) if it.studios else ""
    g = ", ".join(str(x) for x in it.genres[:3]) if it.genres else ""
    t = ", ".join(str(x) for x in it.tags[:6]) if it.tags else ""
    parts = []
    if a:
        parts.append(f"演员:{a}")
    if s:
        parts.append(f"厂商:{s}")
    if g:
        parts.append(f"类型:{g}")
    if t:
        parts.append(f"标签:{t}")
    if not parts:
        return "无标签/演员信息（仅凭名称、大小、码率判断）"
    return " ｜ ".join(parts)


class DedupPage(QWidget):
    """重复版本处理页。"""

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._state_context = state_context(cfg)
        self.store = LabelStore(DATA_DIR / "smart.db", context=state_context(self.cfg))
        self.journal = DeleteJournal(DATA_DIR / "trash_journal.db")
        self.analyzer: AnalyzeWorker | None = None
        self.trash_worker: TrashWorker | None = None
        self.labels: dict = self.store.all()
        self.groups: list[dict] = []
        self._item2id: dict[str, str] = {}  # path -> item id（查勾选）
        self._in_check_sync: bool = False  # 防止勾选联动递归触发
        self._ai_predictions = {}
        self._protected_paths = set()
        self._setup_ui()
        events.labels_changed.connect(self._refresh_labels)

    def _refresh_labels(self):
        self._ai_predictions = {}
        self.adopt_ai.setEnabled(False)
        self.store = LabelStore(DATA_DIR / "smart.db", context=state_context(self.cfg))
        self.labels = self.store.all()

    def _setup_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(10)

        root.addWidget(PageHeader("重复处理", "勾选要归档的版本，每组至少保留一份。CD 分卷不会自动勾选。"))
        self.btn_load = QPushButton("加载重复分组")
        self.btn_load.setProperty("cssClass", "accent")
        self.btn_load.clicked.connect(self._load)
        self.btn_reset = QPushButton("恢复默认勾选")
        self.btn_reset.setEnabled(False)
        self.btn_reset.setToolTip("重新按「建议删差」规则勾选每个版本，取消你手动改动。")
        self.btn_reset.clicked.connect(self._reset_checks)
        self.btn_all = QPushButton("审阅并归档…")
        self.btn_all.setEnabled(False)
        self.btn_all.clicked.connect(self._trash_checked)
        self.btn_ai_dedup = QPushButton("AI 判定重复组")
        self.btn_ai_dedup.setEnabled(False)
        self.btn_ai_dedup.setToolTip(
            "AI给出逐组建议。你明确采纳后才改变勾选，删除仍须审阅路径计划。"
        )
        self.btn_ai_dedup.clicked.connect(self._ai_dedup)
        adopt_ai = self.adopt_ai = QPushButton("采纳 AI 建议…")
        adopt_ai.setEnabled(False)
        adopt_ai.clicked.connect(self._apply_ai_predictions)
        self.progress = QProgressBar()
        self.progress.setValue(0)

        self.summary = QLabel("加载重复分组后，可逐项核对文件、标签和大小。")
        self.summary.setWordWrap(True)
        root.addWidget(self.summary)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["版本文件", "辅助标签 / 演员 / 类型", "大小", "路径"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.tree.header().setSectionResizeMode(1, QHeaderView.Interactive)
        self.tree.header().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.tree.header().setSectionResizeMode(3, QHeaderView.Stretch)
        self.tree.header().setDefaultSectionSize(360)
        self.tree.setColumnWidth(1, 250)
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.itemChanged.connect(self._on_item_check_changed)  # 组头全选 ↔ 子项联动
        root.addWidget(self.tree, 1)

        self.log = LogPanel()
        self.logs = Disclosure("分析与归档日志", self.log)
        self.logs.hide()
        self.log.textChanged.connect(lambda: self.logs.setVisible(not self.log.document().isEmpty()))
        root.addWidget(self.logs)
        self.selection_note = QLabel()
        self._action_footer = ActionBar(
            self.btn_load, secondary=(self.btn_all,), status=self.selection_note,
            progress=self.progress, more=(self.btn_reset, None, self.btn_ai_dedup, self.adopt_ai)
        )
        root.addWidget(self._action_footer)
        self.selection_note.hide()

    def continue_from_library(self, payload):
        return continue_analysis(self, payload, self._on_loaded)

    def _load(self) -> None:
        self._refresh_labels()
        if busy(self):
            return
        if self.analyzer and self.analyzer.isRunning():
            return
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
        if not finish_analysis(self, data, "items"):
            return
        self._ai_predictions = {}
        self.adopt_ai.setEnabled(False)
        from utils.labels import legacy_protection_labels

        self._legacy_protection = data.get("legacy_protection")
        if self._legacy_protection is None:
            self._legacy_protection = legacy_protection_labels(
                DATA_DIR / "smart.db", data["items"], self.labels, cfg=self.cfg
            )
        self._protected_paths = protected_media_paths(data["items"], self.labels, self._legacy_protection)
        self.groups = scoring.dedup_groups(
            data["items"], labels={**self._legacy_protection, **self.labels}
        )
        self._render_tree()
        # TaskManager restores its initial button states after finished slots
        # run. The newly loaded tree, not the earlier selection, is authoritative.
        after_stopped(self, self._selection_changed)
        n_group = len(self.groups)
        n_loser = sum(len(g["losers"]) for g in self.groups)
        self.summary.setText(
            f"重复组 {n_group} 个　·　建议归档 {n_loser} 项　·　历史归档 {self.journal.count()} 项"
            if n_group else "当前范围没有重复版本。"
        )
        self.log.log_success(
            f"发现重复组 {n_group} 个，差版本 {n_loser} 条（已排除 theme/fanart/预告等附属文件）"
        )

    # ── 树渲染 ──
    def _on_item_check_changed(self, item: QTreeWidgetItem, column: int) -> None:
        """组头「全选」勾选框 ↔ 组内子项 双向联动。

        ⚠ PySide6 信号时序坑：itemChanged 发出时 item.checkState() 还是旧值
        （实测 setCheckState 后 handler 内读到的仍是修改前状态），所以不能在
        handler 里直接读 item.checkState() 判断方向，必须用 QTimer 延迟到事件循环，
        此时 checkState() 已是新值。
        """
        if column != 0 or self._in_check_sync:
            return
        # 延迟到下一个事件循环，确保 item.checkState() 已更新为点击后的新值
        QTimer.singleShot(0, self.tree, lambda: self._apply_check_sync(item))

    def _apply_check_sync(self, item: QTreeWidgetItem) -> None:
        if self._in_check_sync or not isValid(item) or item.treeWidget() is not self.tree:
            return
        self._in_check_sync = True
        try:
            grp = item.parent()
            if grp is None:
                # 组头变化 → 同步所有子项到组头当前状态
                check = item.checkState(0)
                for i in range(item.childCount()):
                    child = item.child(i)
                    if child.checkState(0) != check:
                        child.setCheckState(0, check)
            else:
                self._sync_group_check(grp)
        finally:
            self._in_check_sync = False
        self._selection_changed()

    def _selection_changed(self):
        if "selection_note" not in self.__dict__:
            return
        targets = self._collect_checked()
        selected = {path for path, _ in targets}
        full_groups = [
            paths for group in self.groups
            if (paths := {item.path for item in group["items"]}) and paths <= selected
        ]
        excluded = set().union(*full_groups)
        protected = {path for path in selected if normalized_path(path) in self._protected_paths}
        self.btn_all.setEnabled(bool(selected - excluded - protected))
        self.btn_reset.setEnabled(bool(self.groups))
        self.btn_ai_dedup.setEnabled(any(not group["all_cd"] for group in self.groups))
        self.selection_note.setVisible(bool(self.groups))
        size = sum(size or 0 for _, size in targets)
        text = f"已勾选 {len(targets)} 项" + (f"（约 {_size_str(size)}）" if size else "")
        if full_groups:
            text += f"　·　已排除 {len(full_groups)} 个全选组，请取消勾选要保留的版本"
        if protected:
            text += f"　·　另有观看记录或保留标记的 {len(protected)} 项不归档"
        self.selection_note.setText(text)

    @staticmethod
    def _sync_group_check(group):
        if not group.flags() & Qt.ItemIsUserCheckable:
            return
        count = group.childCount()
        checked = sum(group.child(i).checkState(0) == Qt.Checked for i in range(count))
        group.setCheckState(
            0, Qt.Unchecked if not checked else Qt.Checked if checked == count else Qt.PartiallyChecked
        )

    def _reset_checks(self) -> None:
        """重新按"建议删差"规则勾选每个版本，取消手动改动。"""
        self._in_check_sync = True
        try:
            start = 0
            for g in self.groups:
                grp_item = self.tree.topLevelItem(start)
                start += 1
                if grp_item is None:
                    continue
                # 同步组头默认态（全 CD 组无勾选框）
                if grp_item.flags() & Qt.ItemIsUserCheckable:
                    grp_item.setCheckState(0, Qt.Unchecked)
                for i, it in enumerate(g["items"]):
                    child = grp_item.child(i)
                    if child is None:
                        continue
                    loser = it.id in g["losers"] and not g["all_cd"]
                    child.setCheckState(0, Qt.Checked if loser else Qt.Unchecked)
                self._sync_group_check(grp_item)
        finally:
            self._in_check_sync = False
        self.log.log_info("已恢复默认勾选（按建议删差规则）。")
        self._selection_changed()

    def _qcolor(self, key: str):
        return QColor(theme.color(key))

    def _render_tree(self) -> None:
        checks = {}
        for row in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(row)
            for idx in range(top.childCount()):
                child = top.child(idx)
                checks[child.data(0, ROLE_PATH)] = child.checkState(0)
        self.tree.clear()
        self._item2id = {}
        muted = theme.color("text_muted")
        danger = theme.color("danger")
        success = theme.color("success")
        self._in_check_sync = True  # 填充期间屏蔽勾选联动
        try:
            for g in self.groups:
                names = sorted({name for item in g["items"] for name in getattr(item, "library_names", [])})
                scope = " ｜ " + " / ".join(names) if names else ""
                grp_item = QTreeWidgetItem([f"{g['num']}  ({len(g['items'])}个版本){scope}", "", "", ""])
                if g["all_cd"]:
                    # 全 CD 分卷组：保护，移除"全选"勾选框（避免误删分卷）。
                    # QTreeWidgetItem 默认 flags 就含 ItemIsUserCheckable（实测），必须显式移除。
                    grp_item.setFlags(grp_item.flags() & ~Qt.ItemIsUserCheckable)
                    grp_item.setText(1, "全 CD 分卷(保护)")
                    grp_item.setForeground(1, QColor(muted))
                else:
                    # 真重复组：组头"全选"勾选框（勾=整组删除，默认不勾）
                    grp_item.setFlags(grp_item.flags() | Qt.ItemIsUserCheckable)
                    grp_item.setCheckState(0, Qt.Unchecked)
                    grp_item.setToolTip(0, "切换整组勾选。整组全选时不会归档，请取消勾选要保留的版本。")
                    grp_item.setText(1, "真重复（建议删差）")
                self.tree.addTopLevelItem(grp_item)

                for it in g["items"]:
                    is_loser = it.id in g["losers"] and not g["all_cd"]
                    desc = []
                    desc.append("无码" if it.is_uncensored else "有码")
                    if it.is_cd:
                        desc.append(f"CD{it.cd_index or ''}")
                    desc.append("完整" if not it.is_cd else "分卷")
                    desc.append(f"{it.year or '?'}")
                    name_line = f"{os.path.basename(it.path)}"
                    child = QTreeWidgetItem(
                        [
                            name_line,
                            _feat_summary(it),
                            _size_str(it.size),
                            it.path,
                        ]
                    )
                    # 可勾选：默认勾选"建议删差"版本；CD 全分卷组不勾
                    child.setFlags(child.flags() | Qt.ItemIsUserCheckable)
                    child.setCheckState(
                        0, checks.get(it.path, Qt.Checked if is_loser else Qt.Unchecked)
                    )
                    child.setToolTip(
                        0, f"{'⚠ 建议删差（保留更优版本）' if is_loser else '保留'}\n{it.path}"
                    )
                    child.setToolTip(1, " ｜ ".join(desc) + " ｜ " + (it.num or "无番号"))
                    child.setToolTip(3, it.path)
                    # 颜色：建议删差红，保留绿
                    child.setForeground(1, QColor(danger if is_loser else success))
                    # 存 id 供删除勾选时反查
                    self._item2id[it.path] = it.id
                    # 存元数据到自定义角色，供删除时取 size
                    child.setData(0, ROLE_ITEM_ID, it.id)
                    child.setData(0, ROLE_PATH, it.path)
                    child.setData(0, ROLE_SIZE, it.size)
                    child.setData(0, ROLE_IS_LOSER, is_loser)
                    grp_item.addChild(child)
                self._sync_group_check(grp_item)
            self.tree.expandAll()
        finally:
            self._in_check_sync = False
        self._selection_changed()

    # ── 勾选统计与删除 ──
    def _collect_checked(self) -> list[tuple[str, int]]:
        """收集所有被勾选"删除"的版本（不含已勾选为保护态的 CD 整组）。返回 [(path, size)]。"""
        targets: list[tuple[str, int]] = []
        seen = set()
        top_count = self.tree.topLevelItemCount()
        for gi in range(top_count):
            grp = self.tree.topLevelItem(gi)
            c = grp.childCount()
            for i in range(c):
                child = grp.child(i)
                if child.checkState(0) == Qt.Checked:
                    p = child.data(0, ROLE_PATH)
                    if p and p not in seen:
                        seen.add(p)
                        targets.append((p, child.data(0, ROLE_SIZE)))
        return targets

    def _planned_targets(self, retained_versions=None):
        if getattr(self, "_library_generation", None) and not library_payload(self):
            return []
        targets = self._collect_checked()
        selected = {path for path, _ in targets}
        selected_keys = {os.path.normcase(os.path.abspath(path)) for path in selected}
        fresh_labels = self.store.all()
        blocked = set()
        for group in self.groups:
            paths = {item.path for item in group["items"]}
            if not paths.intersection(selected):
                continue
            # A retained version listed by the library may since have moved or
            # disappeared. Never treat a missing file as the remaining copy.
            retained = tuple(path for path in paths - selected if
                path and os.path.normcase(os.path.abspath(path)) not in selected_keys
            )
            if not any(os.path.isfile(path) and not os.path.islink(path) for path in retained):
                blocked.update(paths)
            elif retained_versions is not None:
                for path in paths.intersection(selected):
                    retained_versions[path] = retained
            protected = protected_media_paths(
                group["items"], fresh_labels, getattr(self, "_legacy_protection", {})
            )
            for path in paths:
                key = normalized_path(path)
                if key in protected or key in self._protected_paths:
                    blocked.add(path)
        return [(path, size) for path, size in targets if path not in blocked]

    def _trash_checked(self) -> None:
        if busy(self, mutating=True):
            return
        if getattr(self, "_library_generation", None) and not library_payload(self):
            self.summary.setText("库或反馈已更新，请重新加载重复分组再审阅。")
            return
        targets = self._planned_targets()
        if not targets:
            QMessageBox.information(
                self, "没有可归档项",
                "请勾选差版本，并确保同组还有可访问的保留文件。收藏、已播放或受保护的版本不会归档。"
            )
            return
        total = sum(s or 0 for _, s in targets)
        if not ScrollableListDialog.ask(
            self, title="确认移入可恢复隔离区",
            headline=f"将归档 {len(targets)} 个版本（约 {_size_str(total)}）",
            lines=[path for path, _ in targets],
            notes="已排除受保护作品和没有其他可用版本的分组。可在任务中心恢复。",
            ok_text="确认归档",
        ):
            return
        retained_versions = {}
        if busy(self, mutating=True) or targets != self._planned_targets(retained_versions):
            self.log.log_warning("保留版本、保护标记或任务状态已变化，请重新审阅。")
            return
        self.btn_all.setEnabled(False)
        self.progress.setValue(0)
        self.trash_worker = TrashWorker(
            targets, journal=self.journal, reason="重复去重(手动勾选)",
            retained_versions=retained_versions,
        )
        self.trash_worker.log.connect(self.log.log)
        self.trash_worker.progress.connect(self.progress.setValue)
        self.trash_worker.finished.connect(self._on_done)
        if not start_task(self, self.trash_worker):
            self.btn_all.setEnabled(True)

    def _on_done(self, stats: dict) -> None:
        self.btn_all.setEnabled(not stats.get("ok"))
        failed = stats.get("error") or stats.get("fail")
        self.progress.setValue(0 if failed or stats.get("cancelled") else 100)
        summary = f"本次归档成功 {stats.get('ok', 0)} 项，失败 {stats.get('fail', 0)} 项"
        if stats.get("cancelled"):
            self.log.log_warning("已取消。" + summary)
        elif failed:
            self.log.log_error(summary)
            QMessageBox.warning(
                self, "归档未完整完成", str(stats.get("error") or summary)
            )
        else:
            self.log.log_success(summary)
        # 刷新已删数量；重载分组以移除已删版本
        self.summary.setText(
            f"重复组 {len(self.groups)} 个 ｜ 已删除记录 {self.journal.count()} 条"
        )
        if stats.get("ok"):
            events.media_changed.emit([])
            if not stats.get("cancelled"):
                self._on_loaded_dedup_refresh()

    def _on_loaded_dedup_refresh(self) -> None:
        """删除后重新加载分组（后台），确保界面与磁盘一致。"""
        if self.analyzer and self.analyzer.isRunning():
            return
        self.analyzer = analysis_worker(
            self.cfg,
            self.labels,
            exclude_keywords=self.cfg.exclude_path_keywords,
            th_keep=self.cfg.score_th_keep / 100,
            th_delete=self.cfg.score_th_delete / 100,
        )
        self.analyzer.finished.connect(self._on_loaded)
        if not start_task(self, self.analyzer):
            self.summary.setText("归档后未能刷新分组，请重新加载。")

    # ── AI 判定重复组 ──
    def _ai_dedup(self) -> None:
        if busy(self):
            return
        from workers.ai import AIDedupWorker

        if not self.cfg.ai_enabled:
            QMessageBox.information(
                self, "未启用 AI", "请在「设置」→「本地 AI 二次校验」启用本地 LLM。"
            )
            return
        if not getattr(self, "groups", None):
            QMessageBox.information(self, "无分组", "请先「🔍 加载重复分组」。")
            return
        if getattr(self, "_dedup_ai", None) and self._dedup_ai.isRunning():
            return
        groups = [g for g in self.groups if not g["all_cd"] and len(g["items"]) >= 2]
        if not groups:
            QMessageBox.information(self, "无候选", "没有可判定的重复组。")
            return
        payload = [
            {
                "num": g.get("group_id") or g["num"],
                "items": [
                    {
                        "id": it.id,
                        "name": it.name,
                        "size_mb": getattr(it, "size_mb", ""),
                        "is_cd": it.is_cd,
                        "cd_index": it.cd_index,
                        "is_uncensored": it.is_uncensored,
                    }
                    for it in g["items"]
                ],
            }
            for g in groups
        ]
        self.btn_ai_dedup.setEnabled(False)
        self._dedup_ai = AIDedupWorker(
            payload, self.cfg.ai_base_url, self.cfg.ai_key, self.cfg.ai_model
        )
        self._dedup_ai.log.connect(self.log.log)
        self._dedup_ai.result.connect(self._note_dedup)
        self._dedup_ai.verdict.connect(self._collect_ai_prediction)
        self._dedup_ai.finished.connect(self._on_dedup_ai_done)
        start_task(self, self._dedup_ai)

    def _note_dedup(self, s: str) -> None:
        self.log.log(str(s)[:160])

    def _collect_ai_prediction(self, data):
        candidates = [group for group in self.groups
                      if (group.get("group_id") or group["num"]) == data.get("num")
                      or group["num"] == data.get("num")]
        if len(candidates) != 1:
            return
        group = candidates[0]
        valid = {item.id for item in group["items"]}
        keeps, deletes = set(data.get("keep_ids") or []), set(data.get("delete_ids") or [])
        if keeps and keeps <= valid and deletes <= valid and not (keeps & deletes):
            self._ai_predictions[group.get("group_id") or group["num"]] = dict(data)
            self.adopt_ai.setEnabled(True)
            self.log.log_info(group["num"] + "：" + str(data.get("reason", "")))

    def _apply_ai_predictions(self):
        if busy(self) or not self._ai_predictions:
            return
        details = "\n".join(
            num
            + " | 保留 "
            + ", ".join(row["keep_ids"])
            + " | 删除建议 "
            + ", ".join(row["delete_ids"])
            + " | "
            + row.get("reason", "")
            for num, row in self._ai_predictions.items()
        )
        if (
            QMessageBox.question(
                self,
                "确认采纳AI勾选建议",
                details + "\n\n只更新勾选，文件不会现在删除。确认？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return
        self.tree.blockSignals(True)
        try:
            for idx, group in enumerate(self.groups):
                prediction = self._ai_predictions.get(group.get("group_id") or group["num"])
                if prediction is None or group["all_cd"]:
                    continue
                top = self.tree.topLevelItem(idx)
                for child_idx in range(top.childCount()):
                    child = top.child(child_idx)
                    child.setCheckState(
                        0,
                        Qt.Checked
                        if child.data(0, ROLE_ITEM_ID) in prediction["delete_ids"]
                        else Qt.Unchecked,
                    )
                self._sync_group_check(top)
        finally:
            self.tree.blockSignals(False)
        self._selection_changed()

    def _on_dedup_ai_done(self, data: dict) -> None:
        self.btn_ai_dedup.setEnabled(True)
        if data.get("cancelled"):
            self.log.log_warning("AI 重复判定已取消。")
            return
        if data.get("error"):
            QMessageBox.warning(self, "AI 去重判定失败", data["error"])
            return
        self.log.log_info(f"AI 给出 {len(self._ai_predictions)} 组有效建议。采纳后仍须手动审阅归档清单。")

    def apply_theme(self) -> None:
        """主题切换后按当前主题重绘树（颜色取自 theme）。"""
        for row in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(row)
            for idx in range(group.childCount()):
                child = group.child(idx)
                role = "danger" if child.data(0, ROLE_IS_LOSER) else "success"
                child.setForeground(1, QColor(theme.color(role)))

    def shutdown(self) -> None:
        stop_page(self)

    def on_context_changed(self):
        self._protected_paths.clear()
        self.adopt_ai.setEnabled(False)
        self.summary.setText("分析范围已变化，请重新加载分组。")
        self.progress.setValue(0)
        self._ai_predictions = {}
        self._legacy_protection = {}
        self._item2id = {}
