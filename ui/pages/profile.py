"""喜好画像页 - 可视化你的口味：指标卡、无码偏好、Top 演员/类型/标签条形图，
年份/不喜欢表格；「为你推荐」一次展示 20 部高匹配未看作品（卡片流，双击打开文件）；
可导出 CSV。样式全部走 cssClass，随主题切换。"""

from __future__ import annotations

from ui.services import start_task, stop_page, events, state_context

import os
import subprocess
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QGridLayout,
    QLabel,
    QPushButton,
    QProgressBar,
    QFrame,
    QMessageBox,
    QComboBox,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QAbstractItemView,
    QFileDialog,
    QTextEdit,
    QScrollArea,
)

from config import DATA_DIR, ToolkitConfig
from ui import theme
from ui.widgets import LogPanel, HBarChart, make_number_item
from ui.table_tools import TableSearch
from ui.workflow import ActionBar, PageHeader
from ui.disclosure import Disclosure
from utils import profile as profile_mod
from ui.services import analysis_worker, finish_analysis, continue_analysis, send_library, invalidate_scores
from workers.scorer import AnalyzeWorker
from workers.ai import AIReportWorker, AITasteWorker
from utils.labels import LabelStore
from utils.state_context import score_fingerprint, clear_ai_state

_CAPTION = {"actor": "演员", "studio": "厂商", "genre": "类型", "tag": "标签"}


