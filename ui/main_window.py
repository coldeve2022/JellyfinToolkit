"""主窗口 — 侧边栏导航 + 堆叠页面路由 + 主题管理。"""

from __future__ import annotations

from dataclasses import asdict
import sys

from PySide6.QtWidgets import (
    QScrollArea,
    QMainWindow,
    QMessageBox,
    QWidget,
    QHBoxLayout,
    QVBoxLayout,
    QPushButton,
    QLabel,
    QFrame,
    QToolButton,
    QSizePolicy,
)
from PySide6.QtCore import Qt, QEvent, QFileInfo, QTimer, QEasingCurve, QVariantAnimation
from ui.services import (
    events,
    TaskManager,
    page_workers,
    stop_page,
    refresh_configuration,
    state_context,
    busy,
)
from ui.layout import dock_actions, wrap_descriptions

from config import ToolkitConfig
from ui import theme
from ui.styles import build_stylesheet, SIDEBAR_WIDTH
from PySide6.QtGui import QColor, QKeySequence, QPalette, QShortcut
from ui.navigation import NavigationRail, NavigationSearch, PageStack, RailToggle, SidebarButton
from ui.glass import ButtonFeedback, Workspace, animate_value, settle_feedback
from ui.routes import GROUPS, LOCAL_QUEUES, NAV_ITEMS, NAV_LABELS, PINNED, matches
from ui.routes import SCOPE_BOUND_PAGES as _SCOPE_BOUND_PAGES
from utils.task_progress import preferred_active, task_summary
from version import APP_NAME_CN, __version__, window_title


