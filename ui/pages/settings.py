"""设置页面 — 配置管理。"""

from __future__ import annotations
from ui.services import busy, start_task, events

import sys
import json
from ui.services import CallWorker

from PySide6.QtCore import QEasingCurve, QPoint, Qt, Signal, QTimer, QVariantAnimation
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QLabel,
    QPushButton,
    QLineEdit,
    QSpinBox,
    QTextEdit,
    QMessageBox,
    QFileDialog,
    QScrollArea,
    QComboBox,
    QCheckBox,
    QDoubleSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
)
from PySide6.QtWidgets import QApplication as QApplication

from config import ToolkitConfig
from ui import theme
from ui.glass import GlassTabs
from ui.forms import Section, button, check, choice, message, number
from ui.workflow import ActionBar, PageHeader
from ui.disclosure import Disclosure
from ui.media_controls import (
    ACCELERATORS, ENCODERS, MediaDefaults, combo_value, fill_combo, set_combo_value,
)
from utils import library_source, media_server


class SettingsPage(QWidget):
    """全局配置页面。"""

    theme_changed = Signal(str)  # 用户切换主题时发射
    config_changed = Signal()

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._jf_plan = None
        self._connection_revision = 0
        self._setup_ui()
        self._reset_pending = False
        self._loaded_fields = self._form_values(validate=False)
        self._shared_fields = MediaDefaults(
            cfg, whisper_tool_path=self.input_whisper_tool, lada_cli_path=self.input_lada_cli,
            jellyfin_user_id=self.combo_user,
        )

    def _sync_external_fields(self):
        if not self._reset_pending:
            for name in self._shared_fields.refresh():
                self._loaded_fields[name] = getattr(self.cfg, name)

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_external_fields()

    def hideEvent(self, event):
        self._cancel_location()
        super().hideEvent(event)

    def _setup_ui(self):
        self.btn_reset = button("恢复全部默认值…", self._confirm_reset)
        self.btn_reset.setToolTip("影响所有分类和连接信息。需确认并保存后生效。")
        self.btn_reset.setProperty("cssClass", "text-action")
        self.search = QLineEdit()
        self.search.setAccessibleName("搜索设置")
        self.search.setPlaceholderText("搜索所有设置")
        self.search.setMinimumWidth(158)
        self.search.setClearButtonEnabled(True)
        self.search.setMaximumWidth(236)
        self.search.setProperty("taskInteractive", True)
        header = PageHeader("设置", actions=(self.search, self.btn_reset))
        self.sections = GlassTabs()
        self.sections.setAccessibleName("设置分类")
        self.sections.setUsesScrollButtons(True)
        self.sections.setDrawBase(False)
        self._sections = {
            "连接": self._connections(),
            "外观": self._appearance(),
            "分析与 AI": self._analysis(),
            "媒体工具": self._media_tools(),
            "分集合并": self._merge(),
            "版本检索": self._release(),
        }
        content = QWidget()
        self._content_layout = layout = QVBoxLayout(content)
        layout.setContentsMargins(1, 5, 8, 8)
        layout.setSpacing(10)
        self._search_terms = {}
        for name, groups in self._sections.items():
            self.sections.addTab(name)
            for group in groups:
                layout.addWidget(group)
                # Never index field values, keys, paths or diagnostics.
                titles = [label.text() for label in group.findChildren(QLabel)
                          if label.property("cssClass") != "subtitle"]
                titles += [item.text() for item in group.findChildren(QCheckBox)]
                titles += [item.text() for item in group.findChildren(QPushButton)]
                self._search_terms[group] = " ".join([name, group.accessibleName(), *titles]).casefold()
        self.sections.addTab("全部")
        self.no_results = message("没有匹配的设置。试试“字幕”“转码”或“账号”。")
        layout.addWidget(self.no_results)
        layout.addStretch()
        scroll = self._settings_scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        # Keep fields aligned across short and long categories.
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        bar = scroll.verticalScrollBar()
        bar.setStyleSheet("QScrollBar::handle:vertical:disabled { background: transparent; }")
        scroll.setWidget(content)
        self._location_timer = QTimer(self, singleShot=True)
        self._location_timer.timeout.connect(self._start_location)
        self._location = QVariantAnimation(self)
        self._location.setEasingCurve(QEasingCurve.InOutCubic)
        self._location.setDuration(230)
        self._location.setStartValue(0.)
        self._location.setEndValue(1.)
        self._location.valueChanged.connect(self._position_bar)
        self._moving_bar = False
        bar.valueChanged.connect(self._cancel_location)
        bar.sliderPressed.connect(self._cancel_location)
        self._shown_groups = None
        self.notice = message()
        self.notice.setAccessibleName("设置操作结果")
        self.notice.setObjectName("settings-feedback")
        self.btn_save = button("保存设置", self._save)
        self.btn_revert = button("撤销更改", self._revert)
        self.btn_revert.setEnabled(False)
        self.btn_scope = button("保存并选择范围", self._save_and_continue,
                                "保存当前设置，进入库概览选择要分析的媒体库。")
        self._action_footer = ActionBar(self.btn_save, secondary=(self.btn_revert, self.btn_scope))
        self._action_footer.set_leading(self.notice)
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 12, 4)
        root.setSpacing(7)
        root.addWidget(header)
        root.addWidget(self.sections)
        root.addWidget(scroll, 1)
        root.addWidget(self._action_footer)
        self.sections.currentChanged.connect(self._select_section)
        self.search.textChanged.connect(self._filter_sections)
        self._select_section(0)

        self._refresh_source_hint()
        self._refresh_ext_tools()
        for control in (self.input_db, self.input_jf_server, self.input_jf_key):
            control.textChanged.connect(self._refresh_source_hint)
        self.input_jf_server.textChanged.connect(self._connection_edited)
        self.input_jf_key.textChanged.connect(self._connection_edited)
        self.combo_source.currentIndexChanged.connect(self._refresh_source_hint)
        self.combo_server_kind.currentIndexChanged.connect(self._refresh_source_hint)
        self.combo_user.currentIndexChanged.connect(self._refresh_source_hint)

        self._draft_timer = QTimer(self)
        self._draft_timer.setSingleShot(True)
        self._draft_timer.setInterval(60)
        self._draft_timer.timeout.connect(self._update_dirty)
        self.search.setToolTip("按功能名称或字段标签筛选，清空后回到当前分类")
        for field in content.findChildren(QWidget):
            if isinstance(field, QCheckBox):
                field.toggled.connect(self._draft_changed)
            elif isinstance(field, QComboBox):
                field.currentTextChanged.connect(self._draft_changed)
            elif isinstance(field, (QSpinBox, QDoubleSpinBox)):
                field.valueChanged.connect(self._draft_changed)
            elif isinstance(field, (QTextEdit, QLineEdit)) and not field.isReadOnly():
                field.textChanged.connect(self._draft_changed)

    def _connections(self):
        cfg = self.cfg
        source = Section("媒体库与观看账号")
        self.combo_source = choice(library_source.SOURCE_CHOICES, library_source.normalize_source(cfg.library_source))
        self.combo_server_kind = choice(media_server.KIND_CHOICES, media_server.normalize_kind(cfg.server_type))
        source.field("读取方式", self.combo_source)
        source.field("服务端类型", self.combo_server_kind)
        self.input_jf_server = QLineEdit(cfg.jellyfin_server)
        self.input_jf_server.setPlaceholderText("http://localhost:8096")
        self.input_jf_key = QLineEdit(cfg.jellyfin_api_key)
        self.input_jf_key.setEchoMode(QLineEdit.Password)
        self.input_jf_key.setPlaceholderText("在服务器控制台生成 API 密钥")
        self.btn_jf_test = button("连接并读取用户", self._test_jellyfin,
                                  "测试当前填写的连接，成功后读取观看账号。不会自动保存。")
        source.field("服务器地址", self.input_jf_server)
        source.field("API Key", self.input_jf_key, self.btn_jf_test)
        self.combo_user = QComboBox()
        self.combo_user.addItem("请选择自己的观看账号", "")
        if cfg.jellyfin_user_id:
            self.combo_user.addItem(cfg.jellyfin_user_id, cfg.jellyfin_user_id)
            self.combo_user.setCurrentIndex(1)
        self.btn_users = button("刷新用户", self._load_users, "只重新读取账号列表")
        source.field("观看账号", self.combo_user, self.btn_users)
        self.input_db = QLineEdit(cfg.jellyfin_db_path)
        self.input_db.setPlaceholderText("留空时检测本机库文件")
        self.btn_detect_db = button("自动检测", self._detect_library)
        self.db_row = source.field("数据库文件", self.input_db,
            button("浏览…", lambda: self._browse(self.input_db, "选择数据库", "SQLite (*.db);;*.*")),
            self.btn_detect_db)
        self.input_data = QLineEdit(cfg.jellyfin_data_dir)
        self.data_row = source.field("本地数据目录", self.input_data,
            button("浏览…", lambda: self._browse_dir(self.input_data)))
        self.combo_source.currentIndexChanged.connect(self._source_fields)
        self._source_fields()
        self.lbl_source_now = source.add(message())
        self.input_exclude = QLineEdit(", ".join(cfg.exclude_path_keywords))
        self.input_exclude.setPlaceholderText("多个关键词用英文逗号分隔")
        filters = Section("排除规则")
        filters.field("目录关键词", self.input_exclude)
        paths = Section("远程路径映射", "服务器路径和本地挂载目录逐行对应。")
        self.mapping_table = paths.add(QTableWidget(0, 2))
        self.mapping_table.setHorizontalHeaderLabels(["服务器目录", "本机目录"])
        self.mapping_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.mapping_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.mapping_table.verticalHeader().hide()
        self.mapping_table.setFixedHeight(130)
        advanced = QPushButton("编辑 JSON")
        advanced.setCheckable(True)
        paths.actions(button("添加映射", self._add_mapping),
                      button("选择本机目录…", self._choose_mapping_local),
                      button("删除选中", self._remove_mappings), advanced)
        self.input_mappings = paths.add(QTextEdit())
        self.input_mappings.setMaximumHeight(105)
        self.input_mappings.setAcceptRichText(False)
        self.input_mappings.setAccessibleName("路径映射 JSON")
        self.input_mappings.setPlainText(json.dumps(cfg.library_path_mappings, ensure_ascii=False, indent=2))
        self.input_mappings.hide()
        advanced.toggled.connect(self.input_mappings.setVisible)
        self.mapping_json = advanced
        self.input_mappings.textChanged.connect(self._import_mapping_json)
        self.mapping_table.itemChanged.connect(self._export_mapping_json)
        self._import_mapping_json()
        self.mapping_section = Disclosure("远程路径映射", paths, expanded=bool(cfg.library_path_mappings))
        clean = Section("服务器标签清理", "先扫描并核对标签。确认清理后备份原标签并刷新服务器。")
        self.btn_jf_preview = button("扫描清理计划", self._scan_jellyfin)
        self.btn_jf_clean = button("审阅并清理…", self._clean_jellyfin)
        self.btn_jf_clean.setProperty("cssClass", "danger")
        self.btn_jf_clean.setEnabled(False)
        self.btn_jf_restore = button("恢复上次备份…", self._restore_jellyfin)
        clean.actions(self.btn_jf_preview, self.btn_jf_clean, self.btn_jf_restore)
        self.jf_plan_box = clean.add(QTextEdit())
        self.jf_plan_box.setReadOnly(True)
        self.jf_plan_box.setMaximumHeight(130)
        self.jf_plan_box.setPlaceholderText("扫描后在这里查看受影响的作品和待移除的标签。")
        self.maintenance = Disclosure("服务器标签清理与恢复", clean)
        return source, self.mapping_section, Disclosure("排除目录", filters), self.maintenance

    def _source_fields(self):
        local = self.combo_source.currentData() != "api"
        self.db_row.setHidden(not local)
        self.data_row.setHidden(not local)

    def _appearance(self):
        card = Section("外观与交互", "立即预览，保存后下次启动继续使用。")
        self.combo_theme = choice([(n, theme.THEMES[n]["name"]) for n in theme.theme_names()], self.cfg.theme)
        self.combo_theme.currentIndexChanged.connect(self._preview_theme)
        card.field("界面主题", self.combo_theme)
        self.reduce_motion = check("减少动态效果", self.cfg.reduce_motion)
        self.reduce_motion.toggled.connect(self._preview_motion)
        card.add(self.reduce_motion)
        keys = Section("常用快捷键")
        for text, shortcut in (("搜索功能", "Ctrl + K"), ("展开或收起导航", "Ctrl + B"), ("查看任务", "Ctrl + J")):
            keys.field(text, QLabel(shortcut))
        return card, keys

    def _analysis(self):
        cfg = self.cfg
        rules = Section("评分规则", "两条分数线之间的作品留给你复核。分数只影响建议。")
        self.spin_th_keep = number(cfg.score_th_keep, 40, 100, " %")
        self.spin_th_delete = number(cfg.score_th_delete, 5, 50, " %")
        rules.field("可能喜欢 ≥", self.spin_th_keep)
        rules.field("建议删除 ≤", self.spin_th_delete)
        self.combo_engine = choice([("v2", "分组画像与置信度加权 · v2"), ("v1", "基础命中度 · v1")], cfg.engine)
        self.check_enhance = check("参考相似作品、题材组合和反馈增强匹配", cfg.enhance_match)
        rules.field("评分引擎", self.combo_engine)
        rules.add(self.check_enhance)
        ai = Section("本地 AI", "可用于候选复核与画像报告。关闭时继续使用评分规则。")
        self.ai_enabled = ai.add(check("启用本地 AI", cfg.ai_enabled))
        self.input_ai_url = QLineEdit(cfg.ai_base_url)
        self.input_ai_model = QLineEdit(cfg.ai_model)
        self.input_ai_key = QLineEdit(cfg.ai_key)
        self.input_ai_key.setEchoMode(QLineEdit.Password)
        self.input_ai_key.setPlaceholderText("可选，本地 Ollama 可留空")
        self.btn_ai_detect = button("检测可用模型", self._detect_models)
        self.btn_ai_start = button("启动本机 Ollama 并重试", self._start_local_ai)
        self.ai_status = message("可先检测接口，保存后应用。")
        self.ai_fields = (
            ai.field("接口地址", self.input_ai_url),
            ai.field("API Key", self.input_ai_key),
            ai.field("模型", self.input_ai_model, self.btn_ai_detect),
            ai.add(self.ai_status), ai.add(self.btn_ai_start),
        )
        self.ai_enabled.toggled.connect(self._sync_ai)
        self.input_ai_url.textChanged.connect(self._update_ai_start)
        self._sync_ai()
        tags = Section("无码检测关键词", "每行一项。")
        self.keywords_edit = tags.add(QTextEdit())
        self.keywords_edit.setPlainText("\n".join(cfg.uncensored_keywords))
        self.keywords_edit.setMaximumHeight(155)
        return rules, ai, Disclosure("自定义检测关键词", tags)

    def _sync_ai(self):
        for field in self.ai_fields:
            field.setHidden(not self.ai_enabled.isChecked())
        self._update_ai_start()

    def _media_tools(self):
        cfg = self.cfg
        tools = Section("工具位置", "可填入程序或所在目录。留空时使用自动查找。")
        self.input_whisper_tool = QLineEdit(cfg.whisper_tool_path)
        self.input_lada_cli = QLineEdit(cfg.lada_cli_path)
        for title, name, field in (("字幕识别", "infer.exe", self.input_whisper_tool),
                                   ("画面修复", "lada-cli.exe", self.input_lada_cli)):
            field.setPlaceholderText(name)
            field.textChanged.connect(self._refresh_ext_tools)
            browse = button("浏览…", lambda _, f=field, n=name: self._browse(f, "选择 " + n, "程序 (*.exe)"))
            tools.field(title, field, browse)
        self.lbl_ext_tools = tools.add(message())
        self.input_ffmpeg_path = QLineEdit(cfg.merge_ffmpeg_path)
        self.input_ffmpeg_path.setPlaceholderText("ffmpeg.exe")
        tools.field("FFmpeg", self.input_ffmpeg_path, button("浏览…", self._browse_ffmpeg),
                    button("自动检测", self._autodetect_ffmpeg))
        self.input_ffmpeg_path.editingFinished.connect(self._refresh_tool_status)
        self.lbl_tool_status = tools.add(message())
        self._refresh_tool_status()
        self.btn_doctor = button("环境自检", self._run_doctor, "检查目录、工具与本机编解码能力")
        tools.actions(self.btn_doctor)
        self.diagnostic = tools.add(QTextEdit())
        self.diagnostic.setReadOnly(True)
        self.diagnostic.setMaximumHeight(112)
        self.diagnostic.hide()

        yj = Section("映简压缩", "选择命令行程序及其数据文件。原位压缩始终保留备份。")
        self.input_yj_cli = QLineEdit(cfg.yj_cli)
        self.input_yj_cli.setPlaceholderText("YingJianCLI.exe")
        self.input_yj_catalogue = QLineEdit(cfg.yj_catalogue)
        self.input_yj_catalogue.setPlaceholderText("Data / catalogue.sqlite")
        yj.field("命令行程序", self.input_yj_cli, button("浏览…", self._browse_yj))
        yj.field("数据文件", self.input_yj_catalogue, button("浏览…", lambda: self._browse(
            self.input_yj_catalogue, "选择映简数据文件", "映简数据 (catalogue.sqlite)")))
        self.yj_status = yj.add(message("首次使用可选择独立的空目录初始化。检测后记得保存设置。"))
        self.yj_check = button("检查映简", lambda: self._check_yj(False))
        self.yj_init = button("初始化空目录…", lambda: self._check_yj(True))
        yj.actions(self.yj_check, self.yj_init)
        self.yj_section = Disclosure("映简 · 新片入库与单独压缩", yj)

        codec = Section("转码默认值", "自动模式在执行时检测设备。单次任务可在视频修复页调整。")
        self.input_codec = QComboBox()
        self.input_hw = QComboBox()
        self._fill_codec_combo(cfg.ffmpeg_gpu_codec)
        self._fill_hw_combo(cfg.ffmpeg_hardware_accel)
        codec.field("GPU 编码器", self.input_codec, button("检测本机能力", self._probe_hardware))
        codec.field("硬件解码", self.input_hw)
        self.spin_crf = number(cfg.transcode_crf, 15, 35)
        codec.field("质量 CRF", self.spin_crf, message("数值越小，通常画质越高，文件越大。"))

        formats = Section("扫描格式", "多个扩展名请用英文逗号分隔。")
        self.input_subs = QLineEdit(", ".join(cfg.subtitle_extensions))
        self.input_vids = QLineEdit(", ".join(cfg.video_extensions))
        self.spin_min = number(cfg.min_video_size_mb, 0, 10240, " MB")
        formats.field("字幕扩展名", self.input_subs)
        formats.field("视频扩展名", self.input_vids)
        formats.field("最小视频大小", self.spin_min)

        replacement = Section("版本替换规则")
        self.input_marker = QLineEdit(cfg.restored_suffix_marker)
        replacement.field("修复文件标记", self.input_marker)
        self.chk_sync_tags = check("替换成功后，同步 NFO 与 Jellyfin 的修复状态标签", cfg.sync_uncensored_tags)
        self.chk_sync_tags.setToolTip("仅更新状态标签，保留其他类型和标签。关闭后只换文件。")
        replacement.add(self.chk_sync_tags)

        return (tools, Disclosure("转码与 GPU 默认值", codec), self.yj_section, Disclosure("扫描格式与文件大小", formats),
                Disclosure("视频版本替换规则", replacement))

    def _browse_yj(self):
        from pathlib import Path
        self._browse(self.input_yj_cli, "选择映简命令行程序", "映简 (YingJianCLI.exe)")
        cli = self.input_yj_cli.text().strip()
        if cli and not self.input_yj_catalogue.text().strip():
            self.input_yj_catalogue.setText(str(Path(cli).parent / "Data" / "catalogue.sqlite"))

    def _check_yj(self, initialize):
        from copy import deepcopy
        from pathlib import Path
        from automation.intake_compression import check_tools

        if busy(self, mutating=initialize):
            self.yj_status.setText("请等当前操作结束后再检查。")
            return
        if not self.input_yj_cli.text().strip():
            self.yj_status.setText("先选择 YingJianCLI.exe。")
            self.input_yj_cli.setFocus()
            return
        if initialize:
            folder = QFileDialog.getExistingDirectory(self, "选择空目录创建 catalogue.sqlite，不启动压缩")
            if not folder:
                return
            self.input_yj_catalogue.setText(str(Path(folder) / "catalogue.sqlite"))
        draft = deepcopy(self.cfg)
        draft.yj_cli = self.input_yj_cli.text().strip()
        draft.yj_catalogue = self.input_yj_catalogue.text().strip()
        self.yj_status.setText("正在核对版本和数据目录…")
        self._service_worker = CallWorker(lambda stop: check_tools(
            draft, initialize=initialize, cancel=stop, log=lambda _: None))
        self._service_worker.result.connect(lambda r: self.yj_status.setText(
            r["message"] + ("。保存更改后生效。" if r.get("ok") else "")))
        self._service_worker.error.connect(self.yj_status.setText)
        worker = self._service_worker
        worker.finished.connect(lambda: self.yj_status.setText("检查已停止，请核对目录。") if worker._stopped else None)
        if not start_task(self, worker, "初始化映简数据" if initialize else "检查映简", mutating=initialize):
            self.yj_status.setText("未启动，请先查看任务中心。")

    def open_compression(self):
        self.open_section("媒体工具")
        self.yj_section.toggle.setChecked(True)
        self._locate(self.yj_section)

    def _locate(self, widget):
        self._cancel_location()
        self._location_target = widget
        self._location_timer.start(0)  # first layout pass after switching categories

    def _cancel_location(self):
        if not self._moving_bar:
            self._location_timer.stop()
            self._location.stop()

    def _position_bar(self, fraction):
        self._moving_bar = True
        try:
            value = self._scroll_start + (self._scroll_end - self._scroll_start) * fraction
            self._settings_scroll.verticalScrollBar().setValue(round(value))
        finally:
            self._moving_bar = False

    def _start_location(self):
        target = self._location_target
        if not target.isVisible():
            return
        scroll = self._settings_scroll
        bar = scroll.verticalScrollBar()
        top = target.mapTo(scroll.widget(), QPoint()).y()
        height = target.expanded_height() if isinstance(target, Disclosure) else target.height()
        if bar.value() <= top and top + height <= bar.value() + scroll.viewport().height():
            return
        self._scroll_start = bar.value()
        self._scroll_end = max(0, top - 12)
        if self.window().property("reduceMotion"):
            self._position_bar(1.)
            return
        self._location.start()

    def _merge(self):
        cfg = self.cfg
        main = Section("合并输出与备份")
        self.combo_merge_container = choice(
            [(x, x.upper()) for x in ("mp4", "mkv", "ts", "mov", "avi", "webm")], cfg.merge_output_container)
        main.field("输出容器", self.combo_merge_container)
        self.input_merge_backup = QLineEdit(cfg.merge_backup_root)
        self.input_merge_backup.setPlaceholderText("留空时使用资料库中的 backups 目录")
        self.input_merge_subfolder = QLineEdit(cfg.merge_original_subfolder)
        main.field("备份目录", self.input_merge_backup,
                   button("浏览…", lambda: self._browse_dir(self.input_merge_backup)))
        main.field("原片子目录", self.input_merge_subfolder)
        self.lbl_backup_hint = main.add(message())
        for control in (self.input_merge_backup, self.input_merge_subfolder):
            control.textChanged.connect(self._refresh_backup_hint)
        self._refresh_backup_hint()
        self.check_merge_rename = main.add(check("替换原片时移除文件名中的“合并”标记", cfg.merge_rename_to_number))

        limits = Section("分集限制")
        self.spin_merge_max_parts = number(cfg.merge_max_parts, 2, 100)
        self.spin_merge_min_part = number(cfg.merge_min_part_seconds, 0, 600, " 秒", step=.5)
        self.spin_merge_timeout = number(cfg.merge_timeout_per_file, 60, 86400, " 秒")
        limits.field("最大分集数", self.spin_merge_max_parts)
        limits.field("最短分集时长", self.spin_merge_min_part)
        limits.field("单文件超时", self.spin_merge_timeout)
        compare = Section("重复分集判定", "这些参数只影响疑似重复分集的抽样比对。")
        self.spin_merge_dup_frames = number(cfg.merge_dup_frame_count, 1, 30)
        self.spin_merge_dup_distance = number(cfg.merge_dup_hash_distance, 1, 32)
        self.spin_merge_dup_sim = number(cfg.merge_dup_sim_threshold, .50, 1., step=.05)
        compare.field("抽帧数量", self.spin_merge_dup_frames)
        compare.field("Hamming 距离", self.spin_merge_dup_distance)
        compare.field("相似度阈值", self.spin_merge_dup_sim)
        return main, Disclosure("数量、时长与超时", limits), Disclosure("重复分集判定", compare)

    def _release(self):
        from ui.release_settings import ReleaseSettings

        card = Section("版本检索")
        self.release_settings = card.add(ReleaseSettings(self.cfg))
        return (card,)

    def _select_section(self, index):
        self.search.clear()
        self._filter_sections("")

    def _filter_sections(self, query):
        self._cancel_location()
        selected = self.sections.tabText(self.sections.currentIndex())
        words = query.casefold().split()
        self.sections.setHidden(bool(words))
        self.btn_scope.setVisible(not words and selected == "连接")
        shown = []
        for name, groups in self._sections.items():
            for group in groups:
                visible = (all(word in self._search_terms[group] for word in words)
                           if words else selected in {"全部", name})
                group.setVisible(visible)
                if visible:
                    shown.append(group)
        self.no_results.setVisible(not shown)
        if shown != self._shown_groups:
            self._shown_groups = shown
            self._settings_scroll.verticalScrollBar().setValue(0)
            self._settings_scroll.horizontalScrollBar().setValue(0)

    def open_section(self, name):
        self.search.clear()
        self.sections.setCurrentIndex([*self._sections, "全部"].index(name))

    def _draft_changed(self):
        self._draft_timer.start()

    def _update_dirty(self):
        if not hasattr(self, "_loaded_fields"):
            return
        try:
            values = self._form_values(validate=False)
            dirty = self._reset_pending or any(value != self._loaded_fields.get(key)
                                               for key, value in values.items())
        except (ValueError, TypeError):
            dirty = True
        self.btn_revert.setEnabled(dirty and not busy(self))
        self.btn_save.setText("保存设置" if not dirty else "保存更改")
        self.btn_save.setAccessibleDescription("有未保存的修改" if dirty else "")
        if dirty and self.notice.text().startswith("已保存"):
            self.notice.clear()
        if dirty and not self.notice.text():
            self.notice.setText("有未保存的更改")
        elif not dirty and self.notice.text() == "有未保存的更改":
            self.notice.clear()

    def _revert(self):
        if busy(self):
            return
        from dataclasses import asdict
        self._reset_pending = False
        self._restore_fields(asdict(self.cfg))
        self._shared_fields.remember()
        self._loaded_fields = self._form_values(validate=False)
        self._update_dirty()
        self.notice.setText("已撤销未保存的更改")

    def _locate_problem(self, error):
        # The invalid field may be offscreen, folded or in another category.
        text = str(error)
        if isinstance(error, json.JSONDecodeError) or "路径映射" in text:
            self.open_section("连接")
            self.mapping_section.toggle.setChecked(True)
            self.mapping_json.setChecked(True)
            target = self.input_mappings
        elif "阈值" in text:
            self.open_section("分析与 AI")
            target = self.spin_th_delete
        else:
            self.open_section("版本检索")
            target = self.release_settings.enabled
        target.setFocus()
        self._locate(target)

    def _preview_motion(self, checked):
        self.window().setProperty("reduceMotion", checked)

    def _connection_edited(self):
        self._connection_revision += 1
        self._invalidate_jf_plan()
        self.jf_plan_box.clear()
        self.notice.clear()
        if self.input_jf_server.text().strip().rstrip("/") != self.cfg.jellyfin_server.strip().rstrip("/"):
            # Never offer the old server's users for the new server.
            self.combo_user.clear()
            self.combo_user.addItem("连接后选择观看账号", "")

    # ── 第三方工具 ──
    def _refresh_ext_tools(self) -> None:
        """Do not scan disks while constructing settings or typing paths."""
        def status(field):
            return "已填写，尚未验证" if field.text().strip() else "使用时自动查找"

        self.lbl_ext_tools.setText(
            f"字幕识别：{status(self.input_whisper_tool)} · 画面修复：{status(self.input_lada_cli)}\n"
            "在对应功能页点「自动检测」可查找工具，再检测该版本支持的参数。"
        )

    # ── 媒体库数据源 ──
    def _refresh_source_hint(self) -> None:
        """显示**实际会生效**的数据来源，而不是配置里写了什么。

        用户最常踩的坑是"填了路径但文件不在那台机器上"——所以这里直接显示
        解析结果（含自动检测出来的路径），而不是复述输入框内容。
        """
        text = library_source.describe(self._pending_config())
        self.lbl_source_now.setText("数据来源预览  ·  " + text)

    def _pending_config(self):
        """把界面上还没保存的值套到配置**副本**上，用于即时预览来源解析结果。

        用副本而不是直接改 self.cfg：预览不该有副作用，否则「点开设置页没保存」
        也可能悄悄改掉内存里的配置。
        """
        import copy

        cfg = copy.copy(self.cfg)
        try:
            cfg.library_source = self.combo_source.currentData() or "auto"
            cfg.server_type = self.combo_server_kind.currentData() or "auto"
            cfg.jellyfin_db_path = self.input_db.text().strip()
            cfg.jellyfin_server = self.input_jf_server.text().strip()
            cfg.jellyfin_api_key = self.input_jf_key.text().strip()
            cfg.jellyfin_user_id = self.combo_user.currentData() or ""
        except AttributeError:  # 界面尚未建完（构造早期）时直接用原配置
            pass
        return cfg

    def _detect_library(self) -> None:
        """扫描本机常见安装位置，帮用户把库文件路径填好。"""
        found = media_server.find_local_databases()
        if not found:
            QMessageBox.information(
                self,
                "未检测到库文件",
                "在本机的常见安装位置没有找到 jellyfin.db / library.db。\n\n"
                "两种解决办法：\n"
                "· 手动「浏览」到你的库文件所在目录；\n"
                "· 或者把「数据来源」改成「服务器 API」，在下方「服务器同步」里填"
                "服务器地址与 API Key——Emby 建议用这种方式。",
            )
            return
        best = found[0]
        self.input_db.setText(str(best["path"]))
        self._refresh_source_hint()
        kind_cn = {"jellyfin": "Jellyfin", "emby": "Emby"}.get(best["kind"], "未知")
        lines = [f"✅ 已选中：{best['path']}", f"· 判定为：{kind_cn}"]
        if len(found) > 1:
            lines.append("\n本机还找到其它库文件：")
            lines += [f"· {r['path']}" for r in found[1:6]]
        lines.append("\n点「保存设置」后生效。")
        self.lbl_source_now.setText("\n".join(lines))

    def _load_users(self):
        if busy(self):
            return
        from utils.library_api import list_users

        server = self.input_jf_server.text().strip()
        key = self.input_jf_key.text().strip()
        if not server or not key:
            self._require_connection(server)

            return
        self.notice.setText("正在读取用户…")
        self._users_worker = CallWorker(lambda cancel: list_users(server, key))
        revision = self._connection_revision
        self._users_worker.result.connect(
            lambda users: self._show_users(users) if revision == self._connection_revision else None
        )
        self._users_worker.error.connect(
            lambda message: self.notice.setText("读取用户失败 · " + message)
        )
        worker = self._users_worker
        worker.finished.connect(lambda: self.notice.setText("读取已取消") if worker._stopped else None)
        if not start_task(self, worker, "读取观看用户"):
            self.notice.setText("读取未启动，请检查任务中心。")

    def _show_users(self, users):
        if not users:
            self.notice.setText("没有可选用户，已保留当前选择。")
            return
        self.notice.setText(f"已读取 {len(users)} 个用户")
        selected = self.combo_user.currentData()
        if not selected and self.input_jf_server.text().strip().rstrip("/") == self.cfg.jellyfin_server.strip().rstrip("/"):
            selected = self.cfg.jellyfin_user_id
        self.combo_user.clear()
        self.combo_user.addItem("未选择（请选择观看账号）", "")
        for user in users:
            self.combo_user.addItem(
                user["name"] + ("（管理员）" if user.get("is_admin") else ""), user["id"]
            )
        index = self.combo_user.findData(selected)
        if not selected and len(users) == 1:
            index = 1
            self.notice.setText("已选唯一账号，保存后生效")
        elif index <= 0:
            self.notice.setText(f"已读取 {len(users)} 个用户，请选择观看账号")
        self.combo_user.setCurrentIndex(max(0, index))

    def _browse(self, target: QLineEdit, title: str, pattern: str = "") -> None:
        if pattern:
            path, _ = QFileDialog.getOpenFileName(self, title, "", pattern)
        else:
            path = QFileDialog.getExistingDirectory(self, title)
        if path:
            target.setText(path)

    def _browse_dir(self, target: QLineEdit) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择目录", target.text().strip())
        if path:
            target.setText(path)

    def _browse_ffmpeg(self) -> None:
        pattern = "可执行文件 (*.exe);;所有文件 (*)" if sys.platform == "win32" else "所有文件 (*)"
        path, _ = QFileDialog.getOpenFileName(self, "选择 ffmpeg 可执行文件", "", pattern)
        if path:
            self.input_ffmpeg_path.setText(path)
            self._refresh_tool_status()

    def _apply_tool_config(self) -> None:
        """Only commit the path after the settings file was saved successfully."""
        from utils import tools

        tools.configure_tools(self.cfg.merge_ffmpeg_path, force=True)

    # ── 工具状态 / 环境自检 ──
    def _refresh_tool_status(self) -> None:
        """Preview the resolved locations without changing global tool selection."""
        from utils import tools

        draft = self.input_ffmpeg_path.text().strip()
        ffmpeg = tools.resolve_tool("ffmpeg", configured_path=draft)
        ffprobe = tools.resolve_tool("ffprobe", configured_path=draft)
        if ffmpeg:
            text = f"已定位 FFmpeg：{ffmpeg}"
            if ffprobe:
                text += f"  |  ffprobe: {ffprobe}"
            else:
                text += "  |  ⚠️ 未找到 ffprobe（扫描分集参数/损坏检测会不可用）"
        else:
            text = (
                "⚠️ 未找到 ffmpeg：视频修复 / 转码 / 分集合并的扫描将不可用。\n"
                "请点「浏览」指定 ffmpeg 可执行文件，或把 ffmpeg 放进程序目录/bin。"
            )
        if draft != self.cfg.merge_ffmpeg_path:
            text = "路径预览（未保存） · " + text
        self.lbl_tool_status.setText(text)

    def _fill_codec_combo(self, current: str) -> None:
        fill_combo(self.input_codec, ENCODERS, current)

    def _fill_hw_combo(self, current: str) -> None:
        fill_combo(self.input_hw, ACCELERATORS, current)

    _set_combo_value = staticmethod(set_combo_value)
    _combo_value = staticmethod(combo_value)

    def _autodetect_ffmpeg(self) -> None:
        from utils import tools

        found = tools.find_binary("ffmpeg")
        if not found:
            QMessageBox.warning(
                self,
                "未找到 ffmpeg",
                "程序目录、PATH 和常见安装位置里都没有找到 ffmpeg。\n"
                "请点「浏览」手动指定，或先安装 FFmpeg。",
            )
            return
        self.input_ffmpeg_path.setText(found)
        self._refresh_tool_status()
        self.notice.setText("已找到 FFmpeg，保存后生效。")

    def _probe_hardware(self) -> None:
        from utils import tools

        ffmpeg = tools.resolve_tool("ffmpeg", configured_path=self.input_ffmpeg_path.text().strip())
        if not ffmpeg:
            QMessageBox.warning(self, "未找到FFmpeg", "先指定FFmpeg路径。")
            return
        self._background(
            "检测本机编码/解码能力",
            lambda cancel: tools.probe_hardware(ffmpeg, should_stop=cancel),
            self._show_hardware,
        )

    def _run_doctor(self) -> None:
        from config import doctor

        draft = self.input_ffmpeg_path.text().strip()
        self._background(
            "环境自检",
            lambda cancel: doctor(ffmpeg_path=draft, should_stop=cancel),
            lambda info: self._show_diagnostic("\n".join(f"{key}  {value}" for key, value in info.items())),
        )

    def _refresh_backup_hint(self) -> None:
        """提示备份文件**实际**会落到哪里（不再写死"H 盘"）。"""
        from utils.merge_archive import resolve_backup_root
        from types import SimpleNamespace

        probe = SimpleNamespace(
            merge_backup_root=self.input_merge_backup.text().strip(),
            merge_original_subfolder=self.input_merge_subfolder.text().strip()
            or "_merged_originals",
        )
        try:
            actual = resolve_backup_root(probe) / probe.merge_original_subfolder
        except Exception as e:  # noqa: BLE001 — 提示失敗不应影响页面
            self.lbl_backup_hint.setText(f"备份路径解析失败: {e}")
            return
        typed = self.input_merge_backup.text().strip()
        if not typed:
            self.lbl_backup_hint.setText(
                f"实际备份位置：{actual}（未指定备份盘时自动落在数据目录下，任何机器都能用）"
            )
        else:
            self.lbl_backup_hint.setText(f"实际备份位置：{actual}")

    def _preview_theme(self) -> None:
        """选择主题时立即切换预览（不落盘，保存时才记住）。"""
        name = self.combo_theme.currentData()
        if name:
            self.theme_changed.emit(name)

    # ── AI 模型检测 ──
    def _detect_models(self) -> None:
        self._run_ai_detection(False)

    def _start_local_ai(self):
        self._run_ai_detection(True)

    def _update_ai_start(self, *args):
        from utils.local_ai import can_start_ollama

        self.btn_ai_start.setEnabled(not busy(self) and can_start_ollama(self.input_ai_url.text()))

    def _run_ai_detection(self, start):
        if busy(self):
            return
        from utils import local_ai
        from ui.services import after_stopped

        base, key = self.input_ai_url.text().strip(), self.input_ai_key.text()
        function = local_ai.start_and_detect if start else local_ai.discover_models
        self.ai_status.setText("正在启动本机服务并检测…" if start else "正在检测当前接口…")
        worker = CallWorker(lambda cancel: function(base, key=key, should_stop=cancel))
        self._service_worker = worker

        def show(result):
            if (self.input_ai_url.text().strip(), self.input_ai_key.text()) != (base, key):
                self.ai_status.setText("连接设置已改变，旧检测结果已丢弃，请重新检测。")
                return
            if result.get("cancelled"):
                self.ai_status.setText(result.get("error", "已取消检测。"))
            elif not result.get("ok"):
                text = result.get("error") or "检测未完成，请检查连接设置。"
                if local_ai.can_start_ollama(base) and result.get("kind") in {
                    "connection_refused",
                    "timeout",
                }:
                    text += " 可点击“启动本机 Ollama 并重试”。"
                self.ai_status.setText(text)
            else:
                self._show_models(result.get("models", []))

        def finished():
            if worker._stopped:
                self.ai_status.setText("已取消检测；已显式启动的服务保持后台运行。")
            after_stopped(self, self._update_ai_start)

        worker.result.connect(show)
        worker.error.connect(
            lambda _: self.ai_status.setText("AI 检测未完成，请检查接口设置后重试。")
        )
        worker.finished.connect(finished)
        start_task(self, worker, "启动本机 Ollama 并检测" if start else "检测 AI 可用模型")

    # ── Jellyfin 同步 ──
    def _invalidate_jf_plan(self, *args):
        self._jf_plan = None
        self.btn_jf_clean.setEnabled(False)

    def _scan_jellyfin(self):
        if busy(self):
            return
        from workers.jellyfin_sync import JellyfinScanWorker

        server, key = self.input_jf_server.text().strip(), self.input_jf_key.text().strip()
        if not server or not key:
            self._require_connection(server)
            return
        self._jf_scan = JellyfinScanWorker(server, key)
        revision = self._connection_revision
        self._invalidate_jf_plan()
        self.jf_plan_box.setPlainText("正在扫描标签…")
        self._jf_scan.finished.connect(
            lambda data: self._show_jf_plan(data) if revision == self._connection_revision else None
        )
        if not start_task(self, self._jf_scan, "扫描服务器标签清洗计划"):
            self.jf_plan_box.setPlainText("扫描未启动，请检查任务中心后重试。")

    def _show_jf_plan(self, data):
        if data.get("error") or data.get("cancelled"):
            self._invalidate_jf_plan()
            self.jf_plan_box.setPlainText(str(data.get("error") or "已取消"))
            return
        self._jf_plan = data.get("plan") or []
        self.jf_plan_box.setPlainText(
            "\n".join(
                str(row.get("name") or row.get("item_id"))
                + " | "
                + str(row.get("path", ""))
                + "\n移除："
                + ", ".join(str(token) for token in row.get("removed", []))
                for row in self._jf_plan
            )
            or "未发现需要清洗的标签。"
        )
        self.btn_jf_clean.setEnabled(bool(self._jf_plan))

    def _require_connection(self, server):
        self.notice.setText("请先填写服务器地址和 API Key")
        (self.input_jf_key if server else self.input_jf_server).setFocus()

    def _test_jellyfin(self) -> None:
        from utils import jellyfin_api, library_api

        server, key = self.input_jf_server.text().strip(), self.input_jf_key.text().strip()
        if not server or not key:
            self._require_connection(server)
            return
        revision = self._connection_revision

        def probe(cancel):
            ok, detail = jellyfin_api.ping(server, key)
            if not ok or cancel():
                return {"ok": False, "message": str(detail)}
            try:
                users = library_api.list_users(server, key)
            except (OSError, ValueError, library_api.LibraryApiError) as exc:
                return {"ok": False, "connected": True, "message": str(exc)}
            return {"ok": True, "message": str(detail), "users": users}

        def result(data):
            if revision != self._connection_revision:
                return
            if data["ok"]:
                self._show_users(data["users"])
                self.lbl_source_now.setText("连接成功 · " + data["message"])
            else:
                self.notice.setText("已连接，读取用户失败" if data.get("connected") else "连接失败，详情见数据来源预览")
                self.lbl_source_now.setText(data["message"])

        self.notice.setText("正在连接并读取账号…")
        self._background("连接并读取观看账号", probe, result)

    def _clean_jellyfin(self) -> None:
        if busy(self, mutating=True):
            return
        if not self._jf_plan:
            QMessageBox.information(self, "先审阅清洗计划", "先执行只读扫描，确认具体移除项。")
            return
        from ui.widgets import ScrollableListDialog
        plan = self._jf_plan
        if not ScrollableListDialog.ask(
                self, title="确认服务器清洗计划", headline=f"即将清洗 {len(plan)} 项并刷新媒体库",
                lines=self.jf_plan_box.toPlainText().splitlines(), notes="执行前备份原始标签。",
                ok_text="确认清洗"):
            return
        if self._jf_plan is not plan or busy(self, mutating=True):
            return
        server = self.input_jf_server.text().strip()
        key = self.input_jf_key.text().strip()
        if not server or not key:
            QMessageBox.warning(self, "未配置", "请先填写服务器地址与 API Key，并保存设置。")
            return
        if getattr(self, "_jf_worker", None) and self._jf_worker.isRunning():
            return
        self.btn_jf_clean.setEnabled(False)
        self._jf_msgs = []
        from workers.jellyfin_sync import JellyfinCleanWorker

        self._jf_worker = JellyfinCleanWorker(server, key, dirty_plan=list(self._jf_plan))
        self._jf_worker.log.connect(self._jf_msgs.append)
        self._jf_worker.finished.connect(self._on_jf_done)
        if not start_task(self, self._jf_worker, mutating=True):
            self.btn_jf_clean.setEnabled(bool(self._jf_plan))
            return
        self._invalidate_jf_plan()
        self.jf_plan_box.setPlainText("正在清洗，请在任务中心查看进度。")

    def _on_jf_done(self, data: dict) -> None:
        self._invalidate_jf_plan()
        self.jf_plan_box.clear()
        if data.get("cancelled"):
            QMessageBox.warning(self, "清洗已取消",
                                f"已清洗 {data.get('cleaned', 0)} 项。请核对已处理的项目后重新扫描。")
            return
        if data.get("error"):
            QMessageBox.warning(self, "同步失败", data["error"])
            return
        if data.get("empty"):
            QMessageBox.information(self, "同步完成", "未发现脏前缀标签，无需清洗。")
            return
        msgs = "\n".join(getattr(self, "_jf_msgs", []))
        backup = data.get("backup") or ""
        QMessageBox.information(
            self,
            "同步完成",
            f"扫描 {data['scanned']} 条，清洗 {data['cleaned']} 条。\n"
            f"原始标签已备份：\n{backup}\n\n可用「恢复上次清洗备份」回滚。\n\n{msgs}",
        )

    def _restore_jellyfin(self) -> None:
        if busy(self, mutating=True):
            return
        server = self.input_jf_server.text().strip()
        key = self.input_jf_key.text().strip()
        if not server or not key:
            QMessageBox.warning(self, "未配置", "请先填写服务器地址与 API Key。")
            return
        from workers.jellyfin_sync import JellyfinRestoreWorker, latest_backup_path

        backup = latest_backup_path(server)
        if not backup:
            QMessageBox.warning(
                self, "无备份", "data/ 下没有找到清洗备份（jellyfin_clean_backup_*.json）。"
            )
            return
        if getattr(self, "_jf_restore", None) and self._jf_restore.isRunning():
            return
        ans = QMessageBox.question(
            self, "确认恢复", f"将从备份恢复以下文件里的原始标签：\n{backup}\n\n确定恢复吗？"
        )
        if ans != QMessageBox.Yes:
            return
        self.btn_jf_restore.setEnabled(False)
        self._jf_msgs = []
        self._jf_restore = JellyfinRestoreWorker(server, key, backup)
        self._jf_restore.log.connect(self._jf_msgs.append)
        self._jf_restore.finished.connect(self._on_jf_restore_done)
        if not start_task(self, self._jf_restore, mutating=True):
            self.btn_jf_restore.setEnabled(True)
            return
        self._invalidate_jf_plan()
        self.jf_plan_box.clear()

    def _on_jf_restore_done(self, data: dict) -> None:
        self.btn_jf_restore.setEnabled(True)
        if data.get("cancelled"):
            QMessageBox.warning(self, "恢复已取消", f"已恢复 {data.get('restored', 0)} 项。")
            return
        if data.get("error"):
            QMessageBox.warning(self, "恢复失败", data["error"])
            return
        msgs = "\n".join(getattr(self, "_jf_msgs", []))
        QMessageBox.information(
            self, "恢复完成", f"已恢复 {data['restored']} 条原始标签。\n\n{msgs}"
        )

    def _form_values(self, *, validate=True):
        """Read a draft. Comparing form values also avoids writing back clamped widget defaults."""
        mappings = json.loads(self.input_mappings.toPlainText() or "[]")
        if validate:
            if not isinstance(mappings, list):
                raise ValueError("路径映射应为 JSON 数组。")
            for index, row in enumerate(mappings, 1):
                for key, label in (("remote", "服务器目录"), ("local", "本机目录")):
                    value = row.get(key) if isinstance(row, dict) else None
                    if not isinstance(value, str) or not value.strip():
                        raise ValueError(f"路径映射第 {index} 行的{label}必须是非空文本。")
                    row[key] = value.strip()
            if self.spin_th_delete.value() >= self.spin_th_keep.value():
                raise ValueError("建议删除阈值必须低于可能喜欢阈值")
        values = (self.release_settings.validated_values() if validate
                  else self.release_settings.values())
        values["jellyfin_user_id"] = self.combo_user.currentData() or ""
        values["library_path_mappings"] = mappings
        values["merge_ffmpeg_path"] = self.input_ffmpeg_path.text().strip()
        values["library_source"] = self.combo_source.currentData() or "auto"
        values["server_type"] = self.combo_server_kind.currentData() or "auto"
        values["jellyfin_db_path"] = self.input_db.text()
        values["jellyfin_data_dir"] = self.input_data.text()
        values["exclude_path_keywords"] = [
            k.strip() for k in self.input_exclude.text().split(",") if k.strip()
        ]
        values["score_th_keep"] = self.spin_th_keep.value()
        values["score_th_delete"] = self.spin_th_delete.value()
        values["uncensored_keywords"] = [
            kw.strip() for kw in self.keywords_edit.toPlainText().split("\n") if kw.strip()
        ]
        values["subtitle_extensions"] = [
            e.strip() for e in self.input_subs.text().split(",") if e.strip()
        ]
        values["video_extensions"] = [
            e.strip() for e in self.input_vids.text().split(",") if e.strip()
        ]
        values["min_video_size_mb"] = self.spin_min.value()
        # input_codec / input_hw 是 QComboBox（可编辑），必须取 currentData()
        # 而不是 .text() —— data 为 "" 表示"自动"，文本只是显示。
        values["ffmpeg_gpu_codec"] = self._combo_value(self.input_codec)
        values["ffmpeg_hardware_accel"] = self._combo_value(self.input_hw)
        values["transcode_crf"] = self.spin_crf.value()
        values["restored_suffix_marker"] = self.input_marker.text()
        values["sync_uncensored_tags"] = self.chk_sync_tags.isChecked()
        # 保存分集合并设置
        values["merge_output_container"] = self.combo_merge_container.currentData() or "mp4"
        # 留空表示"自动落到数据目录下的 backups/"，不能塞一个本机可能不存在的盘符
        values["merge_backup_root"] = self.input_merge_backup.text().strip()
        values["whisper_tool_path"] = self.input_whisper_tool.text().strip()
        values["lada_cli_path"] = self.input_lada_cli.text().strip()
        values["yj_cli"] = self.input_yj_cli.text().strip()
        values["yj_catalogue"] = self.input_yj_catalogue.text().strip()
        values["merge_original_subfolder"] = (
            self.input_merge_subfolder.text().strip() or "_merged_originals"
        )
        values["merge_rename_to_number"] = self.check_merge_rename.isChecked()
        values["merge_max_parts"] = self.spin_merge_max_parts.value()
        values["merge_min_part_seconds"] = self.spin_merge_min_part.value()
        values["merge_timeout_per_file"] = self.spin_merge_timeout.value()
        values["merge_dup_frame_count"] = self.spin_merge_dup_frames.value()
        values["merge_dup_hash_distance"] = self.spin_merge_dup_distance.value()
        values["merge_dup_sim_threshold"] = self.spin_merge_dup_sim.value()
        # 保存 阈值 + 增强匹配 + 引擎
        values["enhance_match"] = self.check_enhance.isChecked()
        values["engine"] = self.combo_engine.currentData() or "v2"
        # 保存 AI 配置
        values["ai_enabled"] = self.ai_enabled.isChecked()
        values["ai_base_url"] = self.input_ai_url.text().strip()
        values["ai_model"] = self.input_ai_model.text().strip()
        values["ai_key"] = self.input_ai_key.text()
        # 保存 Jellyfin 同步配置
        values["jellyfin_server"] = self.input_jf_server.text().strip()
        values["jellyfin_api_key"] = self.input_jf_key.text().strip()
        # 保存主题
        selected_theme = self.combo_theme.currentData()
        if selected_theme:
            values["theme"] = selected_theme
        values["reduce_motion"] = self.reduce_motion.isChecked()
        return values

    def _save_and_continue(self):
        if self.combo_user.count() > 1 and not self.combo_user.currentData() and self.combo_source.currentData() != "db":
            self.notice.setText("请选择本次要分析的观看账号")
            self.combo_user.setFocus()
            return
        if self.combo_source.currentData() == "api" and not (
            self.input_jf_server.text().strip() and self.input_jf_key.text().strip()
        ):
            self._require_connection(self.input_jf_server.text().strip())
            return
        proceed = getattr(self.window(), "choose_library_scope", None)
        if self._save() and callable(proceed):
            proceed()

    def _save(self):
        if busy(self):
            return
        self._sync_external_fields()
        try:
            values = self._form_values()
        except (ValueError, TypeError) as exc:
            self._locate_problem(exc)
            QMessageBox.warning(self, "设置未保存", str(exc))
            return

        # Other pages can save independently. Merge only fields the user edited
        # here. On write failure restore the shared object, retaining the draft.
        changes = {
            name: value for name, value in values.items()
            if (self._reset_pending or value != self._loaded_fields.get(name))
            and value != getattr(self.cfg, name)
        }
        previous = {name: getattr(self.cfg, name) for name in changes}
        vars(self.cfg).update(changes)
        try:
            self.cfg.save()
        except (OSError, ValueError, TypeError) as exc:
            vars(self.cfg).update(previous)
            QMessageBox.warning(self, "设置未保存", str(exc))
            return

        self._reset_pending = False
        self._shared_fields.remember()
        self._loaded_fields = values
        if "library_path_mappings" in changes:
            self.input_mappings.setPlainText(json.dumps(
                values["library_path_mappings"], ensure_ascii=False, indent=2
            ))
        if "merge_ffmpeg_path" in changes:
            self._apply_tool_config()
            self._refresh_tool_status()
        self._refresh_backup_hint()
        self.config_changed.emit()
        # Appearance is already previewed on the window. A data refresh would
        # discard reviewed plans and local tool parameters unrelated to styling.
        if changes.keys() - {"theme", "reduce_motion"}:
            events.config_changed.emit()
        self._update_dirty()
        self.notice.setText("已保存设置" if changes else "设置已保存，没有新改动")
        return True

    def _confirm_reset(self):
        if QMessageBox.question(
            self, "恢复全部默认值", "将重置所有分类中的设置，包括连接信息和未保存的修改。"
            "点击「保存设置」后才会写入磁盘。继续吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) == QMessageBox.Yes:
            self._reset()

    def _reset(self) -> None:
        if busy(self):
            return
        from config import DEFAULT_CONFIG

        self._reset_pending = True
        self._restore_fields(DEFAULT_CONFIG)
        self.notice.setText("已恢复默认值，尚未保存。")

    def _restore_fields(self, values):
        self.input_mappings.setPlainText(json.dumps(values["library_path_mappings"], ensure_ascii=False, indent=2))
        self.reduce_motion.setChecked(values["reduce_motion"])
        theme_idx = self.combo_theme.findData(values["theme"])
        if theme_idx >= 0:
            self.combo_theme.setCurrentIndex(theme_idx)
        si = self.combo_source.findData(values["library_source"])
        if si >= 0:
            self.combo_source.setCurrentIndex(si)
        ki = self.combo_server_kind.findData(values["server_type"])
        if ki >= 0:
            self.combo_server_kind.setCurrentIndex(ki)
        self.input_db.setText(values["jellyfin_db_path"])
        self.input_data.setText(values["jellyfin_data_dir"])
        self.input_exclude.setText(", ".join(values["exclude_path_keywords"]))
        self.spin_th_keep.setValue(values["score_th_keep"])
        self.spin_th_delete.setValue(values["score_th_delete"])
        self.check_enhance.setChecked(values["enhance_match"])
        ei = self.combo_engine.findData(values["engine"])
        if ei >= 0:
            self.combo_engine.setCurrentIndex(ei)
        self.ai_enabled.setChecked(values["ai_enabled"])
        self.input_ai_url.setText(values["ai_base_url"])
        self.input_ai_model.setText(values["ai_model"])
        self.input_ai_key.setText(values["ai_key"])
        self.keywords_edit.setPlainText("\n".join(values["uncensored_keywords"]))
        self.input_subs.setText(", ".join(values["subtitle_extensions"]))
        self.input_vids.setText(", ".join(values["video_extensions"]))
        self.spin_min.setValue(values["min_video_size_mb"])
        self._set_combo_value(self.input_codec, values["ffmpeg_gpu_codec"])
        self._set_combo_value(self.input_hw, values["ffmpeg_hardware_accel"])
        self.input_ffmpeg_path.setText(values["merge_ffmpeg_path"])
        self._refresh_tool_status()
        self.spin_crf.setValue(values["transcode_crf"])
        self.input_marker.setText(values["restored_suffix_marker"])
        self.chk_sync_tags.setChecked(values["sync_uncensored_tags"])
        self.combo_merge_container.setCurrentIndex(
            self.combo_merge_container.findData(values["merge_output_container"])
        )
        self.input_merge_backup.setText(values["merge_backup_root"])
        self.input_whisper_tool.setText(values["whisper_tool_path"])
        self.input_lada_cli.setText(values["lada_cli_path"])
        self.input_yj_cli.setText(values["yj_cli"])
        self.input_yj_catalogue.setText(values["yj_catalogue"])
        self.input_merge_subfolder.setText(values["merge_original_subfolder"])
        self.check_merge_rename.setChecked(values["merge_rename_to_number"])
        self.spin_merge_max_parts.setValue(values["merge_max_parts"])
        self.spin_merge_min_part.setValue(values["merge_min_part_seconds"])
        self.spin_merge_timeout.setValue(values["merge_timeout_per_file"])
        self.spin_merge_dup_frames.setValue(values["merge_dup_frame_count"])
        self.spin_merge_dup_distance.setValue(values["merge_dup_hash_distance"])
        self.spin_merge_dup_sim.setValue(values["merge_dup_sim_threshold"])
        self.input_jf_server.setText(values["jellyfin_server"])
        self.input_jf_key.setText(values["jellyfin_api_key"])
        set_combo_value(self.combo_user, values["jellyfin_user_id"])
        for key in self.release_settings.values():
            self.release_settings._set_one(key, values[key])

    def _background(self, title, function, result):
        if busy(self):
            return
        self._service_worker = CallWorker(function)
        self._service_worker.result.connect(result)
        self._service_worker.error.connect(lambda message: self.notice.setText(title + "失败 · " + message))
        worker = self._service_worker
        worker.finished.connect(lambda: self.notice.setText(title + "已取消") if worker._stopped else None)
        if not start_task(self, worker, title):
            self.notice.setText(title + "未启动，请检查任务中心。")

    def _show_diagnostic(self, text):
        self.diagnostic.setPlainText(text)
        self.diagnostic.show()
        self.notice.setText("检测结果已更新")
        self._settings_scroll.ensureWidgetVisible(self.diagnostic)

    def _show_hardware(self, info):
        if info.get("cancelled"):
            return
        if info.get("error") or not info.get("encoders"):
            QMessageBox.warning(self, "未验证到可用编码器", info.get("error") or "请核对 FFmpeg 路径。")
            return
        self._fill_codec_combo(info.get("recommended_encoder", ""))
        self._fill_hw_combo(info.get("recommended_hwaccel", ""))
        self._show_diagnostic(
            "可用编码器："
            + ", ".join(info.get("encoders", []))
            + "\n已验证的 H.264 硬解："
            + (", ".join(info.get("hwaccels", [])) or "无通过项，使用软件解码")
            + "\n点击保存设置后生效。",
        )

    def _show_models(self, names):
        if not names:
            self.ai_status.setText(
                "服务在线，但模型列表为空；未下载或加载模型。请在服务端准备模型或检查访问权限。"
            )
            return
        current = self.input_ai_model.text()
        text = "服务在线，可用模型：" + ", ".join(names)
        if current and current not in names:
            text += "。当前填写的模型不在列表中；已保留编辑值，请选择以上可用模型后保存。"
        elif not current:
            self.input_ai_model.setText(names[0])
            text += "。已填入第一个可用模型，保存后生效。"
        self.ai_status.setText(text)

    def shutdown(self):
        from ui.services import stop_page

        stop_page(self)

    def _mapping_rows(self):
        return [
            {
                "remote": self.mapping_table.item(row, 0).text().strip(),
                "local": self.mapping_table.item(row, 1).text().strip(),
            }
            for row in range(self.mapping_table.rowCount())
        ]

    def _add_mapping(self):
        row = self.mapping_table.rowCount()
        self.mapping_table.blockSignals(True)
        self.mapping_table.insertRow(row)
        for col in (0, 1):
            self.mapping_table.setItem(row, col, QTableWidgetItem(""))
        self.mapping_table.blockSignals(False)
        self.mapping_table.selectRow(row)
        self._export_mapping_json()

    def _remove_mappings(self):
        if not self.mapping_table.selectedItems():
            self.notice.setText("请选择要删除的映射行")
            return
        for row in sorted(
            {item.row() for item in self.mapping_table.selectedItems()}, reverse=True
        ):
            self.mapping_table.removeRow(row)
        self._export_mapping_json()

    def _choose_mapping_local(self):
        row = self.mapping_table.currentRow()
        current = self.mapping_table.item(row, 1).text() if row >= 0 else ""
        path = QFileDialog.getExistingDirectory(self, "选择本机挂载目录", current)
        if path:
            if row < 0:
                self._add_mapping()
                row = self.mapping_table.rowCount() - 1
            self.mapping_table.item(row, 1).setText(path)

    def _export_mapping_json(self, *args):
        self.input_mappings.blockSignals(True)
        self.input_mappings.setPlainText(
            json.dumps(self._mapping_rows(), ensure_ascii=False, indent=2)
        )
        self.input_mappings.blockSignals(False)

    def _import_mapping_json(self):
        try:
            rows = json.loads(self.input_mappings.toPlainText() or "[]")
            if not isinstance(rows, list) or any(
                not isinstance(row, dict)
                or not isinstance(row.get("remote"), str)
                or not isinstance(row.get("local"), str)
                for row in rows
            ):
                return
        except ValueError:
            return
        self.mapping_table.blockSignals(True)
        self.mapping_table.setRowCount(len(rows))
        for row, mapping in enumerate(rows):
            for col, key in enumerate(("remote", "local")):
                self.mapping_table.setItem(row, col, QTableWidgetItem(mapping[key]))
        self.mapping_table.blockSignals(False)