class ProfilePage(QWidget):
    """喜好画像页。"""

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._state_context = state_context(cfg)
        self.analyzer: AnalyzeWorker | None = None
        self.items: list = []
        self.profile: dict = {}
        self._rec_pool: list = []  # 推荐完整候选池（供「🎲 随机换一批」）
        self._ai_worker: AIReportWorker | None = None
        self._setup_ui()
        events.labels_changed.connect(self._on_labels_changed)

    def _setup_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(10)

        root.addWidget(PageHeader("喜好画像"))

        self.count_explanation = QLabel(
            "根据收藏、观看和人工反馈查看偏好与未看推荐。"
        )
        self.count_explanation.setToolTip(
            "只统计主视频，同一路径计一次。仅保留不计为喜欢。画像强度按收藏、看完和播放进度加权。"
        )
        self.count_explanation.setWordWrap(True)
        self.count_explanation.setProperty("cssClass", "text-muted")
        root.addWidget(self.count_explanation)

        self.btn_analyze = QPushButton("生成喜好画像")
        self.btn_analyze.setProperty("cssClass", "accent")
        self.btn_analyze.clicked.connect(self._start)
        self.btn_export = QPushButton("导出 CSV 报表")
        self.btn_export.setEnabled(False)
        self.btn_export.clicked.connect(self._export)
        self.btn_ai = QPushButton("AI 深度分析")
        self.btn_ai.setEnabled(False)
        self.btn_ai.clicked.connect(self._ai_report)
        self.btn_ai_taste = QPushButton("AI 参与分类")
        self.btn_ai_taste.setEnabled(False)
        self.btn_ai_taste.setToolTip(
            "让 AI 提炼喜欢/不喜欢的标签画像并写回评分规则，影响之后的分类（需在设置启用 AI）。"
        )
        self.btn_ai_taste.clicked.connect(self._ai_classify)
        self.btn_ai_clear = QPushButton("清除 AI 画像")
        self.btn_ai_clear.setEnabled(False)
        self.btn_ai_clear.setToolTip("清除 AI 提炼的标签画像，评分恢复为纯规则（回滚）。")
        self.btn_ai_clear.clicked.connect(self._ai_clear)
        self.progress = QProgressBar()
        self.progress.setValue(0)

        self.guide = self._panel("准备喜好样本")
        description = QLabel(
            "已有收藏或观看记录？选好库范围后，点击「生成喜好画像」。\n"
            "新媒体库还没有记录时，可先在「快速打标」中标记喜欢的作品。"
        )
        description.setWordWrap(True)
        self.guide.layout().addWidget(description)
        self.review_button = QPushButton("前往快速打标")
        self.review_button.clicked.connect(self._open_review)
        root.addWidget(self.guide)

        # 指标卡
        self.metric_row = QGridLayout()
        root.addLayout(self.metric_row)

        # 无码偏好大条
        self.unc_card = self._panel("无码偏好占比")
        self.unc_chart = HBarChart()
        self.unc_card.layout().insertWidget(1, self.unc_chart)
        overview = QScrollArea()
        overview.setWidgetResizable(True)
        overview.setFrameShape(QFrame.NoFrame)
        details = QWidget()
        mid = QVBoxLayout(details)
        mid.setContentsMargins(0, 4, 4, 0)
        self.actor_card = self._panel("常看演员")
        self.actor_chart = HBarChart()
        self.actor_card.layout().insertWidget(1, self.actor_chart)
        self.tag_card = self._panel("常见标签")
        self.tag_chart = HBarChart()
        self.tag_card.layout().insertWidget(1, self.tag_chart)
        overview.setWidget(details)

        # Tabs：类型/厂商条形 + 表格类
        from ui.glass import GlassTabWidget
        tabs = self.tabs = GlassTabWidget()
        summary = QWidget()
        panel = QVBoxLayout(summary)
        panel.setContentsMargins(0, 6, 0, 0)
        self.chart_choice = QComboBox()
        self.chart_choice.setAccessibleName("偏好图表")
        self.chart_choice.addItems(["全部偏好", "演员", "标签", "类型", "厂商", "无码占比"])
        panel.addWidget(self.chart_choice, 0, Qt.AlignLeft)
        panel.addWidget(overview, 1)
        tabs.addTab(summary, "偏好图表")
        tabs.setMinimumHeight(245)
        self.genre_panel = self._panel("常看类型")
        self.genre_chart = HBarChart()
        self.genre_panel.layout().insertWidget(1, self.genre_chart)
        self.studio_panel = self._panel("常看厂商")
        self.studio_chart = HBarChart()
        self.studio_panel.layout().insertWidget(1, self.studio_chart)
        charts = (self.actor_card, self.tag_card, self.genre_panel, self.studio_panel, self.unc_card)
        for chart in charts:
            mid.addWidget(chart)
        mid.addStretch()

        def choose_chart(index):
            for number, chart in enumerate(charts, 1):
                chart.setVisible(not index or index == number)
            overview.verticalScrollBar().setValue(0)

        self.chart_choice.currentIndexChanged.connect(choose_chart)
        self.tab_tags = self._make_table(
            ["标签", "画像强度", "收藏", "看过"],
            tooltips=[
                "该标签在你已看/收藏作品里出现的特征",
                "行为权重累计：收藏=2、看完=1、有进度=0.6、播放过=0.3（只算真正看过的）",
                "带此特征的收藏作品数",
                "带此特征的看完作品数",
            ],
        )
        self.tab_years = self._make_table(["年份", "喜欢作品数"])
        self.tab_neg = self._make_table(["不喜欢特征", "出现次数"])

        # 为你推荐 tab：一次展示 20 部高匹配未看（卡片流，可滚动，双击打开文件）+ 随机换一批
        self.rec_tab = QWidget()
        rt_lay = QVBoxLayout(self.rec_tab)
        rt_lay.setContentsMargins(0, 0, 0, 0)
        tool3 = QHBoxLayout()
        self.btn_rec_shuffle = QPushButton("随机换一批")
        self.btn_rec_shuffle.setToolTip(
            "从全部高匹配未看候选中按命中加权随机重抽 20 部，供探索（不重复覆盖同一批）。"
        )
        self.btn_rec_shuffle.clicked.connect(self._shuffle_recs)
        tool3.addWidget(self.btn_rec_shuffle)
        tool3.addStretch()
        rt_lay.addLayout(tool3)
        self.rec_scroll = QScrollArea()
        self.rec_scroll.setWidgetResizable(True)
        self.rec_scroll.setFrameShape(QFrame.NoFrame)
        recs_container = QWidget()
        self.recs_lay = QVBoxLayout(recs_container)
        self.recs_lay.setContentsMargins(4, 4, 4, 4)
        self.recs_lay.setSpacing(8)
        self.rec_scroll.setWidget(recs_container)
        rt_lay.addWidget(self.rec_scroll, 1)
        self.btn_rec_shuffle.setEnabled(False)

        for name, t in [
            ("标签明细", self.tab_tags),
            ("年份偏好", self.tab_years),
            ("不喜欢特征", self.tab_neg),
        ]:
            tabs.addTab(t, name)
        tabs.addTab(self.rec_tab, "未看推荐")
        self.ai_report = QTextEdit()
        self.ai_report.setReadOnly(True)
        tabs.addTab(self.ai_report, "AI 报告")
        tabs.setTabVisible(tabs.indexOf(self.ai_report), False)
        self.ai_report.textChanged.connect(
            lambda: tabs.setTabVisible(tabs.indexOf(self.ai_report), not self.ai_report.document().isEmpty())
        )
        tabs.setDocumentMode(True)
        self.table_search = TableSearch([self.tab_tags, self.tab_years, self.tab_neg])
        tabs.currentChanged.connect(self._update_search)
        root.addWidget(self.table_search)
        root.addWidget(tabs, 1)

        self.log = LogPanel()
        self.logs = Disclosure("分析日志", self.log)
        self.logs.hide()
        self.log.textChanged.connect(lambda: self.logs.setVisible(not self.log.document().isEmpty()))
        root.addWidget(self.logs)
        root.addStretch(0)
        self._action_footer = ActionBar(
            self.btn_analyze, secondary=(self.btn_export, self.review_button), progress=self.progress,
            more=(self.btn_ai, self.btn_ai_taste, None, self.btn_ai_clear),
        )
        root.addWidget(self._action_footer)

        self._empty()

    def showEvent(self, event):
        super().showEvent(event)
        self.review_button.setVisible(callable(getattr(self.window(), "goto_label", None)))

    def _open_review(self):
        if self.profile and callable(getattr(self.window(), "continue_library", None)):
            send_library(self, "快速打标")
        elif callable(getattr(self.window(), "goto_label", None)):
            self.window().goto_label("快速打标")

    def continue_from_library(self, payload):
        return continue_analysis(self, payload, self._on_done)

    def _update_search(self, *_):
        current = self.tabs.currentWidget()
        if current not in (self.tab_tags, self.tab_years, self.tab_neg):
            self.table_search.hide()
            return
        self.table_search.tables = [current]
        self.table_search.input.setPlaceholderText("搜索当前明细")
        self.table_search.apply()
        self.table_search.show()

    def _panel(self, title: str) -> QFrame:
        f = QFrame()
        f.setProperty("cssClass", "panel-card")
        lay = QVBoxLayout(f)
        lay.setContentsMargins(14, 12, 14, 12)
        t = QLabel(title)
        t.setProperty("cssClass", "panel-title")
        t.setWordWrap(True)
        lay.addWidget(t)
        return f

    def _make_table(self, headers: list, tooltips: list | None = None) -> QTableWidget:
        t = QTableWidget(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        if tooltips:
            for i, tip in enumerate(tooltips):
                it = t.horizontalHeaderItem(i)
                if it and tip:
                    it.setToolTip(tip)
        h = t.horizontalHeader()
        # 全 Interactive + 固定初始宽：拖任意列只改该列，不带动其它列（去掉 Stretch 联动）
        h.setSectionResizeMode(QHeaderView.Interactive)
        h.setSectionsMovable(True)
        h.setSortIndicatorShown(True)
        h.setDefaultSectionSize(120)
        h.setMinimumSectionSize(70)
        h.setStretchLastSection(False)
        if t.columnCount() > 1:
            t.setColumnWidth(1, 320)  # 数值列给足宽（可拖）
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSortingEnabled(True)
        return t

    # ── 分析 ──
    def _start(self) -> None:
        if self.analyzer and self.analyzer.isRunning():
            return
        self.btn_analyze.setEnabled(False)
        self.btn_export.setEnabled(False)
        self.progress.setValue(0)
        self.log.clear()
        self.analyzer = analysis_worker(
            self.cfg,
            LabelStore(DATA_DIR / "smart.db", context=state_context(self.cfg)).all(),
            exclude_keywords=self.cfg.exclude_path_keywords,
            th_keep=self.cfg.score_th_keep / 100,
            th_delete=self.cfg.score_th_delete / 100,
        )
        self.analyzer.log.connect(self.log.log)
        self.analyzer.progress.connect(self.progress.setValue)
        self.analyzer.finished.connect(self._on_done)
        if not start_task(self, self.analyzer):
            self.btn_analyze.setEnabled(True)
            self.btn_export.setEnabled(bool(self.profile))

    def _on_done(self, data: dict) -> None:
        self.btn_analyze.setEnabled(True)
        if not finish_analysis(self, data, "items", "results"):
            self.btn_export.setEnabled(bool(self.profile))
            return
        self.items = data["items"]
        from utils.labels import LabelStore

        labels = LabelStore(DATA_DIR / "smart.db", context=state_context(self.cfg)).all()
        self.profile = data.get("profile") or profile_mod.build_profile(
            self.items, labels, data["results"]
        )
        self._fingerprint = data.get("fingerprint") or score_fingerprint(
            self.items, labels, self.cfg
        )
        self._render_profile()
        self.btn_export.setEnabled(True)
        self.btn_ai.setEnabled(True)
        self.btn_ai_taste.setEnabled(True)
        self._refresh_ai_clear()
        self.log.log_success(
            f"画像已生成：正样本 {self.profile['n_pos']} 个唯一视频 · 覆盖演员 {self.profile['actors_covered']} 位"
        )

    # ── AI 参与分类 ──
    def _refresh_ai_clear(self) -> None:
        from utils.ai_profile import AIProfileStore
        from utils.ai_scoring import AIScoreStore

        self.btn_ai_clear.setEnabled(
            AIProfileStore(DATA_DIR / "smart.db", context=state_context(self.cfg)).has_saved()
            or AIScoreStore(DATA_DIR / "smart.db", context=state_context(self.cfg)).has_saved()
        )

    def _ai_classify(self) -> None:
        if not self._profile_fresh():
            return
        if not self.cfg.ai_enabled:
            QMessageBox.information(
                self,
                "未启用 AI",
                "请在「设置」→「本地 AI 二次校验」勾选启用并配置本地 LLM（如 Ollama）。\n"
                "未启用时可用纯规则分类。",
            )
            return
        if getattr(self, "_taste_worker", None) and self._taste_worker.isRunning():
            return
        self.btn_ai_taste.setEnabled(False)
        self.ai_report.setPlainText("正在让 AI 提炼喜欢/不喜欢标签画像…")
        self.tabs.setCurrentWidget(self.ai_report)
        self._taste_worker = AITasteWorker(
            self.profile,
            DATA_DIR / "smart.db",
            self.cfg.ai_base_url,
            self.cfg.ai_key,
            self.cfg.ai_model,
            context=state_context(self.cfg),
            fingerprint=score_fingerprint(
                self.items,
                LabelStore(DATA_DIR / "smart.db", context=state_context(self.cfg)).all(),
                self.cfg,
            ),
        )
        self._taste_worker.result.connect(self.ai_report.setPlainText)
        self._taste_worker.log.connect(self.log.log)
        self._taste_worker.finished.connect(self._on_ai_taste_done)
        if not start_task(self, self._taste_worker):
            self._on_ai_taste_done({"error": "任务未启动。"})

    def _on_ai_taste_done(self, data: dict) -> None:
        self.btn_ai_taste.setEnabled(True)
        if data.get("cancelled"):
            self.ai_report.setPlainText("偏好提炼已取消，旧画像保留。")
            return
        if data.get("error"):
            self.ai_report.setPlainText("偏好提炼失败：" + str(data["error"]))
            self.log.log_error(f"AI 参与分类失败: {data['error']}")
            return
        invalidate_scores()
        self._refresh_ai_clear()
        self.log.log_success(
            f"AI 画像已写入评分规则：喜欢 {data.get('liked', 0)} 项 / 不喜欢 {data.get('disliked', 0)} 项。"
            "重新「生成画像」或打标即生效。"
        )
        QMessageBox.information(
            self,
            "AI 已参与分类",
            "已写入评分规则（喜欢/不喜欢标签）。\n请点「🚀 生成我的喜好画像」或去「快速打标」触发一次重排，"
            "新的分类就会用上 AI 提炼的标签。可在「清除 AI 画像」回滚。",
        )

    def _ai_clear(self) -> None:
        clear_ai_state(DATA_DIR / "smart.db", context=state_context(self.cfg))
        events.labels_changed.emit()
        self.btn_ai_clear.setEnabled(False)
        self.log.log_warning("已清除 AI 画像，评分规则恢复为纯规则。")
        QMessageBox.information(self, "已清除", "AI 画像已清除，评分规则恢复为纯规则。")

    # ── AI 深度报告 ──
    def _ai_report(self) -> None:
        if not self._profile_fresh():
            return
        if not self.cfg.ai_enabled:
            QMessageBox.information(
                self,
                "未启用 AI",
                "请在「设置」→「本地 AI 二次校验」勾选启用并配置本地 LLM（如 Ollama）。\n"
                "未启用 AI 时，规则结果照常可用。",
            )
            return
        self.btn_ai.setEnabled(False)
        self.ai_report.setPlainText("正在请求本地 LLM 分析画像…")
        self.tabs.setCurrentWidget(self.ai_report)
        self._ai_worker = AIReportWorker(
            self.profile, self.cfg.ai_base_url, self.cfg.ai_key, self.cfg.ai_model
        )
        self._ai_worker.result.connect(self.ai_report.setPlainText)
        self._ai_worker.log.connect(self.log.log)
        self._ai_worker.finished.connect(self._on_ai_report_done)
        if not start_task(self, self._ai_worker):
            self._on_ai_report_done({"error": "任务未启动。"})

    def _on_ai_report_done(self, data):
        self.btn_ai.setEnabled(True)
        if data.get("cancelled"):
            self.ai_report.setPlainText("报告生成已取消。")
        elif data.get("error"):
            self.ai_report.setPlainText("报告生成失败：" + str(data["error"]))

    # ── 渲染 ──
    def _clear_metric_row(self) -> None:
        while self.metric_row.count():
            it = self.metric_row.takeAt(0)
            if it.widget():
                it.widget().hide()
                it.widget().deleteLater()

    def _empty(self) -> None:
        self.review_button.setText("前往快速打标")
        self.btn_analyze.setText("生成喜好画像")
        self.guide.show()
        self._clear_metric_row()
        self.unc_chart.clear()
        self.actor_chart.clear()
        self.tag_chart.clear()
        self.studio_chart.clear()
        self.genre_chart.clear()
        for t in (self.tab_tags, self.tab_years, self.tab_neg):
            t.setRowCount(0)
        while self.recs_lay.count():
            it = self.recs_lay.takeAt(0)
            if it.widget():
                it.widget().hide()
                it.widget().deleteLater()
        self._rec_pool = []
        self.btn_rec_shuffle.setEnabled(False)
        self.tabs.setCurrentIndex(0)
        self.tabs.hide()
        self.table_search.hide()
        self.progress.setValue(0)

    def _render_profile(self) -> None:
        self.review_button.setText("使用结果打标")
        self.btn_analyze.setText("重新分析")
        p = self.profile
        self.guide.setVisible(not bool(p["n_pos"]))
        self.tabs.show()
        self._update_search()
        files = p.get("physical_videos", p.get("total", 0))
        entries = p.get("library_entries", files)
        self.count_explanation.setText(
            f"库条目 {entries} · 唯一视频路径 {files} · 喜好正样本 {p['n_pos']}"
            + ("。当前没有可用样本，可先在快速打标中标记喜欢。" if not p["n_pos"] else "")
        )
        self._rec_pool = p.get("rec_candidates") or []
        self.btn_rec_shuffle.setEnabled(len(self._rec_pool) > 1)
        self._clear_metric_row()
        for index, (label, val) in enumerate(
            [
                ("喜好正样本", p["n_pos"]),
                ("收藏", p["n_fav"]),
                ("看完", p["n_played"]),
                ("覆盖演员", p["actors_covered"]),
                ("覆盖厂商", p["studios_covered"]),
                ("无码偏好", f"{p['unc_ratio']:.0%}"),
            ]
        ):
            card = QFrame()
            card.setProperty("cssClass", "metric-card")
            lay = QVBoxLayout(card)
            lay.setContentsMargins(12, 10, 12, 10)
            v = QLabel(str(val))
            v.setProperty("cssClass", "metric-value")
            v.setAlignment(Qt.AlignCenter)
            t = QLabel(label)
            t.setProperty("cssClass", "metric-label")
            t.setAlignment(Qt.AlignCenter)
            lay.addWidget(v)
            lay.addWidget(t)
            self.metric_row.addWidget(card, 0, index)

        # 无码偏好（按 100% 归一）
        self.unc_chart.clear()
        self.unc_chart.add(
            "无码", p["unc_ratio"] * 100, 100, f"无码 {p['n_unc']} / {p['n_pos']} 部"
        )

        def fill_chart(chart, rows):
            chart.clear()
            maxw = max((r["weight"] for r in rows), default=0)
            for r in rows[:14]:
                chart.add(
                    r["name"],
                    r["weight"],
                    maxw,
                    f"强度{r['weight']:.0f} · 收{r['fav']} 看{r['played']}",
                )

        fill_chart(self.actor_chart, p["top_actors"])
        fill_chart(self.tag_chart, p["top_tags"])
        fill_chart(self.studio_chart, p["top_studios"])
        fill_chart(self.genre_chart, p["top_genres"])

        def fill_table(table, header_n, rows):
            # 必须先关排序再填充：排序开启时逐行 setItem 会因首列排序而移行，导致单元格错位/空白
            table.setSortingEnabled(False)
            table.setRowCount(0)
            for row in rows:
                r = table.rowCount()
                table.insertRow(r)
                for c in range(header_n):
                    raw = row[c] if c < len(row) else ""
                    v = str(raw)
                    try:
                        item = make_number_item(v, float(raw))
                    except (ValueError, TypeError):
                        item = QTableWidgetItem(v if v else "—")
                    table.setItem(r, c, item)
            table.setSortingEnabled(True)
            self.table_search.apply()

        fill_table(
            self.tab_tags,
            4,
            [[a["name"], f"{a['weight']:.0f}", a["fav"], a["played"]] for a in p["top_tags"]]
            or [["（库中缺标签数据，已用类型/演员参与判断）", "", "", ""]],
        )
        fill_table(self.tab_years, 2, [[y, n] for y, n in p["year_pref"]])
        fill_table(self.tab_neg, 2, p["neg_features"] or [["（暂无明显内容类不喜欢特征）", ""]])
        self._fill_rec_cards()

    # ── 为你推荐 20 卡流 ──
    def _render_rec_cards(self, rows: list) -> None:
        self._rec_current = list(rows)
        while self.recs_lay.count():
            it = self.recs_lay.takeAt(0)
            if it.widget():
                it.widget().hide()
                it.widget().deleteLater()
        if not rows:
            lbl = QLabel("暂无符合当前喜好画像的未看作品。")
            lbl.setProperty("cssClass", "text-muted")
            self.recs_lay.addWidget(lbl)
            return
        for r in rows:
            self.recs_lay.addWidget(self._rec_card(r))
        self.recs_lay.addStretch()

    def _fill_rec_cards(self) -> None:
        self._render_rec_cards((self.profile or {}).get("recs") or [])

    def _shuffle_recs(self) -> None:
        import random

        pool = getattr(self, "_rec_pool", []) or []
        if len(pool) < 2:
            return
        wts = [max(float(r.get("hit") or 0), 0.02) for r in pool]
        chosen, seen = [], set()
        for _ in range(600):
            if len(chosen) >= 20:
                break
            r = random.choices(pool, weights=wts, k=1)[0]
            if r["num"] not in seen:
                seen.add(r["num"])
                chosen.append(dict(r, hit=f"{float(r['hit']):.0%}"))
        self._render_rec_cards(chosen)

    def _rec_card(self, r):
        card = QFrame()
        card.setProperty("cssClass", "panel-card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(4)
        top = QHBoxLayout()
        name = QLabel(str(r["name"] or r["num"]))
        name.setStyleSheet("font-size:14px; font-weight:bold;")
        name.setWordWrap(True)
        hit = QLabel(f"命中度 {r['hit']}")
        hit.setStyleSheet(f"font-size:13px; font-weight:bold; color:{theme.color('accent')};")
        top.addWidget(name, 1)
        top.addWidget(hit)
        lay.addLayout(top)
        meta = QLabel(f"番号: {r['num'] or '—'}　|　{r['reason'] or '—'}")
        meta.setWordWrap(True)
        lay.addWidget(meta)
        info = QLabel(
            f"演员: {'、'.join(r['actors']) or '—'}　|　厂商: {'、'.join(r['studios']) or '—'}"
            f"　|　类型: {'、'.join(r.get('genres') or []) or '—'}"
        )
        info.setWordWrap(True)
        lay.addWidget(info)
        path = r.get("path")
        card.setToolTip("双击打开文件所在位置" if path else "无文件路径")
        if path:

            def _open(ev, p=path):
                if ev.button() == Qt.LeftButton and os.path.exists(p):
                    subprocess.Popen(f'explorer /select,"{os.path.normpath(p)}"')

            card.mouseDoubleClickEvent = _open
        return card

    def apply_theme(self) -> None:
        if self.profile:
            current = list(getattr(self, "_rec_current", []))
            self._render_profile()
            self._render_rec_cards(current)

    # ── 导出 ──
    def _export(self) -> None:
        if not self.profile:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出喜好画像报表", "喜好画像报表.csv", "CSV (*.csv)"
        )
        if not path:
            return
        try:
            Path(path).write_text(profile_mod.profile_to_csv(self.profile), encoding="utf-8-sig")
            self.log.log_success(f"已导出: {path}")
        except OSError as e:
            QMessageBox.warning(self, "导出失败", str(e))

    def shutdown(self) -> None:
        stop_page(self)

    def on_context_changed(self):
        self.profile = {}
        self._fingerprint = ""
        self.ai_report.clear()
        self.table_search.input.clear()
        if hasattr(self, "count_explanation"):
            self.count_explanation.setText("分析范围已变化，请重新生成当前范围的画像。")
        self._empty()
        self.btn_ai.setEnabled(False)
        self.btn_ai_taste.setEnabled(False)
        self.btn_export.setEnabled(False)
        self._refresh_ai_clear()

    def _on_labels_changed(self):
        if self.profile:
            self.profile = {}
            self._fingerprint = ""
            self.count_explanation.setText("人工反馈已更新，请重新生成喜好画像。")
            self._empty()
            self.ai_report.clear()
            self.btn_ai.setEnabled(False)
            self.btn_ai_taste.setEnabled(False)
            self.btn_export.setEnabled(False)
            self.log.log_warning("人工反馈已变化，画像已过期，请重新生成。")
        self._refresh_ai_clear()

    def _profile_fresh(self):
        if not self.profile:
            return False
        labels = LabelStore(DATA_DIR / "smart.db", context=state_context(self.cfg)).all()
        if getattr(self, "_fingerprint", "") != score_fingerprint(self.items, labels, self.cfg):
            self._on_labels_changed()
            return False
        return True
