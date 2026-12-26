"""主题系统 — 颜色 token 定义与当前主题状态。

所有控件颜色一律通过 token 获取，禁止在页面代码中硬编码颜色值。
切换主题 = 切换 token 集 + 重新应用全局 QSS。
"""

from __future__ import annotations

from typing import Any

DARK: dict[str, Any] = {
    "name": "深色",
    "accent": "#77D5FF",
    "accent_hover": "#A2E4FF",
    "accent_dark": "#2156A8",
    "success": "#66E5BB",
    "warning": "#FFD187",
    "danger": "#FF929C",
    "bg_darkest": "#0C1629",
    "bg_dark": "#101B2C",
    "bg_card": "#192940",
    "bg_hover": "#263C56",
    "bg_input": "#0C192B",
    "border": "#354A63",
    "text_primary": "#F0F6FF",
    "text_secondary": "#BECCE1",
    "text_muted": "#A0B3CC",
    "title_color": "#F4F8FF",
    "logo_color": "#EBF6FF",
    "selection_text": "#061A2C",
    "rail_top": "#142F48",
    "rail_bottom": "#1D2343",
    "glass_top": "#213650",
    "glass_edge": "#405775",
    "lens": "#68D5FF",
    "iris": "#A6A1FF",
    "scroll_thumb": "#627993",
    "progress": "#26587A",
}

LIGHT: dict[str, Any] = {
    "name": "浅色",
    "accent": "#145BC5",
    "accent_hover": "#144BA6",
    "accent_dark": "#144BA6",
    "success": "#066749",
    "warning": "#854D00",
    "danger": "#AE253D",
    "bg_darkest": "#E2ECFB",
    "bg_dark": "#F0F5FC",
    "bg_card": "#FAFCFF",
    "bg_hover": "#DFEBFA",
    "bg_input": "#FFFFFF",
    "border": "#BFCEE3",
    "text_primary": "#132540",
    "text_secondary": "#415671",
    "text_muted": "#526781",
    "title_color": "#10264B",
    "logo_color": "#143873",
    "selection_text": "#FFFFFF",
    "rail_top": "#D2EDFA",
    "rail_bottom": "#E4E4FB",
    "glass_top": "#FFFFFF",
    "glass_edge": "#FFFFFF",
    "lens": "#1870DD",
    "iris": "#6D67E0",
    "scroll_thumb": "#778FAC",
    "progress": "#9DCBFC",
}

THEMES: dict[str, dict] = {"light": LIGHT, "dark": DARK}

# 当前主题（模块级状态）
_current = "light"


def set_current(name: str) -> None:
    """设置当前主题名，非法值回退浅色。"""
    global _current
    _current = name if name in THEMES else "light"


def get_theme_name() -> str:
    return _current


def theme(name: str | None = None) -> dict:
    """返回主题 token 字典。

    Args:
        name: 主题名；None 时返回当前主题

    Returns:
        主题 token 字典
    """
    if name:
        return THEMES.get(name, LIGHT)
    return THEMES[_current]


def color(key: str) -> str:
    """获取当前主题的指定 token 颜色值。"""
    return THEMES[_current][key]


def theme_names() -> list[str]:
    """可用主题名列表。"""
    return list(THEMES.keys())
