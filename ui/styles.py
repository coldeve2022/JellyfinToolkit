"""统一样式 — 根据主题 token 动态生成 QSS。

所有颜色从 ui.theme 获取，禁止硬编码。切换主题只需重新应用
build_stylesheet(theme_name) 生成的 QSS。

字体族按平台**探测**后给出（见 utils.fonts），不能写死 "Microsoft YaHei" ——
没有该字体的机器上 Qt 会静默回退，中文可能变方块。
"""

from __future__ import annotations

from ui import theme
from utils.fonts import mono_family, ui_family

SIDEBAR_WIDTH = 218


def font_family() -> str:
    """界面正文字体族（每次调用重新探测，Qt 就绪前后结果可能不同）。"""
    return f'"{ui_family()}", sans-serif'


def font_mono() -> str:
    """等宽字体族。"""
    return f'"{mono_family()}", monospace'


def build_stylesheet(theme_name: str | None = None) -> str:
    """根据主题 token 生成完整 QSS 样式表。

    Args:
        theme_name: 主题名（dark/light），None 使用当前主题

    Returns:
        QSS 样式表字符串
    """
    t = theme.theme(theme_name)

    accent = t["accent"]
    accent_hover = t["accent_hover"]
    accent_dark = t["accent_dark"]
    success = t["success"]
    warning = t["warning"]
    danger = t["danger"]
    bg_darkest = t["bg_darkest"]
    bg_dark = t["bg_dark"]
    bg_card = t["bg_card"]
    bg_hover = t["bg_hover"]
    bg_input = t["bg_input"]
    border = t["border"]
    text_primary = t["text_primary"]
    text_secondary = t["text_secondary"]
    text_muted = t["text_muted"]
    title_color = t["title_color"]
    logo_color = t["logo_color"]
    selection_text = t["selection_text"]

    glass = (
        f"qlineargradient(x1:0, y1:0, x2:0.32, y2:1, stop:0 {t['glass_top']}, "
        f"stop:0.62 {bg_card}, stop:1 {bg_card})"
    )

    return f"""
    QWidget {{
        font-family: {font_family()};
        font-size: 13px;
        color: {text_primary};
        selection-background-color: {accent_dark};
        selection-color: #FFFFFF;
    }}
    QMainWindow, QDialog, QStatusBar, #workspace {{
        background-color: {bg_dark};
    }}
    QScrollArea, QScrollArea > QWidget > QWidget, QScrollArea > QWidget {{
        background: transparent;
    }}
    QStatusBar {{ color: {text_secondary}; border-top: 1px solid {border}; }}
    QStatusBar::item {{ border: none; }}
    #data-profile-button {{ padding: 2px 12px; margin: 3px; border-radius: 8px; }}
    #sidebar {{
        background: qlineargradient(x1:0,y1:0,x2:0.68,y2:1,
            stop:0 {t["rail_top"]}, stop:0.55 {bg_darkest}, stop:1 {t["rail_bottom"]});
        border: 1px solid {border}; border-top-color: {t["glass_edge"]};
        border-radius: 18px;
    }}
    #navigation-scroll, #navigation-scroll > QWidget, #nav-content {{
        background: transparent; border: none;
    }}
    #navigation-scroll QScrollBar:vertical {{ width: 5px; background: transparent; }}
    #navigation-scroll QScrollBar::handle:vertical {{ border-radius: 2px; }}
    #nav-search {{ padding: 6px 10px; border-radius: 11px; }}
    #back-button {{ background: {bg_card}; border: 1px solid {border}; border-radius: 10px; }}
    #back-button:hover, #back-button:focus {{ border-color: {accent}; background: {bg_hover}; }}
    QToolButton[cssClass="nav-group"] {{
        color: {text_secondary}; padding: 5px 4px 2px; font-size: 12px;
        background: transparent; border: 1px solid transparent; border-radius: 8px;
        font-weight: 600;
    }}
    QToolButton[cssClass="nav-group"]:hover {{ background: {bg_hover}; }}
    QToolButton[cssClass="nav-group"]:focus {{ border-color: {accent}; }}
    #fixed-action-footer, #scope-bar, #task-summary-card {{
        background: {glass};
        border: 1px solid {border}; border-top-color: {t["glass_edge"]};
        border-radius: 14px;
    }}
    QLabel[cssClass="task-metrics"] {{ font-size: 16px; font-weight: 600; }}
    #tool-notice {{ color: {warning}; padding: 2px 12px; margin: 3px; }}
    #logo {{ color: {logo_color}; font-size: 16px; font-weight: bold; }}
    #version-label {{ color: {text_secondary}; font-size: 11px; }}
    #sidebar-sep {{ background: {border}; border: none; max-height: 1px; }}

    /* ── 按钮（统一高度，保证视觉 token 一致）── */
    QPushButton {{
        background-color: {bg_hover};
        border: 1px solid {border};
        border-radius: 9px;
        padding: 5px 12px;
        min-height: 21px;
        color: {text_primary};
        font-weight: 500;
    }}
    QPushButton:hover {{ background-color: {bg_hover}; border-color: {accent};
                        color: {text_primary}; }}
    QPushButton:pressed {{ background-color: {bg_card}; }}
    QPushButton:disabled {{
        background-color: {bg_card};
        color: {text_muted};
        border-color: {border};
    }}

    QPushButton[cssClass="accent"] {{
        background: qlineargradient(x1:0, y1:0, x2:0.82, y2:1,
                    stop:0 {accent}, stop:1 {accent_hover});
        color: {selection_text};
        border: none;
        font-weight: bold;
    }}
    QPushButton[cssClass="accent"]:hover {{ background: {accent_hover};
                                            color: {selection_text}; }}
    QPushButton[cssClass="accent"]:disabled {{
        background: {bg_hover};
        color: {text_muted};
    }}

    QPushButton[cssClass="danger"] {{
        background-color: {danger};
        color: {selection_text};
        border: none;
    }}
    QPushButton[cssClass="danger"]:hover {{ background-color: {danger}; }}
    QPushButton[cssClass="danger"]:disabled {{
        background-color: {bg_hover};
        color: {text_muted};
    }}

    QPushButton[cssClass="success"] {{
        background-color: {success};
        color: {selection_text};
        border: none;
        font-weight: bold;
    }}
    QPushButton[cssClass="success"]:hover {{ background-color: {success}; }}
    QPushButton[cssClass="success"]:disabled {{
        background-color: {bg_hover};
        color: {text_muted};
    }}

    QPushButton[cssClass="accent"]:pressed, QPushButton[cssClass="danger"]:pressed,
    QPushButton[cssClass="success"]:pressed {{ background: {bg_hover}; color: {text_primary}; }}
    QPushButton:focus, QToolButton:focus, QCheckBox:focus, QRadioButton:focus,
    QTabBar::tab:focus {{ border: 2px solid {accent}; }}
    QPushButton[cssClass="accent"]:focus, QPushButton[cssClass="danger"]:focus,
    QPushButton[cssClass="success"]:focus {{ border: 2px solid {text_primary}; }}

    /* ── 标签 ── */
    QLabel {{ color: {text_primary}; background: transparent; }}

    QLabel[cssClass="page-title"] {{
        font-size: 21px;
        font-weight: bold;
        color: {title_color};
        padding-bottom: 4px;
    }}
    QLabel[cssClass="subtitle"] {{ color: {text_secondary}; font-size: 12px; }}
    QLabel[cssClass="section-title"] {{ font-size: 15px; font-weight: 600; color: {title_color}; }}
    QPushButton[cssClass="text-action"] {{
        border: 1px solid transparent; background: transparent; color: {text_secondary};
    }}
    QPushButton[cssClass="text-action"]:hover, QPushButton[cssClass="text-action"]:focus {{
        background: {bg_hover}; color: {text_primary}; border-color: {border};
    }}
    QPushButton[cssClass="action-menu"] {{
        background: {glass}; border-radius: 11px;
    }}
    QPushButton[cssClass="input-files"] {{
        border-top-right-radius: 0; border-bottom-right-radius: 0;
    }}
    QPushButton[cssClass="input-folders"] {{
        border-top-left-radius: 0; border-bottom-left-radius: 0; border-left-width: 0;
    }}
    #fixed-action-footer QPushButton[cssClass="accent"] {{
        min-width: 94px; padding: 6px 16px; border-radius: 12px;
    }}
    #settings-feedback {{ font-size: 13px; color: {text_secondary}; }}
    QLabel[cssClass="muted-label"] {{ color: {text_secondary}; }}
    /* 库范围未选定时的常驻提示：必须一眼看到，不能只是一行灰字 */
    QLabel#scope-summary[scopeWarning="true"] {{ color: {warning}; font-weight: 600; }}

    QLabel[cssClass="info-card"] {{
        background: {glass};
        border: 1px solid {border};
        border-radius: 10px;
        padding: 11px 14px;
        color: {text_secondary};
        font-size: 13px;
    }}

    QLabel[cssClass="path-display"] {{
        color: {text_secondary};
        padding: 8px;
        background-color: {bg_input};
        border: 1px solid {border};
        border-radius: 9px;
    }}

    /* ── 输入框 ── */
    QLineEdit, QSpinBox, QDoubleSpinBox {{
        background-color: {bg_input};
        border: 1px solid {border};
        border-radius: 9px;
        padding: 6px 10px;
        color: {text_primary};
        selection-background-color: {accent};
    }}
    QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QAbstractItemView:focus {{ border-color: {accent}; }}

    /* ── 列表/表格 ── */
    QListView, QTableView, QTreeView {{
        background-color: {bg_input};
        border: 1px solid {border};
        border-radius: 9px;
        gridline-color: {border};
        alternate-background-color: {bg_card};
        color: {text_primary};
    }}
    QListWidget::item, QTableView::item {{
        padding: 3px 6px;
        border-bottom: 1px solid {border};
        color: {text_primary};
    }}
    QListView::item:selected, QTableView::item:selected, QTreeView::item:selected {{
        background-color: {accent_dark};
        color: #FFFFFF;
    }}
    QListView::item:hover:!selected, QTableView::item:hover:!selected, QTreeView::item:hover:!selected {{
        background-color: {bg_hover};
    }}
    QHeaderView::section {{
        background-color: {bg_card};
        border: none; border-right: 1px solid {border}; border-bottom: 1px solid {border};
        padding: 6px 8px;
        font-weight: bold;
        color: {text_secondary};
    }}

    /* ── 文本框 ── */
    QTextEdit, QPlainTextEdit {{
        background-color: {bg_input};
        border: 1px solid {border};
        border-radius: 9px;
        padding: 8px;
        color: {text_primary};
        font-family: {font_mono()};
        font-size: 12px;
    }}
    QTextEdit:focus, QPlainTextEdit:focus {{ border-color: {accent}; }}

    /* ── 进度条 ── */
    QProgressBar {{
        background-color: {bg_input};
        border: 1px solid {border};
        border-radius: 9px;
        height: 18px;
        text-align: center;
        color: {text_primary};
    }}
    QProgressBar::chunk {{
        background: {t["progress"]};
        border-radius: 7px;
    }}

    /* ── 滚动条 ── */
    QScrollBar:vertical {{
        background: {bg_dark};
        width: 10px;
        border-radius: 5px;
    }}
    QScrollBar::handle:vertical {{
        background: {t["scroll_thumb"]};
        border-radius: 5px;
        min-height: 30px;
    }}
    QScrollBar::handle:vertical:hover {{ background: {accent}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
    QScrollBar:horizontal {{ height: 10px; background: {bg_dark}; border-radius: 5px; }}
    QScrollBar::handle:horizontal {{
        background: {t["scroll_thumb"]}; border-radius: 5px; min-width: 30px;
    }}
    QScrollBar::handle:horizontal:hover {{ background: {accent}; }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0px; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

    /* ── 复选框 ── */
    QCheckBox {{ spacing: 8px; color: {text_primary}; }}
    /* 保留原生勾选标记和半选状态，配色交给窗口调色板。 */
    QCheckBox::indicator {{ width: 16px; height: 16px; }}

    /* ── 选项卡 ── */
    QTabWidget::pane {{
        border: 1px solid {border};
        background: {bg_dark};
        border-radius: 9px;
    }}
    QTabBar::tab {{
        background: {bg_card};
        border: 1px solid {border};
        padding: 7px 13px;
        margin-right: 2px;
        border-top-left-radius: 6px;
        border-top-right-radius: 6px;
        color: {text_secondary};
    }}
    QTabBar::tab:selected {{
        background: {bg_dark};
        border-bottom: 2px solid {accent};
        color: {text_primary};
    }}
    QTabBar::tab:hover {{ background: {bg_hover}; }}
    #glass-tabs::tab {{ padding: 7px 10px; border: none; }}

    /* ── 分组框 ── */
    QGroupBox {{
        border: 1px solid {border};
        border-radius: 13px;
        background: {glass};
        margin-top: 11px;
        padding: 15px 5px 5px;
        font-weight: bold;
        color: {text_primary};
    }}
    QGroupBox::title {{
        subcontrol-origin: margin;
        left: 14px;
        padding: 0 6px;
        color: {accent};
    }}

    /* ── 下拉框 ── */
    QComboBox {{
        background-color: {bg_input};
        border: 1px solid {border};
        border-radius: 9px;
        padding: 6px 10px;
        color: {text_primary};
    }}
    QComboBox:focus {{ border-color: {accent}; }}
    QComboBox QAbstractItemView {{
        background-color: {bg_card};
        border: 1px solid {border};
        color: {text_primary};
        selection-background-color: {accent_dark};
        selection-color: #FFFFFF;
    }}

    /* ── 提示框 ── */
    QToolTip {{
        background-color: {bg_card};
        border: 1px solid {border};
        border-radius: 4px;
        padding: 4px 8px;
        color: {text_primary};
    }}

    /* ── 菜单 ── */
    QMenu {{
        background-color: {bg_card};
        border: 1px solid {border};
        border-radius: 9px;
        padding: 4px;
        color: {text_primary};
    }}
    QMenu::item {{ padding: 8px 24px; border-radius: 4px; }}
    QMenu::item:selected {{ background-color: {accent_dark}; color: #FFFFFF; }}

    /* ── 卡片 / 指标 / 条形图 / 步骤点（随主题切换） ── */
    QFrame[cssClass="panel-card"] {{
        background: {glass};
        border: 1px solid {border}; border-top-color: {t["glass_edge"]};
        border-radius: 17px;
    }}
    QFrame[cssClass="metric-card"] {{
        background: {glass};
        border: 1px solid {border}; border-top-color: {t["glass_edge"]};
        border-radius: 13px;
    }}
    QLabel[cssClass="metric-value"] {{
        font-size: 22px; font-weight: bold; color: {accent};
    }}
    QLabel[cssClass="metric-label"] {{
        font-size: 12px; color: {text_secondary};
    }}
    QLabel[cssClass="panel-title"] {{
        font-size: 20px; font-weight: bold; color: {title_color};
    }}
    QLabel[cssClass="text-success"] {{ color: {success}; }}
    QLabel[cssClass="text-danger"] {{ color: {danger}; }}
    QLabel[cssClass="text-warning"] {{ color: {warning}; }}
    QLabel[cssClass="text-muted"] {{ color: {text_secondary}; }}
    QLabel[cssClass="guide-body"] {{ font-size: 14px; color: {text_secondary}; }}
    #guide-title {{ font-size: 25px; font-weight: 700; color: {title_color}; }}
    #guide-surface {{
        border-radius: 22px;
        background: qlineargradient(x1:0,y1:0.7,x2:1,y2:0,
            stop:0 {t["glass_top"]},stop:.54 {bg_card}, stop:1 {t["rail_top"]});
    }}
    QPushButton[cssClass="disclosure"] {{
        text-align: left; padding: 7px 13px; background: {glass};
        border-radius: 11px; color: {text_secondary};
    }}
    QPushButton[cssClass="disclosure"]:checked {{
        border-color: {accent}; color: {accent};
    }}
    QPushButton[cssClass="step-button"] {{
        padding: 4px; min-width: 22px; border-radius: 15px;
        background: transparent; color: {text_secondary};
    }}
    QPushButton[cssClass="step-button"]:checked {{
        border-color: {accent}; color: {selection_text}; background: {accent};
    }}
    QFrame#barRow {{ background: transparent; }}
    QLabel#barLabel {{ color: {text_primary}; font-weight: 500; }}
    QLabel#barValue {{ color: {text_secondary}; }}
    """
