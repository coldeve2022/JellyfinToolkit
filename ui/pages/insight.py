"""库概览仪表盘 - 可筛选/排序的分布表格 + 占比条形图 + 指标卡。
样式走 cssClass，随主题切换。"""

from __future__ import annotations

from ui.services import start_task, stop_page, after_stopped, CallWorker, state_context, busy

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QProgressBar,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QScrollArea,
    QFrame,
    QComboBox,
)

from config import ToolkitConfig
from ui.widgets import (
    LogPanel,
    TableBarDelegate,
    make_number_item,
    DonutChart,
    VBarChart,
)
from workers.ingest import IngestWorker
from ui.table_tools import TableSearch
from ui.services import finish_analysis, _snapshot_key, invalidate_snapshots, send_library
from ui.glass import GlassTabWidget
from ui.workflow import ActionBar, PageHeader

BUCKET_LABEL = {
    "jav": "常规番号 JAV",
    "uncensored": "无码 / FC2 / PPV",
    "hentai": "里番 / H动画",
    "trailer": "预告",
    "other": "其它(无番号/未知)",
}

_FILTERS = ["全部", "分类桶", "年份", "Top 厂商", "Top 演员", "收藏偏好演员", "待预测池", "重复"]


class InsightPage(QWidget):
    """库概览页面。"""

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._state_context = state_context(cfg)
        self._worker: IngestWorker | None = None
        self._summary: dict | None = None
        self._all_rows: list = []  # (维度, 名称, 数量, max)
        self._setup_ui()

    def _setup_ui(self) -> None:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; }")
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(16, 12, 16, 10)
        layout.setSpacing(8)

        layout.addWidget(PageHeader("库概览"))

        self.count_explanation = QLabel(
            "只读扫描所选范围，不会修改媒体库。"
        )
        self.count_explanation.setToolTip(
            "同一文件的多条记录只计一个路径。分卷和不同版本可属于同一作品。"
            "收藏、观看和下方分布按主视频条目统计，不含预告、主题视频等附属内容。"
        )
        self.count_explanation.setWordWrap(True)
        self.count_explanation.setProperty("cssClass", "text-muted")
        layout.addWidget(self.count_explanation)

        self.db_label = QLabel(self._source_text())
        self.db_label.setProperty("cssClass", "path-display")
        self.db_label.setWordWrap(True)
        self.source_layout = QVBoxLayout()
        self.source_layout.addWidget(self.db_label)
        layout.addLayout(self.source_layout)
        self.btn_scan = QPushButton("扫描库")
        self.btn_scan.setProperty("cssClass", "accent")
        self.btn_scan.clicked.connect(self._start_scan)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop_scan)
        self.progress = QProgressBar()
        self.progress.setValue(0)

        self.guide = QFrame()
        self.guide.setProperty("cssClass", "panel-card")
        guide = QVBoxLayout(self.guide)
        guide.setContentsMargins(18, 16, 18, 16)
        heading = QLabel("首次扫描")
        heading.setProperty("cssClass", "panel-title")
        guide.addWidget(heading)
        steps = QLabel(
            "1　确认上方的数据来源与观看账号，按需调整媒体库范围。\n"
            "2　点击「扫描库」，查看收藏、观看、发行年份和重复版本。"
        )
        steps.setWordWrap(True)
        guide.addWidget(steps)
        self.connection_button = QPushButton("检查连接与账号")
        self.connection_button.clicked.connect(lambda: self.window().open_settings_section("连接"))
        guide.addWidget(self.connection_button, 0, Qt.AlignLeft)
        layout.addWidget(self.guide)

        self.metric_row = QHBoxLayout()
        layout.addLayout(self.metric_row)

        self.tabs = GlassTabWidget()
        self.tabs.setMinimumHeight(228)
        chart_group = self.chart_group = QWidget()
        cg = QHBoxLayout(chart_group)
        cg.setContentsMargins(12, 6, 12, 6)
        cg.setSpacing(20)
        # 左：分类桶环形图
        donut_box = QVBoxLayout()
        donut_t = QLabel("分类桶占比")
        donut_t.setProperty("cssClass", "text-muted")
        donut_box.addWidget(donut_t)
        self.donut = DonutChart(center_text="待预测池\n0")
        self.donut.setMinimumHeight(156)
        donut_box.addWidget(self.donut, 1)
        cg.addLayout(donut_box, 1)
        # 右：年份趋势柱状图
        bar_box = QVBoxLayout()
        bar_t = QLabel("发行年份 · 最近 14 个有记录的年份")
        bar_t.setProperty("cssClass", "text-muted")
        bar_box.addWidget(bar_t)
        self.year_bar = VBarChart(max_bars=14)
        self.year_bar.setMinimumHeight(156)
        bar_box.addWidget(self.year_bar, 1)
        cg.addLayout(bar_box, 2)
        self.tabs.addTab(chart_group, "分类统计")

        dist_group = self.distribution_group = QWidget()
        dg = QVBoxLayout(dist_group)
        dg.setContentsMargins(0, 6, 0, 0)
        filt_row = QHBoxLayout()
        self.filter_combo = QComboBox()
        self.filter_combo.setAccessibleName("筛选维度")
        self.filter_combo.addItems(_FILTERS)
        self.filter_combo.currentTextChanged.connect(self._apply_filter)
        filt_row.addWidget(self.filter_combo)
        dg.addLayout(filt_row)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["维度", "名称", "数量", "占比"])
        # 全 Interactive + 固定初始宽：拖任意列只改该列（去掉 Stretch 联动）
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.Interactive)
        h.setSectionsMovable(True)
        h.setSectionResizeMode(1, QHeaderView.Interactive)
        h.setDefaultSectionSize(120)
        h.setMinimumSectionSize(70)
        h.setStretchLastSection(False)
        self.table.setColumnWidth(1, 230)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(self.table.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(self.table.SelectionBehavior.SelectRows)
        self.table.setSortingEnabled(True)
        self.table_search = TableSearch([self.table])
        self.table_search.input.setPlaceholderText("搜索维度、名称或年份")
        filt_row.addWidget(self.table_search, 1)
        self.table.setItemDelegateForColumn(3, TableBarDelegate(self.table))
        dg.addWidget(self.table)
        self.tabs.addTab(dist_group, "分布明细")

        self.log = LogPanel()
        log_tab = QWidget()
        self.log_layout = QVBoxLayout(log_tab)
        self.log_layout.setContentsMargins(0, 6, 0, 0)
        self.log_layout.addWidget(self.log)
        self.tabs.addTab(log_tab, "来源与日志")
        self.log.textChanged.connect(self._update_log)
        layout.addWidget(self.tabs, 1)

        layout.addStretch(0)
        scroll.setWidget(content)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(scroll)
        self.btn_profile = QPushButton("生成喜好画像")
        self.btn_profile.clicked.connect(lambda: send_library(self, "喜好画像"))
        self.btn_duplicates = QPushButton("核对重复版本")
        self.btn_duplicates.clicked.connect(lambda: send_library(self, "重复处理"))
        self._action_footer = ActionBar(
            self.btn_scan, secondary=(self.btn_duplicates, self.btn_profile),
            running=(self.btn_stop,), progress=self.progress
        )
        root.addWidget(self._action_footer)

        self._render_empty()

    def _update_log(self):
        has_log = not self.log.document().isEmpty()
        self.tabs.setTabVisible(2, has_log or self.tabs.isTabVisible(0))
        self.tabs.setVisible(has_log or self.tabs.isTabVisible(0))

    def showEvent(self, event):
        super().showEvent(event)
        self.connection_button.setVisible(callable(getattr(self.window(), "open_settings_section", None)))

    # ── 扫描 ──
    def _source_text(self) -> str:
        """当前生效的数据来源（库文件 / 服务器 API）；没配好时说明原因而不是留空。"""
        from utils import library_source

        return "数据来源：" + library_source.describe(self.cfg)

    def _start_scan(self) -> None:
        if busy(self):
            return
        if self._worker and self._worker.isRunning():
            return
        invalidate_snapshots()
        self.btn_profile.hide()
        self.btn_duplicates.hide()
        self.db_label.setText(self._source_text())
        self.btn_scan.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.progress.setValue(0)
        self.log.clear()
        self._worker = IngestWorker(self.cfg, exclude_keywords=self.cfg.exclude_path_keywords)
        self._worker.log.connect(self.log.log)
        self._worker.progress.connect(self.progress.setValue)
        self._worker.finished.connect(self._on_done)
        if not start_task(self, self._worker):
            self.btn_scan.setEnabled(True)
            self.btn_stop.setEnabled(False)

    def _stop_scan(self) -> None:
        if busy(self):
            stop_page(self)
            self.btn_stop.setEnabled(False)
            self.log.log_warning("正在停止...")

    def _on_done(self, result: dict) -> None:
        self.btn_scan.setEnabled(True)
        self.btn_stop.setEnabled(False)
        if not finish_analysis(self, result, "summary", "items"):
            return
        self.items = result.get("items", [])
        from utils.library_source import capabilities, CollectionCancelled

        import copy

        cfg, items = copy.deepcopy(self.cfg), list(self.items)
        request_key = _snapshot_key(cfg)

        def check(cancel):
            try:
                return capabilities(cfg, items, should_stop=cancel)
            except CollectionCancelled:
                if not cancel():
                    raise
                return None

        def show_capabilities(caps):
            if request_key != _snapshot_key(self.cfg) or not caps:
                return
            self.db_label.setText(
                self._source_text()
                + f"\n本地可访问 {caps['local_items']} / {caps['items']} 项，"
                  f"远程仅元数据 {caps['remote_items']} 项。"
                + (" 请在设置中配置路径映射后进行文件处理。" if caps["remote_items"]
                   else " 可进行本地文件处理。")
            )

        def check_capabilities():
            if request_key != _snapshot_key(self.cfg):
                return
            self._capability_worker = CallWorker(check)
            self._capability_worker.result.connect(show_capabilities)
            self._capability_worker.error.connect(self.log.log_error)
            self._capability_worker.finished.connect(self._capabilities_done)
            self.btn_stop.setEnabled(
                start_task(self, self._capability_worker, "检查本地文件可访问能力")
            )

        after_stopped(self, check_capabilities)
        self._summary = result["summary"]
        self._render_summary(result["summary"])
        self.log.log_success(
            f"✅ 统计完成：{result['summary']['total']} 条主视频记录 | "
            f"收藏 {result['summary']['favorite']} | 看过 {result['summary']['played']}"
        )

    def _capabilities_done(self):
        self.btn_stop.setEnabled(False)

    # ── 指标卡 ──
    def _clear_metrics(self) -> None:
        while self.metric_row.count():
            it = self.metric_row.takeAt(0)
            if it.widget():
                it.widget().deleteLater()

    def _metric_card(self, label: str, value: str) -> None:
        card = QFrame()
        card.setProperty("cssClass", "metric-card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        v = QLabel(value)
        v.setProperty("cssClass", "metric-value")
        v.setAlignment(Qt.AlignCenter)
        t = QLabel(label)
        t.setProperty("cssClass", "metric-label")
        t.setAlignment(Qt.AlignCenter)
        lay.addWidget(v)
        lay.addWidget(t)
        self.metric_row.addWidget(card, 1)

    def _render_empty(self) -> None:
        self.btn_profile.hide()
        self.btn_duplicates.hide()
        self.btn_scan.setText("扫描库")
        self.source_layout.addWidget(self.db_label)
        self.guide.show()
        self._clear_metrics()
        self.filter_combo.setCurrentIndex(0)
        self._all_rows = []
        self.table.setRowCount(0)
        self.donut.set_data([])
        self.year_bar.set_data([])
        self.tabs.setTabVisible(0, False)
        self.tabs.setTabVisible(1, False)
        self._update_log()

    def _render_summary(self, s: dict) -> None:
        routed = callable(getattr(self.window(), "continue_library", None))
        self.btn_profile.setVisible(routed and bool(s.get("total")))
        self.btn_duplicates.setVisible(routed and bool(s.get("dup_groups")))
        self.btn_scan.setText("重新扫描")
        self.guide.setVisible(not bool(s.get("total")))
        if s.get("total"):
            self.log_layout.insertWidget(0, self.db_label)
        else:
            self.source_layout.addWidget(self.db_label)
        self._clear_metrics()
        self.tabs.setTabVisible(0, bool(s.get("total")))
        self.tabs.setTabVisible(1, bool(s.get("total")))
        if s.get("total"):
            self.tabs.setCurrentIndex(0)
        self._update_log()
        entries = s.get("entry_count", s["total"])
        files = s.get("file_count", entries)
        works = s.get("work_count", files)
        filtered = s.get("filtered_out", 0)
        outside = s.get("collection_stats", {}).get("excluded_scope", 0)
        self.count_explanation.setText(
            f"库条目 {entries} · 唯一视频路径 {files} · 作品分组 {works}"
            f" · 分析范围外 {outside} · 已排除附属等条目 {max(0, filtered - outside)}"
            + ("。当前范围没有主视频，请检查库范围或排除规则。" if not entries else "")
        )
        for label, val in [
            ("主视频条目", entries),
            ("收藏", s["favorite"]),
            ("看过", s["played"]),
            ("播放过", s["ever_play"]),
            ("未看(待预测)", s["unwatched"]),
            ("重复组", s["dup_groups"]),
        ]:
            self._metric_card(label, str(val))

        # ── 图表数据 ──
        bucket_seg = [
            ("JAV", s["by_bucket"].get("jav", 0), "accent"),
            ("无码", s["by_bucket"].get("uncensored", 0), "success"),
            ("里番", s["by_bucket"].get("hentai", 0), "warning"),
            ("预告", s["by_bucket"].get("trailer", 0), "danger"),
            ("其它", s["by_bucket"].get("other", 0), "accent_hover"),
        ]
        self.donut.set_data(bucket_seg)
        self.donut.set_center(f"待预测池\n{s['unwatched']}")
        yr = [(str(y), n, "accent") for y, n in s["years"] if y > 0]
        self.year_bar.set_data(yr)

        rows: list = []
        rows.append(("待预测池", "未看作品(从未播放)", s["unwatched"]))
        rows.append(("待预测池", "未看且较老(≤2022)", s["unwatched_old"]))
        for key, label in [
            ("jav", BUCKET_LABEL["jav"]),
            ("uncensored", BUCKET_LABEL["uncensored"]),
            ("hentai", BUCKET_LABEL["hentai"]),
            ("trailer", BUCKET_LABEL["trailer"]),
            ("other", BUCKET_LABEL["other"]),
        ]:
            rows.append(("分类桶", label, s["by_bucket"].get(key, 0)))
        rows.append(("重复", "重复组(同番号≥2)", s["dup_groups"]))
        rows.append(("重复", "涉及路径数", s["dup_paths"]))
        rows.append(("重复", "其中 CD 分卷组(保留)", s["dup_cd_groups"]))
        rows.append(("重复", "疑似真重复组(可删差)", s["dup_true"]))
        for name, n in s["top_studios"]:
            rows.append(("Top 厂商", name, n))
        for name, n in s["top_actors"]:
            rows.append(("Top 演员", name, n))
        for name, n in s["top_fav_actors"]:
            rows.append(("收藏偏好演员", name, n))
        for y, n in s["years"]:
            if y <= 0:
                continue
            rows.append(("年份", str(y), n))
        self._all_rows = rows
        self._apply_filter()

    def _apply_filter(self, _=None) -> None:
        f = self.filter_combo.currentText()
        header = self.table.horizontalHeader()
        column, order = header.sortIndicatorSection(), header.sortIndicatorOrder()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        maxn = (
            (self._summary or {}).get("total")
            or sum(n for cat, _, n in self._all_rows if cat == "分类桶")
            or 1
        )
        for cat, name, n in self._all_rows:
            if f != "全部" and cat != f:
                continue
            r = self.table.rowCount()
            self.table.insertRow(r)
            ci = QTableWidgetItem(cat)
            t1 = QTableWidgetItem(str(name))
            ni = make_number_item(str(n), n)
            pct = int(n / maxn * 100) if maxn else 0
            pi = make_number_item(f"{pct}%", pct)
            t1.setData(Qt.UserRole, name)
            for col, it in ((0, ci), (1, t1), (2, ni), (3, pi)):
                self.table.setItem(r, col, it)
        self.table.setSortingEnabled(True)
        if column >= 0:
            self.table.sortItems(column, order)
        self.table_search.apply()

    def shutdown(self) -> None:
        stop_page(self)

    def on_context_changed(self):
        self._summary = None
        self._render_empty()
        self.count_explanation.setText("分析范围已变化，请重新扫描；旧统计不用于当前范围。")
        self.progress.setValue(0)
        self.table_search.input.clear()