class MainWindow(QMainWindow):
    """Jellyfin Toolkit 主窗口。"""

    NAV_ITEMS = NAV_ITEMS

    def __init__(self, cfg: ToolkitConfig | None = None):
        super().__init__()
        self.cfg = cfg if cfg is not None else ToolkitConfig.load()

        # 应用配置中的主题
        theme.set_current(self.cfg.theme)

        self.setWindowTitle(window_title())
        self.resize(1180, 760)
        self.setMinimumSize(900, 600)

        self.setProperty("reduceMotion", self.cfg.reduce_motion)
        self._page_factories = {}
        self._back_stack = []
        self._setup_ui()
        if self.cfg.load_error:
            self.config_notice = QPushButton("配置只读 · 查看原因", self)
            self.config_notice.setToolTip(self.cfg.load_error)
            self.config_notice.clicked.connect(
                lambda: QMessageBox.warning(self, "正在使用临时设置", self.cfg.load_error)
            )
            self.statusBar().addPermanentWidget(self.config_notice)
        self.tool_notice = QPushButton(self)
        self.tool_notice.setObjectName("tool-notice")
        self.tool_notice.clicked.connect(self.open_media_settings)
        self.statusBar().addPermanentWidget(self.tool_notice)
        self._refresh_tool_notice()
        self.data_profile_button = QPushButton('资料库')
        self.data_profile_button.setObjectName('data-profile-button')
        from config import BASE_DIR
        self.data_profile_button.setToolTip('当前数据位置：' + str(BASE_DIR))
        self.data_profile_button.clicked.connect(self._show_data_profile)
        self.statusBar().addPermanentWidget(self.data_profile_button)
        self._activity = QLabel()
        self._activity.setTextFormat(Qt.PlainText)
        self._activity.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._activity.setProperty("cssClass", "muted-label")
        self.statusBar().addWidget(self._activity, 1)
        self._last_config_values = asdict(self.cfg)
        self._last_config_context = state_context(self.cfg)
        self.apply_stylesheet()

        self._nav_buttons[0].set_active(True)
        self.stack.setCurrentIndex(0)
        events.config_changed.connect(self._config_changed)
        TaskManager.instance().changed.connect(self._task_summary)

    def _refresh_tool_notice(self):
        """工具缺失只限制对应功能，不阻塞其它页面或冒充能力检测通过。"""
        from utils.tools import resolve_tool

        self.ffmpeg_path = resolve_tool("ffmpeg")
        probe = resolve_tool("ffprobe")
        missing = [name for name, path in (("FFmpeg", self.ffmpeg_path), ("ffprobe", probe))
                   if not path or not QFileInfo(path).isExecutable()]
        if missing:
            self.tool_notice.setText("配置 " + " / ".join(missing))
            self.tool_notice.setToolTip("未找到可执行文件，部分视频分析、修复和合并功能受限。点击进入设置。")
        self.tool_notice.setVisible(bool(missing))

    # ── 主题管理 ──
    def _show_data_profile(self):
        from ui.data_profiles import show_profile_manager
        show_profile_manager(self)

    def apply_theme(self, theme_name: str | None = None) -> None:
        """切换主题并立即生效。

        Args:
            theme_name: 主题名（dark/light）；None 使用当前主题
        """
        if theme_name:
            theme.set_current(theme_name)
        self.apply_stylesheet()
        # 通知各页面刷新自绘/内联样式的动态色（无此方法的页面自动跳过）
        for page in self._pages:
            apply_theme = getattr(page, "apply_theme", None)
            if callable(apply_theme):
                apply_theme()
        for button in self._nav_buttons:
            button.update()

    def apply_stylesheet(self) -> None:
        # Native selection, checkbox, disabled and placeholder colours follow the theme too.
        palette = self.palette()
        for role, token in (
            (QPalette.Window, "bg_dark"), (QPalette.WindowText, "text_primary"),
            (QPalette.Base, "bg_input"), (QPalette.Text, "text_primary"),
            (QPalette.ButtonText, "text_primary"), (QPalette.Button, "bg_card"),
            (QPalette.Highlight, "accent_dark"), (QPalette.PlaceholderText, "text_muted"),
        ):
            palette.setColor(role, QColor(theme.color(token)))
        palette.setColor(QPalette.HighlightedText, QColor(Qt.white))
        self.setPalette(palette)
        self.setStyleSheet(build_stylesheet())

    def _setup_ui(self) -> None:
        central = Workspace()
        central.setObjectName("workspace")
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(10, 10, 10, 8)
        root.setSpacing(10)
        sidebar = self.sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(SIDEBAR_WIDTH)
        rail = QVBoxLayout(sidebar)
        rail.setContentsMargins(8, 10, 8, 8)
        rail.setSpacing(4)

        brand = QHBoxLayout()
        brand.setContentsMargins(4, 4, 4, 6)
        self.rail_toggle = RailToggle()
        brand.addWidget(self.rail_toggle, 0, Qt.AlignLeft)
        self.rail_toggle.toggled.connect(self._toggle_rail)
        self._rail_width = QVariantAnimation(self)
        self._rail_width.setEasingCurve(QEasingCurve.OutCubic)
        self._rail_width.valueChanged.connect(sidebar.setFixedWidth)
        self._rail_width.finished.connect(self._settle_rail)
        QShortcut(QKeySequence("Ctrl+B"), self, self.rail_toggle.click)
        self._brand = QWidget()
        name = QVBoxLayout(self._brand)
        name.setContentsMargins(4, 0, 0, 0)
        name.setSpacing(0)
        logo = QLabel(APP_NAME_CN)
        logo.setObjectName("logo")
        name.addWidget(logo)
        ver = QLabel(f"v{__version__}")
        ver.setObjectName("version-label")
        name.addWidget(ver)
        brand.addWidget(self._brand, 1)
        self._brand.setMinimumWidth(0)
        self._brand.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        rail.addLayout(brand)

        self.nav_search = NavigationSearch()
        self.nav_search.setObjectName("nav-search")
        self.nav_search.setAccessibleName("搜索功能")
        self.nav_search.setPlaceholderText("搜索功能    Ctrl+K")
        self.nav_search.setClearButtonEnabled(True)
        self.back_button = QToolButton()
        self.back_button.setObjectName("back-button")
        self.back_button.setArrowType(Qt.LeftArrow)
        self.back_button.setFixedSize(30, 30)
        self.back_button.setAccessibleName("返回上一页")
        self.back_button.clicked.connect(self.go_back)
        self.back_button.hide()
        QShortcut(QKeySequence("Alt+Left"), self, self.go_back)
        search_row = QHBoxLayout()
        search_row.setSpacing(5)
        search_row.addWidget(self.back_button)
        search_row.addWidget(self.nav_search, 1)
        rail.addLayout(search_row)
        self._nav_buttons = [SidebarButton(icon, label) for icon, label in self.NAV_ITEMS]
        for index, btn in enumerate(self._nav_buttons):
            btn.clicked.connect(lambda _=False, idx=index: self._navigate(idx))
            label = NAV_LABELS[index]
            if label in LOCAL_QUEUES:
                btn.setAcceptDrops(True)
                btn.setToolTip(f"{label} · 可直接拖入视频或目录")
                btn.files_dropped.connect(lambda paths, label=label: self.open_queue(label, paths))

        nav_content = self.nav_content = NavigationRail()
        nav_content.setObjectName("nav-content")
        nav_layout = QVBoxLayout(nav_content)
        nav_layout.setContentsMargins(0, 0, 0, 0)
        nav_layout.setSpacing(1)
        self._headings = []
        for name, indices in GROUPS:
            heading = QToolButton()
            heading.setText(name)
            heading.setAccessibleName(name)
            heading.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            heading.setArrowType(Qt.DownArrow)
            heading.setCheckable(True)
            heading.setChecked(True)
            heading.setToolTip(f"展开或收起{name}分组")
            heading.setCursor(Qt.PointingHandCursor)
            heading.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            heading.setProperty("cssClass", "nav-group")
            heading.toggled.connect(self._group_toggled)
            self._headings.append((heading, indices))
            nav_layout.addWidget(heading)
            for idx in indices:
                nav_layout.addWidget(self._nav_buttons[idx])
        self._no_matches = QLabel("未找到功能，试试「字幕」")
        self._no_matches.setProperty("cssClass", "muted-label")
        self._no_matches.setAlignment(Qt.AlignCenter)
        self._no_matches.hide()
        nav_layout.addWidget(self._no_matches)
        nav_layout.addStretch()
        self.navigation = QScrollArea()
        self.navigation.setObjectName("navigation-scroll")
        self.navigation.setWidgetResizable(True)
        self.navigation.setFrameShape(QFrame.NoFrame)
        self.navigation.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.navigation.setWidget(nav_content)
        rail.addWidget(self.navigation, 1)
        sep = QFrame()
        sep.setObjectName("sidebar-sep")
        sep.setFixedHeight(1)
        rail.addWidget(sep)
        for idx in PINNED:
            rail.addWidget(self._nav_buttons[idx])
        self.nav_search.textChanged.connect(self._filter_navigation)
        self.nav_search.returnPressed.connect(self._open_match)
        self.nav_search.step.connect(self._move_match)
        QShortcut(QKeySequence("Ctrl+K"), self, self._focus_search)
        QShortcut(QKeySequence("Escape"), self.nav_search, self.nav_search.clear,
                  context=Qt.WidgetShortcut)
        QShortcut(QKeySequence("Ctrl+J"), self, lambda: self._navigate(NAV_LABELS.index("任务中心")))
        self._task_button = self._nav_buttons[NAV_LABELS.index("任务中心")]
        self._task_button.setToolTip("查看进度与历史记录    Ctrl+J")
        root.addWidget(sidebar)

        self.stack = PageStack()
        self.work_area = PageStack()
        self.work_area.addWidget(self.stack)
        main_content = QWidget()
        content_layout = QVBoxLayout(main_content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        from ui.scope_selector import ScopeBar

        self.scope_bar = ScopeBar(self.cfg, self, host=self.work_area)
        ButtonFeedback(self.scope_bar)
        content_layout.addWidget(self.scope_bar)
        content_layout.addWidget(self.work_area, 1)
        root.addWidget(main_content, 1)
        #: 真实的功能页面（stack 里放的是套了滚动区的容器，见 register_page）
        self._pages: list = []

    def event(self, event):
        if (event.type() == QEvent.DynamicPropertyChange
                and event.propertyName() == b"reduceMotion" and self.property("reduceMotion")
                and hasattr(self, "_rail_width")):
            if self._rail_width.state() == self._rail_width.State.Running:
                self._rail_width.setCurrentTime(self._rail_width.duration())
            settle_feedback(self)
            for button in self._nav_buttons:
                button.set_active(button.isChecked())
            self._task_button.finish_activity()
            from ui.disclosure import Disclosure
            for group in self.findChildren(Disclosure):
                group.finish_motion()
        return super().event(event)

    def _toggle_rail(self, compact):
        self._rail_width.stop()
        if compact:
            self.nav_search.clear()
        self.nav_search.setVisible(not compact)
        self._sync_back()
        self._brand.setVisible(not compact)
        self._filter_navigation(self.nav_search.text())
        target = 68 if compact else SIDEBAR_WIDTH
        start = self.sidebar.width()
        if self.property("reduceMotion") or not self.isVisible() or start == target:
            self.sidebar.setFixedWidth(target)
            self._settle_rail()
            return
        # A short reversal should not take a second full-width transition.
        duration = min(220, 95 + 125 * abs(target - start) // (SIDEBAR_WIDTH - 68))
        animate_value(self._rail_width, start, target, duration)

    def _settle_rail(self):
        idx = self.stack.currentIndex()
        if 0 <= idx < len(self._nav_buttons) and idx not in PINNED:
            self.navigation.ensureWidgetVisible(self._nav_buttons[idx], 0, 8)

    def _group_toggled(self):
        self._filter_navigation(self.nav_search.text(), keep_scroll=True)

    def _filter_navigation(self, query, *, keep_scroll=False):
        hits = matches(query)
        compact = self.rail_toggle.isChecked()
        searching = bool(query.strip())
        for heading, indexes in self._headings:
            heading.setVisible(not compact and not searching)
            heading.setArrowType(Qt.DownArrow if heading.isChecked() else Qt.RightArrow)
            for idx in indexes:
                self._nav_buttons[idx].setVisible(idx in hits and (compact or searching or heading.isChecked()))
        self._no_matches.setVisible(not hits)
        self.nav_content.layout().activate()
        self.nav_content.select(self.nav_content.selected, snap=True)
        if not keep_scroll:
            self.navigation.verticalScrollBar().setValue(0)
        self._search_hits = hits if searching else []
        self._match_cursor = 0
        self._move_match(0)

    def _move_match(self, step):
        hits = getattr(self, "_search_hits", ())
        if not hits:
            self.nav_content.suggest(None)
            return
        self._match_cursor = (self._match_cursor + step) % len(hits)
        btn = self._nav_buttons[hits[self._match_cursor]]
        self.nav_content.suggest(btn)
        if hits[self._match_cursor] not in PINNED:
            self.navigation.ensureWidgetVisible(btn, 0, 8)

    def _focus_search(self):
        self.rail_toggle.setChecked(False)
        self.nav_search.setFocus()
        self.nav_search.selectAll()

    def open_media_settings(self):
        self.open_settings_section("媒体工具")

    def choose_library_scope(self):
        """Resume setup only while the requested page is still in front."""
        index = NAV_LABELS.index("库概览")
        self._navigate(index)
        if index in self._page_factories:
            return

        def show(remaining):
            if (self.stack.currentIndex() != index or self.scope_bar._dialog is not None
                    or getattr(self, "_closing", False)):
                return
            if not self.scope_bar._tasks_running():
                self.scope_bar.open_selector(setup=True)
            elif remaining:
                QTimer.singleShot(100, self, lambda: show(remaining - 1))
            else:
                self.statusBar().showMessage("已保存，任务结束后请在页顶选择分析范围。", 12000)
        show(30)

    def open_settings_section(self, section):
        if self.goto_label("设置"):
            self._pages[self.stack.currentIndex()].open_section(section)

    def open_guide_target(self, label):
        if label == "新片入库":
            return self.open_intake()
        if self.goto_label(label) and label == "设置":
            self._pages[self.stack.currentIndex()].open_section("连接")

    def open_intake(self, paths=(), *, batch_id=None):
        idx = NAV_LABELS.index("自动化工作台")
        page = self.ensure_page(idx)
        if page is None:
            return False
        if page.intake.running and (paths or (batch_id and page.intake.worker.intake_id != batch_id)):
            self.statusBar().showMessage("新片批次正在运行，请等待结束。", 8000)
            return False
        page.sections.setCurrentIndex(1)
        self._navigate(idx)
        if batch_id:
            return page.intake.open_batch(batch_id)
        if paths:
            return page.receive_intake(paths)
        return True

    def _sync_back(self):
        self.back_button.setVisible(bool(self._back_stack) and not self.rail_toggle.isChecked())
        if self._back_stack:
            self.back_button.setToolTip(f"返回{NAV_LABELS[self._back_stack[-1]]}    Alt+←")

    def go_back(self):
        if self.scope_bar._dialog is not None:
            self.scope_bar.dismiss()
        elif self._back_stack:
            self._navigate(self._back_stack.pop(), remember=False)

    def open_queue(self, label, paths):
        """Append to an existing queue. Never interpret a drop as approval to write."""
        if label not in LOCAL_QUEUES or not paths:
            return False
        # Leave file tests and directory traversal to the receiving queue's
        # existing worker. Never walk a folder in a drag event or re-enumerate it.
        inputs = list(dict.fromkeys(str(p) for p in paths if p))
        return bool(inputs) and self.transfer(label, LOCAL_QUEUES[label], inputs)

    def continue_library(self, label, payload):
        if label not in NAV_LABELS or not self.scope_bar.selection_ready():
            self.statusBar().showMessage("请先确认媒体库范围，再继续分析。", 8000)
            return False
        return self.transfer(label, "continue_from_library", payload)

    def transfer(self, label, method, *args):
        """Open the receiving page only after it accepts the handoff."""
        if getattr(self, "_closing", False) or label not in NAV_LABELS:
            return False
        idx = NAV_LABELS.index(label)
        target = self.ensure_page(idx)
        receive = getattr(target, method, None)
        if not callable(receive):
            self.statusBar().showMessage(f"「{label}」无法接收本次内容，请检查该页面并重试。", 10000)
            return False
        if method != "receive_requests" and busy(target):
            self.statusBar().showMessage(f"「{label}」仍有任务在运行，本次未加入。请稍后重试。", 10000)
            return False
        result = receive(*args)
        if result is False or (method == "continue_from_library" and result is not True):
            reason = ("结果已失效或当前不可接收，请重新分析后再试。" if method == "continue_from_library"
                      else f"「{label}」未接收本次清单，原有队列保留。")
            self.statusBar().showMessage(reason, 10000)
            return False
        self._navigate(idx)
        return True

    def _open_match(self):
        if self.nav_search.text().strip() and self._search_hits:
            idx = self._search_hits[self._match_cursor]
            query = self.nav_search.text().strip().casefold()
            if NAV_LABELS[idx] == "自动化工作台" and any(k in query for k in ("模板", "流程", "工作流")):
                self.ensure_page(idx).sections.setCurrentIndex(2)
                self._navigate(idx)
            elif (NAV_LABELS[idx] == "自动化工作台" and any(
                    word in query for word in ("入库", "新片", "ltx", "压缩", "映简", "校验", "盘点", "批次",
                                              "收尾", "清理", "配对", "续办"))):
                if self.open_intake():
                    self._pages[idx].intake.focus_mode(query)
            else:
                self._navigate(idx)
            self._nav_buttons[idx].setFocus()

    def _navigate(self, idx: int, *, remember=True) -> None:
        """切换页面，更新按钮选中状态。"""
        if not 0 <= idx < len(self._pages) or getattr(self, "_closing", False):
            return
        previous = self.stack.currentIndex()
        if (remember and 0 <= previous < len(NAV_LABELS) and previous != idx
                and previous not in self._page_factories):
            self._back_stack.append(previous)
            self._back_stack = self._back_stack[-24:]
        self._sync_back()
        self.scope_bar.dismiss()
        self.ensure_page(idx)
        for heading, indices in self._headings:
            if idx in indices:
                heading.setChecked(True)
                break
        self.nav_search.clear()
        for i, btn in enumerate(self._nav_buttons):
            if btn.isChecked() or i == idx:
                btn.set_active(i == idx)
        # Establish the target viewport before the incoming page is shown.
        # A later scope-bar show/hide otherwise resizes a live, scrolling page.
        page = self._pages[idx]
        module = type(page).__module__.rsplit(".", 1)[-1]
        in_intake = module == "automation" and page.sections.currentIndex() != 0
        self.scope_bar.set_context(module in _SCOPE_BOUND_PAGES and not in_intake)
        self.scope_bar.setVisible(module in _SCOPE_BOUND_PAGES
                                  or module in {"subtitle_gen", "lada", "censorship"})
        self.scope_bar.layout().activate()
        self.work_area.parentWidget().layout().activate()
        self.stack.setCurrentIndex(idx)
        if idx not in PINNED:
            self.navigation.widget().layout().activate()
            self.navigation.ensureWidgetVisible(self._nav_buttons[idx], 0, 8)
        self.nav_content.select(self._nav_buttons[idx] if idx not in PINNED else None)

    def _config_changed(self):
        current, context = asdict(self.cfg), state_context(self.cfg)
        previous = self._last_config_values
        if current == previous and context == self._last_config_context:
            return
        scope_only = all(value == previous.get(key) for key, value in current.items()
                         if not key.startswith("library_scope_") and key not in {"theme", "reduce_motion"})
        self._last_config_values, self._last_config_context = current, context
        if not scope_only:
            self._refresh_tool_notice()
        for page in self._pages:
            module = type(page).__module__.rsplit(".", 1)[-1]
            if scope_only and module not in _SCOPE_BOUND_PAGES:
                continue
            changed = getattr(page, "on_config_changed", None)
            if callable(changed):
                changed()
            elif hasattr(page, "cfg"):
                refresh_configuration(page)
        self._update_scope_pages()

    def _update_scope_pages(self, pages=None):
        ready = self.scope_bar.selection_ready()
        for page in self._pages if pages is None else pages:
            module = type(page).__module__.rsplit(".", 1)[-1]
            if module in _SCOPE_BOUND_PAGES:
                page.setProperty("scopeReady", ready)
                # Disable only scope-dependent commands; local inputs, history,
                # reading the previous result and stopping a job remain available.
                default = getattr(page, "_action_footer", None)
                if default is None:
                    default = getattr(page, "btn_analyze", None)
                for control in getattr(page, "scope_controls", (default,)):
                    if control is not None:
                        if control.property("scopeTip") is None:
                            control.setProperty("scopeTip", control.toolTip())
                        control.setEnabled(ready)
                        control.setToolTip(control.property("scopeTip") if ready else
                                           "先选择库分析范围，再执行此操作")
            elif module in {"subtitle_gen", "lada"}:
                page.btn_scan.setEnabled(ready and not busy(page))

    def _current_page_module(self) -> str:
        index = self.stack.currentIndex()
        if 0 <= index < len(self._pages):
            return type(self._pages[index]).__module__.rsplit(".", 1)[-1]
        return ""

    def goto_label(self, label: str) -> bool:
        """按侧边栏标题跳转；目标是"需要范围"的页面且范围未定时，直接弹选择框。

        新手引导第 ① 步就是"点「库概览」→「扫描库」"。以前这里只做
        `NAV_LABELS.index(label)`，于是用户被送进一个全灰的页面、无从下手。
        现在跳转时顺手把"该做的事"（选范围）打开。
        """
        if label not in NAV_LABELS:
            return False
        idx = NAV_LABELS.index(label)
        self._navigate(idx)
        if self.stack.currentIndex() != idx or idx in self._page_factories:
            return False
        if (not self.scope_bar.selection_ready()
                and self._current_page_module() in _SCOPE_BOUND_PAGES):
            self.scope_bar.open_selector()
            return False
        return True

    def _task_summary(self):
        if getattr(self, "_closing", False):
            return
        manager = TaskManager.instance()
        active = [entry["record"] for entry in manager._active.values()]
        self._task_button.set_activity(bool(active))
        text = "任务中心"
        if active:
            text += f"   ·   {len(active)}"
            last = preferred_active(active) or active[-1]
            summary = f"{last['title']}   {task_summary(last)}"
            self._task_button.setToolTip(summary + "    Ctrl+J")
            self._activity.setText(summary)
            self._activity.setToolTip(summary)
        else:
            self._activity.clear()
            self._activity.setToolTip("")
            self._task_button.setToolTip("查看进度与历史记录    Ctrl+J")
            if manager.records and not self.statusBar().currentMessage():
                last = manager.records[-1]
                self.statusBar().showMessage(f"{last['title']}   {task_summary(last)}", 4500)
        if self._task_button.text() != text:
            self._task_button.setText(text)
            self._task_button.setAccessibleName(text)

    def register_factory(self, factory):
        """先占定导航索引。未访问的容器没有页面状态、信号或后台线程。"""
        idx = len(self._pages)
        slot = QWidget()
        layout = QVBoxLayout(slot)
        layout.setContentsMargins(0, 0, 0, 0)
        self._page_factories[idx] = factory
        self._pages.append(slot)
        self.stack.addWidget(slot)
        return idx

    def ensure_page(self, idx):
        """导航和跨页事件共用实例。失败后保留工厂，点击导航即可重试。"""
        if getattr(self, "_closing", False):
            return None
        factory = self._page_factories.get(idx)
        if factory is None:
            return self._pages[idx]
        layout = self.stack.widget(idx).layout()
        try:
            page = factory()
            container = self._wrap_page(page)
        except Exception as exc:
            sys.excepthook(*sys.exc_info())
            title = self.NAV_ITEMS[idx][1]
            message = f"「{title}」加载失败。请重新点击页面重试。"
            self.statusBar().showMessage(message)
            if not layout.count():
                error = QLabel()
                error.setTextFormat(Qt.PlainText)
                error.setWordWrap(True)
                error.setAlignment(Qt.AlignCenter)
                layout.addWidget(error)
            layout.itemAt(0).widget().setText(f"{message}\n{type(exc).__name__} · {exc}")
            return None
        self._pages[idx] = page
        del self._page_factories[idx]
        if layout.count():
            error = layout.takeAt(0).widget()
            error.hide()
            error.deleteLater()
        layout.addWidget(container)
        # Other pages may be locked by a running task. Never re-enable their
        # primary buttons just because a different page was opened.
        self._update_scope_pages((page,))
        return page

    def register_page(self, page: QWidget) -> None:
        """保留按构建顺序直接注册的入口，供单页使用与测试。"""
        container = self._wrap_page(page)
        self._pages.append(page)
        self.stack.addWidget(container)
        self._update_scope_pages((page,))

    @staticmethod
    def _wrap_page(page: QWidget) -> QWidget:
        """已有内部滚动区的页面只固定操作栏，避免两层滚动条争抢滚轮。"""
        module = type(page).__module__
        workspace = module in {"ui.pages.review", "ui.pages.censor_replace", "ui.pages.tasks", "ui.pages.automation"}
        content = page
        if not workspace and module not in {"ui.pages.insight", "ui.pages.settings", "ui.pages.merge"}:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QScrollArea.Shape.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            scroll.setWidget(page)
            content = scroll
        if hasattr(page, "cfg"):
            page._state_context = state_context(page.cfg)
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(content, 1)
        if not workspace:
            wrap_descriptions(page)
        dock_actions(page, layout)
        ButtonFeedback(container)
        return container

    def closeEvent(self, event):
        """保存配置并停止所有后台线程，避免 "QThread destroyed while running" 崩溃。"""
        self._closing = True
        TaskManager.instance().stop_all()
        for page in self._pages:
            stop_page(page)
            shutdown = getattr(page, "shutdown", None)
            if callable(shutdown):
                shutdown()
        if TaskManager.instance().running() or any(
            w.isRunning() for page in self._pages for w in page_workers(page)
        ):
            event.ignore()
            self.statusBar().showMessage(
                "正在停止任务。后台线程结束后窗口才会关闭，可在任务中心查看。"
            )
            if not getattr(self, "_close_pending", False):
                self._close_pending = True
                QTimer.singleShot(100, self, self._retry_close)
            return
        # 短暂泵事件循环，让停止信号送达
        from PySide6.QtCore import QCoreApplication

        QCoreApplication.processEvents()
        if not self.cfg.load_error and asdict(self.cfg) != self._last_config_values:
            try:
                self.cfg.save()
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "本次设置未保存", str(exc))
        super().closeEvent(event)

    def _retry_close(self):
        self._close_pending = False
        self.close()
