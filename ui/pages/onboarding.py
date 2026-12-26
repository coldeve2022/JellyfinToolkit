"""新手引导页 - 6 步向导，每步可跳转功能页；点「开始使用」保存标记并进入库概览。"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal, QTimer
from pathlib import Path
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QFrame,
)

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QColor, QPainter, QLinearGradient, QRadialGradient, QPen, QPainterPath

from config import ToolkitConfig
from ui.glass import _Spring
from ui.navigation import PageStack
from ui.workflow import PageHeader
from ui import theme


class _FilmStack(QWidget):
    """Depth comes from independently moving translucent planes, without an idle loop."""

    def __init__(self):
        super().__init__()
        self.setMinimumSize(145, 150)
        self.setMaximumWidth(365)
        self.setMouseTracking(True)
        self._lift = _Spring(self)
        self._tilt = _Spring(self)

    def showEvent(self, event):
        super().showEvent(event)
        self._lift.move_to(-.72, True)
        self._home()

    def _home(self):
        snap = self.window().property("reduceMotion")
        self._lift.move_to(0., snap)
        self._tilt.move_to(0., snap)

    def mouseMoveEvent(self, event):
        if not self.window().property("reduceMotion"):
            point = event.position()
            self._tilt.move_to(2 * point.x() / max(1, self.width()) - 1, False)
            self._lift.move_to(1 - 2 * point.y() / max(1, self.height()), False)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._home()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._lift.stop()
        self._tilt.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.translate(self.width() / 2, self.height() / 2)
        scale = min(self.width() / 264, self.height() / 222)
        p.scale(scale, scale)
        light = theme.get_theme_name() == "light"
        for offset, token in ((QPointF(-30, -10), "lens"), (QPointF(36, 8), "iris")):
            halo = QRadialGradient(offset, 107)
            tint = QColor(theme.color(token))
            tint.setAlpha(115 if light else 90)
            halo.setColorAt(0, tint)
            tint.setAlpha(0)
            halo.setColorAt(1, tint)
            p.fillRect(QRectF(-130, -115, 260, 230), halo)
        rect = QRectF(-76, -51, 152, 102)
        for i, angle in enumerate((-19, -6, 8)):
            p.save()
            depth = i - .65
            p.translate(-16 + i * 14 + 11 * depth * self._tilt.x,
                        -19 + i * 16 - 13 * depth * self._lift.x)
            p.rotate(angle + depth * (3.5 * self._tilt.x + 4 * self._lift.x))
            glass = QLinearGradient(rect.topLeft(), rect.bottomRight())
            glass.setColorAt(0, QColor(174, 245, 255, 224))
            glass.setColorAt(.43, QColor(46, 157, 250, 135))
            glass.setColorAt(1, QColor(112, 90, 255, 190))
            p.setPen(QPen(QColor(223, 251, 255, 220), 1.25))
            p.setBrush(glass)
            p.drawRoundedRect(rect, 17, 17)
            if i == 2:
                sheen = QLinearGradient(-90 + self._tilt.x * 50, -48, 60 + self._tilt.x * 50, 36)
                sheen.setColorAt(0, QColor(255, 255, 255, 22))
                sheen.setColorAt(.34, QColor(255, 255, 255, 100))
                sheen.setColorAt(.58, QColor(255, 255, 255, 4))
                sheen.setColorAt(1, QColor(255, 255, 255, 34))
                p.setBrush(sheen)
                p.drawRoundedRect(rect, 17, 17)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 155))
            for x in range(-60, 60, 18):
                p.drawRoundedRect(QRectF(x, -41, 11, 4), 2, 2)
            if i == 2:
                play = QPainterPath()
                play.moveTo(-11, -18)
                play.quadTo(-11, -23, -6, -20)
                play.lineTo(22, -2)
                play.quadTo(27, 1, 22, 4)
                play.lineTo(-6, 22)
                play.quadTo(-11, 25, -11, 20)
                play.closeSubpath()
                p.fillPath(play, QColor(255, 255, 255, 245))
            p.restore()
        p.end()


class OnboardingPage(QWidget):
    """新手引导。"""

    navigate_requested = Signal(str)  # 要跳转的功能页标题（与 MainWindow.NAV_ITEMS 对应）

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.setAcceptDrops(True)
        self._pending_inputs = []
        self._steps = self._build_steps()
        self._idx = 0
        self._setup_ui()
        self._show_step(0)

    def _build_steps(self):
        return [
            {
                "title": "整理你的影视库",
                "body": (
                    "选择本地库文件，或连接 Jellyfin / Emby。\n"
                    "多人共用时，请选择自己的观看账号。\n\n"
                    "拖入本地视频或文件夹即可选择处理方式，也可直接拖到侧栏的目标功能。"
                ),
                "goto": "设置",
            },
            {
                "title": "先看清库里有什么",
                "body": (
                    "选择媒体库或目录，点击「扫描库」。概览会分别统计库条目、视频路径和作品分组。\n\n"
                    "扫描只读。可以按年份、演员或厂商查看分布，也能找出重复版本。"
                ),
                "goto": "库概览",
            },
            {
                "title": "查看个人喜好",
                "body": (
                    "生成喜好画像，查看常看的演员、类型和厂商，以及未看的推荐作品。\n\n"
                    "画像来自收藏、观看记录和你的反馈。建议只用作筛选线索。"
                ),
                "goto": "喜好画像",
            },
            {
                "title": "逐个复核建议",
                "body": (
                    "在「快速打标」中开始分析。按 → 喜欢，← 不喜欢，↓ 跳过，Ctrl+Z 撤销。\n\n"
                    "空格打开文件位置。需要保护作品又不影响画像时，请选「仅保留」。"
                ),
                "goto": "快速打标",
            },
            {
                "title": "核对路径再归档",
                "body": (
                    "在「删除暂存」中核对路径和建议原因，再检查「重复处理」中的保留版本。\n\n"
                    "归档的文件可在「任务中心」查看备份并尝试恢复。批量操作前请另行备份。"
                ),
                "goto": "删除暂存",
            },
            {
                "title": "随时查看任务进度",
                "body": (
                    "按 Ctrl+J 打开任务中心，查看进度、日志和备份。按 Ctrl+K 搜索需要的功能。\n\n"
                    "点击「开始使用」进入库概览。随时可以从侧栏重新打开这份引导。"
                ),
                "goto": "任务中心",
            },
        ]

    def _setup_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(15)
        self.counter = QLabel()
        self.counter.setProperty("cssClass", "muted-label")
        self.intake_button = QPushButton("新片入库")
        self.intake_button.setToolTip("核对新下载的文件，或单独压缩视频")
        self.intake_button.clicked.connect(self._open_intake)
        root.addWidget(PageHeader("新手引导", actions=(self.intake_button, self.counter)))

        self.stack = PageStack()
        for step in self._steps:
            self.stack.addWidget(self._make_step_widget(step))
        root.addWidget(self.stack, 1)
        self.connection = QLabel()
        self.connection.setTextFormat(Qt.PlainText)
        self.connection.setWordWrap(True)
        self.connection.setProperty("cssClass", "info-card")
        root.addWidget(self.connection)
        from ui.services import events
        events.config_changed.connect(self.on_config_changed)
        self.on_config_changed()

        btn_row = QHBoxLayout()
        self.btn_prev = QPushButton("上一步")
        self.btn_prev.clicked.connect(self._prev)
        btn_row.addWidget(self.btn_prev)
        btn_row.addStretch()
        self._dots = []
        for i, step in enumerate(self._steps):
            dot = QPushButton(str(i + 1))
            dot.setProperty("cssClass", "step-button")
            dot.setCheckable(True)
            dot.setAccessibleName(step["title"])
            dot.setToolTip(step["title"])
            dot.clicked.connect(lambda _, index=i: self._show_step(index))
            btn_row.addWidget(dot)
            self._dots.append(dot)
        btn_row.addStretch()
        self.btn_next = QPushButton()
        self.btn_next.setProperty("cssClass", "accent")
        self.btn_next.clicked.connect(self._next)
        btn_row.addWidget(self.btn_next)
        root.addLayout(btn_row)

    def _make_step_widget(self, s: dict) -> QWidget:
        card = QFrame()
        card.setProperty("cssClass", "panel-card")
        card.setObjectName("guide-surface")
        row = QHBoxLayout(card)
        row.setContentsMargins(26, 24, 20, 24)
        column = QVBoxLayout()
        column.setSpacing(16)
        column.addStretch()
        title = QLabel(s["title"])
        title.setProperty("cssClass", "panel-title")
        title.setObjectName("guide-title")
        column.addWidget(title)
        body = QLabel(s["body"])
        body.setProperty("cssClass", "guide-body")
        body.setWordWrap(True)
        column.addWidget(body)
        if s["goto"]:
            g = QPushButton("连接媒体库" if s["goto"] == "设置" else "打开" + s["goto"])
            g.setProperty("cssClass", "accent")
            g.clicked.connect(lambda _=False, label=s["goto"]: self.navigate_requested.emit(label))
            actions = QHBoxLayout()
            actions.addWidget(g)
            if s["goto"] == "设置":
                self._guide_title, self._guide_body = title, body
                self._connect = g
                self._local_buttons = {}
                for short, target in (("生成字幕", "批量生成字幕"), ("修复视频", "视频修复转码")):
                    quick = QPushButton(short)
                    self._local_buttons[target] = quick
                    quick.clicked.connect(lambda _, label=target: self._local_route(label))
                    actions.addWidget(quick)
                self._merge = QPushButton("分集合并")
                self._merge.clicked.connect(lambda: self._local_route("分集合并"))
                self._merge.hide()
                actions.addWidget(self._merge)
                self._cancel_drop = QPushButton("取消")
                self._cancel_drop.clicked.connect(self._reset_drop)
                self._cancel_drop.hide()
                actions.addWidget(self._cancel_drop)
            actions.addStretch()
            column.addLayout(actions)
        column.addStretch()
        row.addLayout(column, 3)
        row.addWidget(_FilmStack(), 2)
        return card

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if (urls and all(url.isLocalFile() for url in urls)
                and event.possibleActions() & Qt.CopyAction):
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dropEvent(self, event):
        self.dragEnterEvent(event)
        if not event.isAccepted():
            return
        paths = [u.toLocalFile() for u in event.mimeData().urls()]
        QTimer.singleShot(0, self, lambda: self._offer_inputs(paths))

    def _offer_inputs(self, paths):
        self._show_step(0)
        self._pending_inputs = list(dict.fromkeys(p for p in paths if p))
        if not self._pending_inputs:
            self._reset_drop()
            return
        self._guide_title.setText(f"已收到 {len(self._pending_inputs)} 项")
        self._guide_body.setTextFormat(Qt.PlainText)
        names = "、".join(Path(p).name for p in self._pending_inputs[:3])
        self._guide_body.setText(
            (names[:42] + "…" if len(names) > 42 or len(paths) > 3 else names)
            + "\n\n选择要加入的清单。仅添加文件，不会执行写入。"
        )
        self._connect.hide()
        self._merge.show()
        self._cancel_drop.show()

    def _local_route(self, label):
        if not self._pending_inputs:
            self.navigate_requested.emit(label)
            return
        deliver = getattr(self.window(), "open_queue", None)
        if callable(deliver) and deliver(label, list(self._pending_inputs)):
            self._reset_drop()

    def _open_intake(self):
        if self._pending_inputs:
            self._local_route("自动化工作台")
        else:
            self.navigate_requested.emit("新片入库")

    def _reset_drop(self):
        self._pending_inputs.clear()
        self._guide_title.setText(self._steps[0]["title"])
        self._guide_body.setText(self._steps[0]["body"])
        self._connect.show()
        self._merge.hide()
        self._cancel_drop.hide()

    def _show_step(self, i: int) -> None:
        if i != 0 and self._pending_inputs:
            self._reset_drop()
        self._idx = max(0, min(i, len(self._steps) - 1))
        self.stack.setCurrentIndex(self._idx)
        last = self._idx == len(self._steps) - 1
        if last:
            self.btn_next.setText("开始使用 →")
        else:
            self.btn_next.setText("下一步 →")
        self.counter.setText(f"步骤 {self._idx + 1}  /  {len(self._steps)}")
        self.btn_prev.setEnabled(self._idx > 0)
        for j, d in enumerate(self._dots):
            d.setChecked(j == self._idx)

    def _next(self) -> None:
        if self._idx >= len(self._steps) - 1:
            # 完成：保存标记并进入库概览
            if not self.cfg.onboarding_done:
                self.cfg.onboarding_done = True
                try:
                    self.cfg.save()
                except (OSError, ValueError) as exc:
                    self.cfg.onboarding_done = False
                    QMessageBox.warning(self, "引导进度未保存", str(exc))
            self.btn_prev.setEnabled(True)
            self.navigate_requested.emit("库概览")
            return
        self._show_step(self._idx + 1)

    def _prev(self) -> None:
        self._show_step(self._idx - 1)

    def apply_theme(self) -> None:
        return  # 样式全部走 cssClass，随主窗口 QSS 自动切换

    def on_config_changed(self):
        from utils.library_source import describe
        from utils.tools import resolve_tool

        ffmpeg = "已定位 FFmpeg（能力未验证）" if resolve_tool("ffmpeg") else "未找到 FFmpeg"
        probe = "已定位 ffprobe" if resolve_tool("ffprobe") else "未找到 ffprobe"
        self.connection.setText(
            "媒体库："
            + describe(self.cfg)
            + "\n观看用户："
            + (self.cfg.jellyfin_user_id or "未选择；多用户库必须选择自己的账号")
            + "\n本地处理："
            + f"{ffmpeg} · {probe}。可在设置中检测。"
        )
