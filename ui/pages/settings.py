"""设置页面 — 配置管理。"""

from __future__ import annotations
from ui.services import busy, start_task, events

import sys
import json
from ui.services import CallWorker

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QLineEdit,
    QSpinBox,
    QTextEdit,
    QGroupBox,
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
from utils import library_source, media_server


class SettingsPage(QWidget):
    """全局配置页面。"""

    theme_changed = Signal(str)  # 用户切换主题时发射
    config_changed = Signal()

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._jf_plan = None
        self._setup_ui()

    def _setup_ui(self) -> None:
        # 滚动区域
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; }")

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(16)

        title = QLabel("设置")
        title.setProperty("cssClass", "page-title")
        layout.addWidget(title)

        # ── 外观设置 ──
        look_group = QGroupBox("外观主题")
        lg = QVBoxLayout(look_group)
        theme_row = QHBoxLayout()
        theme_row.addWidget(QLabel("界面主题:"))
        self.combo_theme = QComboBox()
        for name in theme.theme_names():
            self.combo_theme.addItem(theme.THEMES[name]["name"], name)
        idx = self.combo_theme.findData(self.cfg.theme)
        if idx >= 0:
            self.combo_theme.setCurrentIndex(idx)
        # 选择即预览（切换主题可随时保存）
        self.combo_theme.currentIndexChanged.connect(self._preview_theme)
        theme_row.addWidget(self.combo_theme)
        theme_row.addStretch()
        lg.addLayout(theme_row)

        apply_hint = QLabel("选择后立即预览，点击底部「保存设置」生效并记住。")
        apply_hint.setProperty("cssClass", "subtitle")
        lg.addWidget(apply_hint)
        layout.addWidget(look_group)

        # ── 媒体库数据源 ──
        path_group = QGroupBox("媒体库数据源（Jellyfin / Emby）")
        pg = QVBoxLayout(path_group)

        r0 = QHBoxLayout()
        r0.addWidget(QLabel("数据来源:"))
        self.combo_source = QComboBox()
        for value, label, tip in library_source.SOURCE_CHOICES:
            self.combo_source.addItem(label, value)
            self.combo_source.setItemData(self.combo_source.count() - 1, tip, Qt.ToolTipRole)
        idx = self.combo_source.findData(library_source.normalize_source(self.cfg.library_source))
        if idx >= 0:
            self.combo_source.setCurrentIndex(idx)
        self.combo_source.currentIndexChanged.connect(lambda _=0: self._refresh_source_hint())
        r0.addWidget(self.combo_source)
        r0.addSpacing(16)
        r0.addWidget(QLabel("服务端类型:"))
        self.combo_server_kind = QComboBox()
        for value, label in media_server.KIND_CHOICES:
            self.combo_server_kind.addItem(label, value)
        kidx = self.combo_server_kind.findData(media_server.normalize_kind(self.cfg.server_type))
        if kidx >= 0:
            self.combo_server_kind.setCurrentIndex(kidx)
        r0.addWidget(self.combo_server_kind)
        r0.addStretch()
        pg.addLayout(r0)

        r1 = QHBoxLayout()
        r1.addWidget(QLabel("数据库路径:"))
        self.input_db = QLineEdit(self.cfg.jellyfin_db_path)
        self.input_db.setPlaceholderText("留空 = 自动检测（Jellyfin / Emby 的常见安装位置都会扫）")
        r1.addWidget(self.input_db)
        b1 = QPushButton("浏览")
        b1.clicked.connect(
            lambda: self._browse(
                self.input_db, "选择 jellyfin.db / library.db", "SQLite (*.db);;*.*"
            )
        )
        r1.addWidget(b1)
        self.btn_detect_db = QPushButton("自动检测")
        self.btn_detect_db.clicked.connect(self._detect_library)
        r1.addWidget(self.btn_detect_db)
        pg.addLayout(r1)

        r2 = QHBoxLayout()
        r2.addWidget(QLabel("数据目录:"))
        self.input_data = QLineEdit(self.cfg.jellyfin_data_dir)
        r2.addWidget(self.input_data)
        b2 = QPushButton("浏览")
        b2.clicked.connect(lambda: self._browse(self.input_data, "选择 data 目录"))
        r2.addWidget(b2)
        pg.addLayout(r2)

        self.lbl_source_now = QLabel("")
        self.lbl_source_now.setProperty("cssClass", "subtitle")
        self.lbl_source_now.setWordWrap(True)
        pg.addWidget(self.lbl_source_now)
        user_row = QHBoxLayout()
        user_row.addWidget(QLabel("观看用户："))
        self.combo_user = QComboBox()
        self.combo_user.addItem("未选择（多用户必须选择）", "")
        if self.cfg.jellyfin_user_id:
            self.combo_user.addItem(self.cfg.jellyfin_user_id, self.cfg.jellyfin_user_id)
            self.combo_user.setCurrentIndex(1)
        user_row.addWidget(self.combo_user, 1)
        self.btn_users = QPushButton("读取服务器用户")
        self.btn_users.clicked.connect(self._load_users)
        user_row.addWidget(self.btn_users)
        pg.addLayout(user_row)
        mapping_label = QLabel("媒体路径映射：把服务器路径对应到本机目录，远程库才能处理本地文件。")
        mapping_label.setWordWrap(True)
        pg.addWidget(mapping_label)
        self.mapping_table = QTableWidget(0, 2)
        self.mapping_table.setHorizontalHeaderLabels(["服务器目录", "本机目录"])
        self.mapping_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.mapping_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.mapping_table.setMaximumHeight(155)
        self.mapping_table.verticalHeader().hide()
        pg.addWidget(self.mapping_table)
        mapping_actions = QHBoxLayout()
        for text, callback in [
            ("添加映射", self._add_mapping),
            ("删除选中", self._remove_mappings),
            ("选择本机目录…", self._choose_mapping_local),
        ]:
            button = QPushButton(text)
            button.clicked.connect(callback)
            mapping_actions.addWidget(button)
        pg.addLayout(mapping_actions)
        advanced = QPushButton("高级：JSON 导入 / 导出")
        advanced.setCheckable(True)
        pg.addWidget(advanced)
        self.input_mappings = QTextEdit()
        self.input_mappings.setMaximumHeight(100)
        # 示例路径用显而易见的假路径（CI 的守卫会拒绝真机盘符）
        self.input_mappings.setPlaceholderText(
            json.dumps([{"remote": "/media/movies", "local": r"C:\Media"}], ensure_ascii=False)
        )
        self.input_mappings.setPlainText(
            json.dumps(self.cfg.library_path_mappings, ensure_ascii=False, indent=2)
        )
        self.input_mappings.hide()
        advanced.toggled.connect(self.input_mappings.setVisible)
        pg.addWidget(self.input_mappings)
        self.input_mappings.textChanged.connect(self._import_mapping_json)
        self.mapping_table.itemChanged.connect(self._export_mapping_json)
        self._import_mapping_json()

        r2b = QHBoxLayout()
        r2b.addWidget(QLabel("清理排除目录关键词(逗号分隔):"))
        self.input_exclude = QLineEdit(", ".join(self.cfg.exclude_path_keywords))
        r2b.addWidget(self.input_exclude)
        pg.addLayout(r2b)

        layout.addWidget(path_group)

        # ── 评分阈值 ──
        th_group = QGroupBox("智能评分阈值")
        th_box = QVBoxLayout(th_group)
        th_row = QHBoxLayout()
        th_row.addWidget(QLabel("「可能喜欢」命中度 ≥ %:"))
        self.spin_th_keep = QSpinBox()
        self.spin_th_keep.setRange(40, 100)
        self.spin_th_keep.setValue(self.cfg.score_th_keep)
        th_row.addWidget(self.spin_th_keep)
        th_row.addSpacing(16)
        th_row.addWidget(QLabel("「建议删除」命中度 ≤ %:"))
        self.spin_th_delete = QSpinBox()
        self.spin_th_delete.setRange(5, 50)
        self.spin_th_delete.setValue(self.cfg.score_th_delete)
        th_row.addWidget(self.spin_th_delete)
        th_row.addStretch()
        th_box.addLayout(th_row)
        th_hint = QLabel(
            '命中度 = 作品内容特征命中你"喜欢史"的比例。阈值越激进，建议删除越多、待复核越少。'
        )
        th_hint.setProperty("cssClass", "subtitle")
        th_box.addWidget(th_hint)
        layout.addWidget(th_group)

        # ── 增强匹配开关 ──
        enh_group = QGroupBox("增强匹配（可对比优化前后）")
        enh_box = QVBoxLayout(enh_group)
        self.check_enhance = QCheckBox("启用：相似锚点 + 题材共现 + AI 语义注入 + 反馈循环")
        self.check_enhance.setChecked(self.cfg.enhance_match)
        enh_box.addWidget(self.check_enhance)

        eng_row = QHBoxLayout()
        eng_row.addWidget(QLabel("评分引擎:"))
        self.combo_engine = QComboBox()
        self.combo_engine.addItem("v2 · 分桶画像+置信度加权+邻域传播（推荐，更准）", "v2")
        self.combo_engine.addItem("v1 · 基础命中度（保留用于对比）", "v1")
        idx = self.combo_engine.findData(self.cfg.engine)
        if idx >= 0:
            self.combo_engine.setCurrentIndex(idx)
        eng_row.addWidget(self.combo_engine)
        eng_row.addStretch()
        enh_box.addLayout(eng_row)

        enh_hint = QLabel(
            "开着时：评分额外叠加「与你喜欢作品的整体相似(锚点) + 你常用题材组合的共现」，"
            "并自动用 AI 提炼的语义标签参与命中；你打标后的反馈立即重排融入画像。\n"
            "关掉后：评分退回仅基于基础命中度（不含上述增强）。\n"
            "方便你开/关各跑一次对比优化前后的准确度。"
        )
        enh_hint.setProperty("cssClass", "subtitle")
        enh_hint.setWordWrap(True)
        enh_box.addWidget(enh_hint)
        layout.addWidget(enh_group)

        # ── 本地 AI 二次校验 ──
        ai_group = QGroupBox("本地 AI 二次校验（可选）")
        aib = QVBoxLayout(ai_group)
        ar1 = QHBoxLayout()
        self.ai_enabled = QCheckBox("启用（用本地 LLM 复核删除候选 / 生成画像深度报告）")
        self.ai_enabled.setChecked(self.cfg.ai_enabled)
        ar1.addWidget(self.ai_enabled)
        ar1.addStretch()
        aib.addLayout(ar1)
        ar2 = QHBoxLayout()
        ar2.addWidget(QLabel("接口地址:"))
        self.input_ai_url = QLineEdit(self.cfg.ai_base_url)
        ar2.addWidget(self.input_ai_url, 1)
        ar2.addWidget(QLabel("模型:"))
        self.input_ai_model = QLineEdit(self.cfg.ai_model)
        self.input_ai_model.setFixedWidth(200)
        ar2.addWidget(self.input_ai_model)
        self.btn_ai_detect = QPushButton("🔎 检测可用模型")
        self.btn_ai_detect.setToolTip(
            "按当前接口地址读取 OpenAI 兼容模型列表或 Ollama 原生模型列表；"
            "使用当前填写的 API Key，不会下载或加载模型。"
        )
        self.btn_ai_detect.clicked.connect(self._detect_models)
        ar2.addWidget(self.btn_ai_detect)
        aib.addLayout(ar2)
        ar3 = QHBoxLayout()
        ar3.addWidget(QLabel("API Key(可选, Ollama留空):"))
        self.input_ai_key = QLineEdit(self.cfg.ai_key)
        self.input_ai_key.setEchoMode(QLineEdit.Password)
        ar3.addWidget(self.input_ai_key, 1)
        aib.addLayout(ar3)
        ar4 = QHBoxLayout()
        self.btn_ai_start = QPushButton("启动本机 Ollama 并重试")
        self.btn_ai_start.setToolTip(
            "仅启动已安装且配置为本机默认端口的 Ollama 服务；不下载或运行模型。"
        )
        self.btn_ai_start.clicked.connect(self._start_local_ai)
        ar4.addWidget(self.btn_ai_start)
        self.ai_status = QLabel("点击检测读取服务状态；修改接口地址后无需先保存。")
        self.ai_status.setTextFormat(Qt.PlainText)
        self.ai_status.setWordWrap(True)
        ar4.addWidget(self.ai_status, 1)
        aib.addLayout(ar4)
        self.input_ai_url.textChanged.connect(self._update_ai_start)
        self._update_ai_start()
        ai_hint = QLabel(
            "使用 OpenAI 兼容接口调用本地模型（如 Ollama: http://localhost:11434/v1）。未启用或连不上时，规则结果照常可用。"
        )
        ai_hint.setProperty("cssClass", "subtitle")
        ai_hint.setWordWrap(True)
        aib.addWidget(ai_hint)
        layout.addWidget(ai_group)

        # ── 无码关键词 ──
        kw_group = QGroupBox("无码检测关键词（每行一个）")
        kw_lay = QVBoxLayout(kw_group)
        self.keywords_edit = QTextEdit()
        self.keywords_edit.setPlainText("\n".join(self.cfg.uncensored_keywords))
        self.keywords_edit.setMaximumHeight(180)
        kw_lay.addWidget(self.keywords_edit)
        layout.addWidget(kw_group)

        # ── 字幕/视频格式 ──
        fmt_group = QGroupBox("格式设置")
        fmt_lay = QVBoxLayout(fmt_group)

        r3 = QHBoxLayout()
        r3.addWidget(QLabel("字幕扩展名 (逗号分隔):"))
        self.input_subs = QLineEdit(", ".join(self.cfg.subtitle_extensions))
        r3.addWidget(self.input_subs)
        fmt_lay.addLayout(r3)

        r4 = QHBoxLayout()
        r4.addWidget(QLabel("视频扩展名 (逗号分隔):"))
        self.input_vids = QLineEdit(", ".join(self.cfg.video_extensions))
        r4.addWidget(self.input_vids)
        fmt_lay.addLayout(r4)

        r5 = QHBoxLayout()
        r5.addWidget(QLabel("最小视频大小 (MB):"))
        self.spin_min = QSpinBox()
        self.spin_min.setRange(0, 10240)
        self.spin_min.setValue(self.cfg.min_video_size_mb)
        r5.addWidget(self.spin_min)
        r5.addStretch()
        fmt_lay.addLayout(r5)

        layout.addWidget(fmt_group)

        # ── FFmpeg 设置 ──
        ff_group = QGroupBox("FFmpeg 转码设置")
        ff_lay = QVBoxLayout(ff_group)

        r5b = QHBoxLayout()
        r5b.addWidget(QLabel("ffmpeg 路径:"))
        self.input_ffmpeg_path = QLineEdit(self.cfg.merge_ffmpeg_path)
        self.input_ffmpeg_path.setPlaceholderText(
            "留空 = 自动查找（程序目录 / PATH / 常见安装位置）"
        )
        r5b.addWidget(self.input_ffmpeg_path, 1)
        b_ff = QPushButton("浏览")
        b_ff.clicked.connect(self._browse_ffmpeg)
        r5b.addWidget(b_ff)
        b_ff_auto = QPushButton("自动检测")
        b_ff_auto.clicked.connect(self._autodetect_ffmpeg)
        r5b.addWidget(b_ff_auto)
        ff_lay.addLayout(r5b)

        # 显示当前**实际生效**的工具路径（不是配置里写了什么）
        self.lbl_tool_status = QLabel("")
        self.lbl_tool_status.setProperty("cssClass", "subtitle")
        self.lbl_tool_status.setWordWrap(True)
        ff_lay.addWidget(self.lbl_tool_status)
        self._refresh_tool_status()

        r6 = QHBoxLayout()
        r6.addWidget(QLabel("GPU 编码器:"))
        self.input_codec = QComboBox()
        self.input_codec.setEditable(True)
        self._fill_codec_combo(self.cfg.ffmpeg_gpu_codec)
        r6.addWidget(self.input_codec, 1)
        r6.addWidget(QLabel("硬解:"))
        self.input_hw = QComboBox()
        self.input_hw.setEditable(True)
        self._fill_hw_combo(self.cfg.ffmpeg_hardware_accel)
        r6.addWidget(self.input_hw, 1)
        b_probe = QPushButton("检测本机能力")
        b_probe.setToolTip(
            "真跑一次编码/解码来确认本机确实支持，"
            "而不是看 ffmpeg 的编译期列表（那会把没有的显卡也列成支持）"
        )
        b_probe.clicked.connect(self._probe_hardware)
        r6.addWidget(b_probe)
        ff_lay.addLayout(r6)

        hw_hint = QLabel(
            "「自动」= 启动时实测本机能力后再选用；也可手动指定。\n"
            "手工填的编码器若在本机不可用，执行时会自动回退 libx264 并提示，不会直接失败。"
        )
        hw_hint.setProperty("cssClass", "subtitle")
        hw_hint.setWordWrap(True)
        ff_lay.addWidget(hw_hint)

        r7 = QHBoxLayout()
        r7.addWidget(QLabel("转码质量 CRF (15-35):"))
        self.spin_crf = QSpinBox()
        self.spin_crf.setRange(15, 35)
        self.spin_crf.setValue(self.cfg.transcode_crf)
        r7.addWidget(self.spin_crf)

        r7.addWidget(QLabel("Restored 标记:"))
        self.input_marker = QLineEdit(self.cfg.restored_suffix_marker)
        r7.addWidget(self.input_marker)
        ff_lay.addLayout(r7)

        self.chk_sync_tags = QCheckBox("替换成功后把「有码」等状态标签改成「无码破解」")
        self.chk_sync_tags.setChecked(bool(self.cfg.sync_uncensored_tags))
        self.chk_sync_tags.setToolTip(
            "版本管理替换完成后，NFO 与 Jellyfin 两侧同步改标签：\n"
            "只动状态类标签（有码 / 薄码 / 无码…），其它标签原样保留；\n"
            "一个状态标签都没有时会补上「无码破解」。\n"
            "关闭后只换文件，标签一概不动。"
        )
        ff_lay.addWidget(self.chk_sync_tags)

        self.btn_doctor = QPushButton("🩺 环境自检")
        self.btn_doctor.setToolTip("打印数据目录、工具路径、实测可用编码器/硬解方式")
        self.btn_doctor.clicked.connect(self._run_doctor)
        r7.addWidget(self.btn_doctor)

        layout.addWidget(ff_group)

        # ── 分集合并设置 ──
        merge_group = QGroupBox("分集合并")
        mg = QVBoxLayout(merge_group)

        mr1 = QHBoxLayout()
        mr1.addWidget(QLabel("输出容器:"))
        self.combo_merge_container = QComboBox()
        for label, value in [
            ("MP4（推荐）", "mp4"),
            ("MKV", "mkv"),
            ("TS", "ts"),
            ("MOV", "mov"),
            ("AVI", "avi"),
            ("WebM", "webm"),
        ]:
            self.combo_merge_container.addItem(label, value)
        idx = self.combo_merge_container.findData(self.cfg.merge_output_container)
        if idx >= 0:
            self.combo_merge_container.setCurrentIndex(idx)
        mr1.addWidget(self.combo_merge_container)
        mr1.addSpacing(16)
        mr1.addWidget(QLabel("备份根目录:"))
        self.input_merge_backup = QLineEdit(self.cfg.merge_backup_root)
        self.input_merge_backup.setPlaceholderText("留空 = 数据目录下的 backups/")
        self.input_merge_backup.editingFinished.connect(self._refresh_backup_hint)
        mr1.addWidget(self.input_merge_backup, 1)
        b_mb = QPushButton("浏览")
        b_mb.clicked.connect(lambda: self._browse_dir(self.input_merge_backup))
        mr1.addWidget(b_mb)
        mr1.addWidget(QLabel("子目录:"))
        self.input_merge_subfolder = QLineEdit(self.cfg.merge_original_subfolder)
        mr1.addWidget(self.input_merge_subfolder)
        mg.addLayout(mr1)

        self.lbl_backup_hint = QLabel("")
        self.lbl_backup_hint.setProperty("cssClass", "subtitle")
        self.lbl_backup_hint.setWordWrap(True)
        mg.addWidget(self.lbl_backup_hint)
        self._refresh_backup_hint()

        mr2 = QHBoxLayout()
        self.check_merge_rename = QCheckBox("替换时把「番号 合并.mp4」改名为「番号.mp4」")
        self.check_merge_rename.setChecked(self.cfg.merge_rename_to_number)
        mr2.addWidget(self.check_merge_rename)
        mr2.addStretch()
        mr2.addWidget(QLabel("最大分集数:"))
        self.spin_merge_max_parts = QSpinBox()
        self.spin_merge_max_parts.setRange(2, 100)
        self.spin_merge_max_parts.setValue(self.cfg.merge_max_parts)
        mr2.addWidget(self.spin_merge_max_parts)
        mr2.addSpacing(16)
        mr2.addWidget(QLabel("最短分集秒数:"))
        self.spin_merge_min_part = QDoubleSpinBox()
        self.spin_merge_min_part.setRange(0.0, 600.0)
        self.spin_merge_min_part.setDecimals(1)
        self.spin_merge_min_part.setSingleStep(0.5)
        self.spin_merge_min_part.setValue(self.cfg.merge_min_part_seconds)
        mr2.addWidget(self.spin_merge_min_part)
        mr2.addSpacing(16)
        mr2.addWidget(QLabel("单文件超时(秒):"))
        self.spin_merge_timeout = QSpinBox()
        self.spin_merge_timeout.setRange(60, 86400)
        self.spin_merge_timeout.setValue(self.cfg.merge_timeout_per_file)
        mr2.addWidget(self.spin_merge_timeout)
        mg.addLayout(mr2)

        mr3 = QHBoxLayout()
        mr3.addWidget(QLabel("去重抽帧数:"))
        self.spin_merge_dup_frames = QSpinBox()
        self.spin_merge_dup_frames.setRange(1, 30)
        self.spin_merge_dup_frames.setValue(self.cfg.merge_dup_frame_count)
        mr3.addWidget(self.spin_merge_dup_frames)
        mr3.addSpacing(16)
        mr3.addWidget(QLabel("Hamming 距离:"))
        self.spin_merge_dup_distance = QSpinBox()
        self.spin_merge_dup_distance.setRange(1, 32)
        self.spin_merge_dup_distance.setValue(self.cfg.merge_dup_hash_distance)
        mr3.addWidget(self.spin_merge_dup_distance)
        mr3.addSpacing(16)
        mr3.addWidget(QLabel("相似阈值:"))
        self.spin_merge_dup_sim = QDoubleSpinBox()
        self.spin_merge_dup_sim.setRange(0.50, 1.00)
        self.spin_merge_dup_sim.setSingleStep(0.05)
        self.spin_merge_dup_sim.setDecimals(2)
        self.spin_merge_dup_sim.setValue(self.cfg.merge_dup_sim_threshold)
        mr3.addWidget(self.spin_merge_dup_sim)
        mr3.addStretch()
        mg.addLayout(mr3)

        merge_hint = QLabel(
            "抽帧数/距离/阈值只影响「疑似重复分集」的识别；正常 CD1/CD2 不会额外抽帧，"
            "因此合并本身仍是 -c copy 无损封装，不重编码、不耗 CPU。"
        )
        merge_hint.setProperty("cssClass", "subtitle")
        merge_hint.setWordWrap(True)
        mg.addWidget(merge_hint)
        layout.addWidget(merge_group)

        # ── 第三方工具（批量生成字幕 / 画面修复）──
        # 这两项功能的主体都在**别人写的程序**里，所以这里最重要的是
        # "告诉我在哪" + "去哪儿拿"。路径留空 = 自动查找，不写死任何目录。
        ext_group = QGroupBox("第三方工具（批量生成字幕 / 画面修复）")
        ext_lay = QVBoxLayout(ext_group)
        ext_hint = QLabel(
            "这两项功能依赖你自己安装的第三方程序，本程序不附带也不下载它们。\n"
            "路径留空 = 自动查找常见位置；填 exe 的完整路径或它所在的文件夹都可以。\n"
            "拿不准去哪儿下载，就去对应功能页点「怎么获取？」看指引。"
        )
        ext_hint.setWordWrap(True)
        ext_lay.addWidget(ext_hint)

        w1 = QHBoxLayout()
        w1.addWidget(QLabel("字幕识别 infer.exe："))
        self.input_whisper_tool = QLineEdit(self.cfg.whisper_tool_path)
        self.input_whisper_tool.setPlaceholderText("留空 = 自动查找")
        w1.addWidget(self.input_whisper_tool, 1)
        b1 = QPushButton("浏览")
        b1.clicked.connect(
            lambda: self._browse(self.input_whisper_tool, "选择 infer.exe", "可执行文件 (*.exe)")
        )
        w1.addWidget(b1)
        ext_lay.addLayout(w1)

        w2 = QHBoxLayout()
        w2.addWidget(QLabel("画面修复 lada-cli.exe："))
        self.input_lada_cli = QLineEdit(self.cfg.lada_cli_path)
        self.input_lada_cli.setPlaceholderText("留空 = 自动查找")
        w2.addWidget(self.input_lada_cli, 1)
        b2 = QPushButton("浏览")
        b2.clicked.connect(
            lambda: self._browse(self.input_lada_cli, "选择 lada-cli.exe", "可执行文件 (*.exe)")
        )
        w2.addWidget(b2)
        ext_lay.addLayout(w2)

        self.lbl_ext_tools = QLabel()
        self.lbl_ext_tools.setWordWrap(True)
        ext_lay.addWidget(self.lbl_ext_tools)
        layout.addWidget(ext_group)

        # 服务器同步（Jellyfin / Emby 通用：清洗脏前缀标签 + 全库刷新）
        jf_group = QGroupBox("服务器同步与标签清洗（Jellyfin / Emby）")
        jf_lay = QVBoxLayout(jf_group)
        j1 = QHBoxLayout()
        j1.addWidget(QLabel("服务器地址:"))
        self.input_jf_server = QLineEdit(self.cfg.jellyfin_server)
        self.input_jf_server.setPlaceholderText("http://localhost:8096")
        j1.addWidget(self.input_jf_server, 1)
        j1.addWidget(QLabel("API Key:"))
        self.input_jf_key = QLineEdit(self.cfg.jellyfin_api_key)
        self.input_jf_key.setEchoMode(QLineEdit.Password)
        self.input_jf_key.setPlaceholderText(
            "Jellyfin→控制台→高级→API 密钥；Emby→设置→高级→API 密钥"
        )
        j1.addWidget(self.input_jf_key, 1)
        jf_lay.addLayout(j1)
        j2 = QHBoxLayout()
        self.btn_jf_test = QPushButton("🔌 测试连接")
        self.btn_jf_test.clicked.connect(self._test_jellyfin)
        j2.addWidget(self.btn_jf_test)
        self.btn_jf_clean = QPushButton("🧹 清洗脏标签 + 全库刷新")
        self.btn_jf_preview = QPushButton("只读扫描清洗计划")
        self.btn_jf_preview.clicked.connect(self._scan_jellyfin)
        j2.addWidget(self.btn_jf_preview)
        self.btn_jf_clean.setEnabled(False)
        self.btn_jf_clean.setProperty("cssClass", "accent")
        self.btn_jf_clean.clicked.connect(self._clean_jellyfin)
        j2.addWidget(self.btn_jf_clean)
        self.btn_jf_restore = QPushButton("↩ 恢复上次清洗备份")
        self.btn_jf_restore.clicked.connect(self._restore_jellyfin)
        j2.addWidget(self.btn_jf_restore)
        j2.addStretch()
        jf_lay.addLayout(j2)
        self.jf_plan_box = QTextEdit()
        self.jf_plan_box.setReadOnly(True)
        self.jf_plan_box.setMaximumHeight(120)
        self.jf_plan_box.setPlaceholderText("先扫描，再审阅将移除的标签/类型；确认后执行同一计划。")
        jf_lay.addWidget(self.jf_plan_box)
        jf_hint = QLabel(
            "「发行:/片商:/系列:」等是刮削源写进 genres/tags 的脏 token，会以可筛选项出现在服务器侧栏。\n"
            "清洗前会自动把受影响条目的原始标签备份到 data/（jellyfin_clean_backup_*.json），"
            "后悔可点「恢复上次清洗备份」一键回滚。请先填地址/Key 并「保存设置」。\n"
            "Jellyfin 与 Emby 用同一套接口与同一个认证头，填好即可；"
            "「数据来源」选「服务器 API」时，上面的库数据也从这里取。"
        )
        jf_hint.setWordWrap(True)
        jf_lay.addWidget(jf_hint)
        layout.addWidget(jf_group)

        # 保存按钮
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        save_btn = self.btn_save = QPushButton("💾 保存设置")
        save_btn.setProperty("cssClass", "accent")
        save_btn.clicked.connect(self._save)
        btn_row.addWidget(save_btn)

        reset_btn = QPushButton("恢复默认")
        reset_btn.clicked.connect(self._reset)
        btn_row.addWidget(reset_btn)
        layout.addLayout(btn_row)

        from ui.release_settings import ReleaseSettings
        release_group = QGroupBox("版本检索：来源、网络与缓存")
        release_layout = QVBoxLayout(release_group)
        self.release_settings = ReleaseSettings(self.cfg)
        release_layout.addWidget(self.release_settings)
        layout.addWidget(release_group)
        layout.addStretch()

        scroll.setWidget(content)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(scroll)

        self._refresh_source_hint()
        self._refresh_ext_tools()
        for control in (self.input_db, self.input_jf_server, self.input_jf_key):
            control.textChanged.connect(self._refresh_source_hint)
        self.input_jf_server.textChanged.connect(self._invalidate_jf_plan)
        self.input_jf_key.textChanged.connect(self._invalidate_jf_plan)
        self.combo_server_kind.currentIndexChanged.connect(self._refresh_source_hint)
        self.combo_user.currentIndexChanged.connect(self._refresh_source_hint)

    # ── 第三方工具 ──
    def _refresh_ext_tools(self) -> None:
        """显示**实际解析到的**工具位置（而不是复述输入框内容）。"""
        from utils import lada_tool, whisper_tool

        whisper = whisper_tool.find_infer_exe(self.input_whisper_tool.text().strip())
        lada = lada_tool.find_lada_cli(self.input_lada_cli.text().strip())
        self.lbl_ext_tools.setText(
            "实际状态：\n"
            f"· 字幕识别：{'✅ ' + str(whisper) if whisper else '❌ 未找到（该页会给出下载指引）'}\n"
            f"· 画面修复：{'✅ ' + str(lada) if lada else '❌ 未找到（该页会给出下载指引）'}"
        )

    def _refresh_ext_tools_safe(self) -> None:
        try:
            self._refresh_ext_tools()
        except Exception:  # noqa: BLE001  设置页不该因为探测失败而崩掉
            pass

    # ── 媒体库数据源 ──
    def _refresh_source_hint(self) -> None:
        """显示**实际会生效**的数据来源，而不是配置里写了什么。

        用户最常踩的坑是"填了路径但文件不在那台机器上"——所以这里直接显示
        解析结果（含自动检测出来的路径），而不是复述输入框内容。
        """
        text = library_source.describe(self._pending_config())
        self.lbl_source_now.setText("当前生效：" + text)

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
        QMessageBox.information(self, "自动检测完成", "\n".join(lines))

    def _load_users(self):
        if busy(self):
            return
        from utils.library_api import list_users

        server = self.input_jf_server.text().strip()
        key = self.input_jf_key.text().strip()
        if not server or not key:
            QMessageBox.information(self, "填写连接", "请先填写服务器地址和API Key。")
            return
        self._users_worker = CallWorker(lambda cancel: list_users(server, key))
        self._users_worker.result.connect(self._show_users)
        self._users_worker.error.connect(
            lambda message: QMessageBox.warning(self, "读取用户失败", message)
        )
        start_task(self, self._users_worker, "读取观看用户")

    def _show_users(self, users):
        selected = self.combo_user.currentData() or self.cfg.jellyfin_user_id
        self.combo_user.clear()
        self.combo_user.addItem("未选择（请选择观看账号）", "")
        for user in users:
            self.combo_user.addItem(
                user["name"] + ("（管理员）" if user.get("is_admin") else ""), user["id"]
            )
        self.combo_user.setCurrentIndex(max(0, self.combo_user.findData(selected)))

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
            self._apply_tool_config()
            self._refresh_tool_status()

    def _apply_tool_config(self) -> None:
        """把界面上的 ffmpeg 路径注入探测层，让缓存失效并立即生效。"""
        from utils import tools

        tools.configure_tools(self.input_ffmpeg_path.text().strip(), force=True)

    # ── 工具状态 / 环境自检 ──
    def _refresh_tool_status(self) -> None:
        """显示**实际生效**的路径，而不是配置里写了什么。"""
        from utils import tools

        ffmpeg = tools.resolve_tool("ffmpeg", force=True)
        ffprobe = tools.resolve_tool("ffprobe", force=True)
        if ffmpeg:
            text = f"实际使用: {ffmpeg}"
            if ffprobe:
                text += f"  |  ffprobe: {ffprobe}"
            else:
                text += "  |  ⚠️ 未找到 ffprobe（扫描分集参数/损坏检测会不可用）"
        else:
            text = (
                "⚠️ 未找到 ffmpeg：视频修复 / 转码 / 分集合并的扫描将不可用。\n"
                "请点「浏览」指定 ffmpeg 可执行文件，或把 ffmpeg 放进程序目录/bin。"
            )
        self.lbl_tool_status.setText(text)

    def _fill_codec_combo(self, current: str) -> None:
        self.input_codec.clear()
        self.input_codec.addItem("自动（推荐：实测本机可用后再用）", "")
        for name in (
            "h264_nvenc",
            "hevc_nvenc",
            "h264_qsv",
            "hevc_qsv",
            "h264_amf",
            "hevc_amf",
            "h264_videotoolbox",
            "h264_vaapi",
            "libx264",
            "libx265",
        ):
            self.input_codec.addItem(name, name)
        self._set_combo_value(self.input_codec, current or "")

    def _fill_hw_combo(self, current: str) -> None:
        self.input_hw.clear()
        self.input_hw.addItem("自动（推荐）", "")
        for name in ("cuda", "d3d11va", "dxva2", "qsv", "amf", "vaapi", "videotoolbox", "none"):
            self.input_hw.addItem(name, name)
        self._set_combo_value(self.input_hw, current or "")

    @staticmethod
    def _set_combo_value(combo: QComboBox, value: str) -> None:
        idx = combo.findData(value)
        if idx >= 0:
            combo.setCurrentIndex(idx)
        else:
            combo.setEditText(value)

    @staticmethod
    def _combo_value(combo: QComboBox) -> str:
        data = combo.currentData()
        if data is not None and combo.currentText() == combo.itemText(combo.currentIndex()):
            return str(data)
        return combo.currentText().strip()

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
        self._apply_tool_config()
        self._refresh_tool_status()
        QMessageBox.information(self, "已找到", f"ffmpeg: {found}")

    def _probe_hardware(self) -> None:
        from utils import tools

        self._apply_tool_config()
        ffmpeg = tools.resolve_tool("ffmpeg", force=True)
        if not ffmpeg:
            QMessageBox.warning(self, "未找到FFmpeg", "先指定FFmpeg路径。")
            return
        self._background(
            "检测本机编码/解码能力",
            lambda cancel: tools.probe_hardware(ffmpeg),
            self._show_hardware,
        )

    def _run_doctor(self) -> None:
        from config import doctor

        self._background(
            "环境自检",
            lambda cancel: doctor(),
            lambda info: QMessageBox.information(
                self, "环境自检", "\n".join(f"{key}: {value}" for key, value in info.items())
            ),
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
            QMessageBox.information(self, "填写连接", "先填写服务器地址和API Key。")
            return
        self._jf_scan = JellyfinScanWorker(server, key)
        self._jf_scan.finished.connect(self._show_jf_plan)
        start_task(self, self._jf_scan, "扫描服务器标签清洗计划")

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

    def _test_jellyfin(self) -> None:
        from utils import jellyfin_api

        server, key = self.input_jf_server.text().strip(), self.input_jf_key.text().strip()
        self._background(
            "测试媒体服务器连接",
            lambda cancel: jellyfin_api.ping(server, key),
            lambda result: QMessageBox.information(
                self, "连接测试", ("连接成功：" if result[0] else "连接失败：") + str(result[1])
            ),
        )

    def _clean_jellyfin(self) -> None:
        if busy(self, mutating=True):
            return
        if not self._jf_plan:
            QMessageBox.information(self, "先审阅清洗计划", "先执行只读扫描，确认具体移除项。")
            return
        if (
            QMessageBox.question(
                self,
                "确认服务器清洗计划",
                self.jf_plan_box.toPlainText() + "\n\n确认执行以上计划？原始标签会备份。",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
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
        start_task(self, self._jf_worker)
        QMessageBox.information(
            self, "开始清洗", "正在后台清洗脏标签并触发全库刷新，完成后会提示。"
        )

    def _on_jf_done(self, data: dict) -> None:
        self._invalidate_jf_plan()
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
        start_task(self, self._jf_restore)

    def _on_jf_restore_done(self, data: dict) -> None:
        self.btn_jf_restore.setEnabled(True)
        if data.get("error"):
            QMessageBox.warning(self, "恢复失败", data["error"])
            return
        msgs = "\n".join(getattr(self, "_jf_msgs", []))
        QMessageBox.information(
            self, "恢复完成", f"已恢复 {data['restored']} 条原始标签。\n\n{msgs}"
        )

    def _save(self) -> None:
        if busy(self):
            return
        try:
            mappings = json.loads(self.input_mappings.toPlainText() or "[]")
            if not isinstance(mappings, list) or any(
                not isinstance(row, dict) or not row.get("remote") or not row.get("local")
                for row in mappings
            ):
                raise ValueError("映射必须为remote/local非空的数组")
            if self.spin_th_delete.value() >= self.spin_th_keep.value():
                raise ValueError("建议删除阈值必须低于可能喜欢阈值")
            release_values = self.release_settings.validated_values()
        except (ValueError, TypeError) as exc:
            QMessageBox.warning(self, "设置未保存", str(exc))
            return
        import copy

        previous_config = copy.deepcopy(vars(self.cfg))
        for name, value in release_values.items():
            setattr(self.cfg, name, value)
        self.cfg.jellyfin_user_id = self.combo_user.currentData() or ""
        self.cfg.library_path_mappings = mappings
        self.cfg.merge_ffmpeg_path = self.input_ffmpeg_path.text().strip()
        self.cfg.library_source = self.combo_source.currentData() or "auto"
        self.cfg.server_type = self.combo_server_kind.currentData() or "auto"
        self.cfg.jellyfin_db_path = self.input_db.text()
        self.cfg.jellyfin_data_dir = self.input_data.text()
        self.cfg.exclude_path_keywords = [
            k.strip() for k in self.input_exclude.text().split(",") if k.strip()
        ]
        self.cfg.score_th_keep = self.spin_th_keep.value()
        self.cfg.score_th_delete = self.spin_th_delete.value()
        self.cfg.uncensored_keywords = [
            kw.strip() for kw in self.keywords_edit.toPlainText().split("\n") if kw.strip()
        ]
        self.cfg.subtitle_extensions = [
            e.strip() for e in self.input_subs.text().split(",") if e.strip()
        ]
        self.cfg.video_extensions = [
            e.strip() for e in self.input_vids.text().split(",") if e.strip()
        ]
        self.cfg.min_video_size_mb = self.spin_min.value()
        # input_codec / input_hw 是 QComboBox（可编辑），必须取 currentData()
        # 而不是 .text() —— data 为 "" 表示"自动"，文本只是显示。
        self.cfg.ffmpeg_gpu_codec = self._combo_value(self.input_codec)
        self.cfg.ffmpeg_hardware_accel = self._combo_value(self.input_hw)
        self.cfg.transcode_crf = self.spin_crf.value()
        self.cfg.restored_suffix_marker = self.input_marker.text()
        self.cfg.sync_uncensored_tags = self.chk_sync_tags.isChecked()
        # 保存分集合并设置
        self.cfg.merge_output_container = self.combo_merge_container.currentData() or "mp4"
        # 留空表示"自动落到数据目录下的 backups/"，不能塞一个本机可能不存在的盘符
        self.cfg.merge_backup_root = self.input_merge_backup.text().strip()
        self.cfg.whisper_tool_path = self.input_whisper_tool.text().strip()
        self.cfg.lada_cli_path = self.input_lada_cli.text().strip()
        self.cfg.merge_original_subfolder = (
            self.input_merge_subfolder.text().strip() or "_merged_originals"
        )
        self.cfg.merge_rename_to_number = self.check_merge_rename.isChecked()
        self.cfg.merge_max_parts = self.spin_merge_max_parts.value()
        self.cfg.merge_min_part_seconds = self.spin_merge_min_part.value()
        self.cfg.merge_timeout_per_file = self.spin_merge_timeout.value()
        self.cfg.merge_dup_frame_count = self.spin_merge_dup_frames.value()
        self.cfg.merge_dup_hash_distance = self.spin_merge_dup_distance.value()
        self.cfg.merge_dup_sim_threshold = self.spin_merge_dup_sim.value()
        # 保存 阈值 + 增强匹配 + 引擎
        self.cfg.enhance_match = self.check_enhance.isChecked()
        self.cfg.engine = self.combo_engine.currentData() or "v2"
        # 保存 AI 配置
        self.cfg.ai_enabled = self.ai_enabled.isChecked()
        self.cfg.ai_base_url = self.input_ai_url.text().strip()
        self.cfg.ai_model = self.input_ai_model.text().strip()
        self.cfg.ai_key = self.input_ai_key.text()
        # 保存 Jellyfin 同步配置
        self.cfg.jellyfin_server = self.input_jf_server.text().strip()
        self.cfg.jellyfin_api_key = self.input_jf_key.text().strip()
        # 保存主题
        selected_theme = self.combo_theme.currentData()
        if selected_theme:
            self.cfg.theme = selected_theme

        try:
            self.cfg.save()
        except (OSError, ValueError) as exc:
            vars(self.cfg).clear()
            vars(self.cfg).update(previous_config)
            QMessageBox.warning(self, "设置未保存", str(exc))
            return
        # 保存后立刻让新的 ffmpeg 路径生效（不必重启）
        self._apply_tool_config()
        self._refresh_tool_status()
        self._refresh_backup_hint()
        self.config_changed.emit()
        events.config_changed.emit()
        QMessageBox.information(self, "成功", "设置已保存！")

    def _reset(self) -> None:
        if busy(self):
            return
        from config import DEFAULT_CONFIG

        self.combo_user.setCurrentIndex(0)
        self.input_mappings.setPlainText("[]")
        theme_idx = self.combo_theme.findData(DEFAULT_CONFIG["theme"])
        if theme_idx >= 0:
            self.combo_theme.setCurrentIndex(theme_idx)
        si = self.combo_source.findData(DEFAULT_CONFIG["library_source"])
        if si >= 0:
            self.combo_source.setCurrentIndex(si)
        ki = self.combo_server_kind.findData(DEFAULT_CONFIG["server_type"])
        if ki >= 0:
            self.combo_server_kind.setCurrentIndex(ki)
        self.input_db.setText(DEFAULT_CONFIG["jellyfin_db_path"])
        self.input_data.setText(DEFAULT_CONFIG["jellyfin_data_dir"])
        self.input_exclude.setText(", ".join(DEFAULT_CONFIG["exclude_path_keywords"]))
        self.spin_th_keep.setValue(DEFAULT_CONFIG["score_th_keep"])
        self.spin_th_delete.setValue(DEFAULT_CONFIG["score_th_delete"])
        self.check_enhance.setChecked(DEFAULT_CONFIG["enhance_match"])
        ei = self.combo_engine.findData(DEFAULT_CONFIG["engine"])
        if ei >= 0:
            self.combo_engine.setCurrentIndex(ei)
        self.ai_enabled.setChecked(DEFAULT_CONFIG["ai_enabled"])
        self.input_ai_url.setText(DEFAULT_CONFIG["ai_base_url"])
        self.input_ai_model.setText(DEFAULT_CONFIG["ai_model"])
        self.input_ai_key.setText(DEFAULT_CONFIG["ai_key"])
        self.keywords_edit.setPlainText("\n".join(DEFAULT_CONFIG["uncensored_keywords"]))
        self.input_subs.setText(", ".join(DEFAULT_CONFIG["subtitle_extensions"]))
        self.input_vids.setText(", ".join(DEFAULT_CONFIG["video_extensions"]))
        self.spin_min.setValue(DEFAULT_CONFIG["min_video_size_mb"])
        self._set_combo_value(self.input_codec, DEFAULT_CONFIG["ffmpeg_gpu_codec"])
        self._set_combo_value(self.input_hw, DEFAULT_CONFIG["ffmpeg_hardware_accel"])
        self.input_ffmpeg_path.setText(DEFAULT_CONFIG["merge_ffmpeg_path"])
        self.spin_crf.setValue(DEFAULT_CONFIG["transcode_crf"])
        self.input_marker.setText(DEFAULT_CONFIG["restored_suffix_marker"])
        self.chk_sync_tags.setChecked(DEFAULT_CONFIG["sync_uncensored_tags"])
        self.combo_merge_container.setCurrentIndex(
            self.combo_merge_container.findData(DEFAULT_CONFIG["merge_output_container"])
        )
        self.input_merge_backup.setText(DEFAULT_CONFIG["merge_backup_root"])
        self.input_whisper_tool.setText(DEFAULT_CONFIG["whisper_tool_path"])
        self.input_lada_cli.setText(DEFAULT_CONFIG["lada_cli_path"])
        self.input_merge_subfolder.setText(DEFAULT_CONFIG["merge_original_subfolder"])
        self.check_merge_rename.setChecked(DEFAULT_CONFIG["merge_rename_to_number"])
        self.spin_merge_max_parts.setValue(DEFAULT_CONFIG["merge_max_parts"])
        self.spin_merge_min_part.setValue(DEFAULT_CONFIG["merge_min_part_seconds"])
        self.spin_merge_timeout.setValue(DEFAULT_CONFIG["merge_timeout_per_file"])
        self.spin_merge_dup_frames.setValue(DEFAULT_CONFIG["merge_dup_frame_count"])
        self.spin_merge_dup_distance.setValue(DEFAULT_CONFIG["merge_dup_hash_distance"])
        self.spin_merge_dup_sim.setValue(DEFAULT_CONFIG["merge_dup_sim_threshold"])
        self.input_jf_server.setText(DEFAULT_CONFIG["jellyfin_server"])
        self.input_jf_key.setText(DEFAULT_CONFIG["jellyfin_api_key"])
        # 版本检索那 15 个 release_* 以前不参与「恢复默认」，界面看着干净、
        # 一保存又把旧值写回去。现在一并恢复（只改控件，等点保存才落盘）。
        self.release_settings.reset_to_defaults()
        QMessageBox.information(self, "提示", "已恢复默认设置，点击「保存」生效。")

    def _background(self, title, function, result):
        if busy(self):
            return
        self._service_worker = CallWorker(function)
        self._service_worker.result.connect(result)
        self._service_worker.error.connect(
            lambda message: QMessageBox.warning(self, title + "失败", message)
        )
        start_task(self, self._service_worker, title)

    def _show_hardware(self, info):
        self._fill_codec_combo(info.get("recommended_encoder", ""))
        self._fill_hw_combo(info.get("recommended_hwaccel", ""))
        QMessageBox.information(
            self,
            "本机实测结果",
            "可用编码器："
            + ", ".join(info.get("encoders", []))
            + "\n可用硬解："
            + ", ".join(info.get("hwaccels", []))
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
        for row in sorted(
            {item.row() for item in self.mapping_table.selectedItems()}, reverse=True
        ):
            self.mapping_table.removeRow(row)
        self._export_mapping_json()

    def _choose_mapping_local(self):
        row = self.mapping_table.currentRow()
        if row < 0:
            self._add_mapping()
            row = self.mapping_table.currentRow()
        current = self.mapping_table.item(row, 1).text()
        path = QFileDialog.getExistingDirectory(self, "选择本机挂载目录", current)
        if path:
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
