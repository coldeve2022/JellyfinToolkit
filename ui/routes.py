"""Single routing table, usable by CLI/tools without importing Qt or pages."""

from __future__ import annotations

from typing import NamedTuple


class Route(NamedTuple):
    module: str
    page: str
    icon: str
    label: str
    group: str
    aliases: str = ""
    needs_scope: bool = False


# Keep the stable indices used by the screenshot and compatibility tools.
ROUTES = (
    Route("onboarding", "OnboardingPage", "home", "新手引导", "媒体库"),
    Route("insight", "InsightPage", "chart", "库概览", "媒体库", "统计 扫描", True),
    Route("profile", "ProfilePage", "user", "喜好画像", "媒体库", "偏好", True),
    Route("review", "ReviewPage", "tag", "快速打标", "媒体库", "标签", True),
    Route("delete", "DeletePage", "bin", "删除暂存", "媒体库", "回收站 隔离", True),
    Route("dedup", "DedupPage", "copies", "重复处理", "媒体库", "去重", True),
    Route("censorship", "CensorshipPage", "grid", "视频像素化检测", "视频处理", "马赛克 检查"),
    Route("censor_replace", "CensorReplacePage", "search", "替换版本检索", "视频处理"),
    Route("subtitle", "SubtitlePage", "sub", "字幕缺失检测", "字幕"),
    Route("subtitle_gen", "SubtitleGenPage", "wave", "批量生成字幕", "字幕",
          "faster-whisper fasterwhisper transwithai 语音识别"),
    Route("replace", "ReplacePage", "layers", "视频版本管理", "视频处理", "版本替换"),
    Route("lada", "LadaPage", "spark", "画面修复（Lada）", "视频处理"),
    Route("repair", "RepairPage", "play", "视频修复转码", "视频处理", "ffmpeg 转换 格式"),
    Route("nfo_fix", "NFOPage", "file", "NFO 关联修复", "管理与维护"),
    Route("db_tools", "DBToolsPage", "db", "数据库工具", "管理与维护"),
    Route("merge", "MergePage", "merge", "分集合并", "视频处理"),
    Route("automation", "AutomationPage", "flow", "自动化工作台", "管理与维护",
          "工作流 我的流程 流程模板 续办 新片入库 LTX 映简 单独压缩 文件校验 字幕盘点 继续批次 批次收尾 安全清理 配对入库", True),
    Route("settings", "SettingsPage", "settings", "设置", "", "主题 连接 服务器 用户 配置 减少动态效果"),
    Route("tasks", "TaskCenterPage", "tasks", "任务中心", "", "历史 日志 备份 恢复 进度"),
)
PAGE_SPECS = [(f"ui.pages.{r.module}", r.page) for r in ROUTES]
NAV_ITEMS = [(r.icon, r.label) for r in ROUTES]
NAV_LABELS = [r.label for r in ROUTES]
SCOPE_BOUND_PAGES = frozenset(r.module for r in ROUTES if r.needs_scope)
GROUPS = tuple(
    (group, tuple(i for i, route in enumerate(ROUTES) if route.group == group))
    for group in ("媒体库", "字幕", "视频处理", "管理与维护")
)
PINNED = tuple(i for i in reversed(range(len(ROUTES))) if not ROUTES[i].group)

# Only queues with explicit local input and no implicit write are drop targets.
LOCAL_QUEUES = {
    "自动化工作台": "receive_drop",
    "字幕缺失检测": "_on_dirs_dropped",
    "批量生成字幕": "_add_paths",
    "视频修复转码": "_on_files_dropped",
    "画面修复（Lada）": "_add_paths",
    "分集合并": "_on_files_dropped",
}


def matches(query: str) -> list[int]:
    words = query.casefold().split()
    hits = []
    for group, indices in (*GROUPS, ("", PINNED)):
        for index in indices:
            route = ROUTES[index]
            text = f"{group} {route.label} {route.icon} {route.aliases}".casefold()
            if all(word in text for word in words):
                hits.append(index)
    return hits
