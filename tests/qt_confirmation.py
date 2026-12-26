"""Identify real confirmation dialogs, including untitled macOS sheets."""
import re
import sys

from PySide6.QtWidgets import QMessageBox


def reviewed_title(dialog):
    title = dialog.windowTitle()
    if not isinstance(dialog, QMessageBox):
        return title
    # QMessageBox ignores the window title on macOS. Match the actual
    # question and its non-destructive default, never just an empty title.
    if (dialog.icon() != QMessageBox.Question or
            dialog.standardButtons() != (QMessageBox.Yes | QMessageBox.No) or
            dialog.defaultButton() != dialog.button(QMessageBox.No)):
        return ""
    text = dialog.text()
    match = ""
    if re.fullmatch(r"恢复选中的 [1-9]\d* 个备份。现有文件冲突时会拒绝覆盖。继续？", text):
        match = "审核恢复计划"
    elif (text.startswith("目标库：") and "\n来源备份：jellyfin.db.backup_" in text
          and text.endswith("\n请先停止服务器。迁移会保留快照，确认继续？")):
        match = "确认数据库迁移目标"
    elif (text.startswith("将拼接 1 个分集组（共 2 个分集），输出格式 ")
          and "输出示例：" in text and "原文件不会删除" in text and text.endswith("继续？")):
        match = "确认合并"
    elif (text.startswith("番号 ") and "合并文件已生成：" in text
          and "原分集及同名 NFO/字幕/图片备份到：" in text and text.endswith("确认吗？")):
        match = "确认替换原文件"
    return match if title == match or (sys.platform == "darwin" and not title) else ""
