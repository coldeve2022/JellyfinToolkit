"""NFO 关联修复页面 — 修复 .ts → .mp4 后的 NFO 文件和关联资源。"""

from __future__ import annotations

from ui.services import busy, events, start_task, stop_page

import os
from pathlib import Path
import copy
from ui.services import CallWorker
from ui.workflow import ActionBar, PageHeader
from ui.video_preflight import preview_timer

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QProgressBar,
    QFileDialog,
    QMessageBox,
)

from ui.widgets import (
    LogPanel,
    FileInputActions,
    ScrollableListDialog,
    accept_url_drag,
    receive_url_drop,
    report_input_error,
)
from utils.nfo import read_text_any_encoding


class NFOWorker(QThread):
    """后台 NFO 修复线程。"""

    log = Signal(str)
    progress = Signal(int)
    finished = Signal(int, int)  # 内容修正数, 关联文件重命名数

    def __init__(self, directory: str, parent=None):
        super().__init__(parent)
        self._dir = directory
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True

    def run(self) -> None:
        from utils.nfo import preview_nfo_fixes, execute_nfo_fixes

        try:
            plan = getattr(self, "plan", None)
            if plan is None:
                plan = preview_nfo_fixes([self._dir], lambda: self._stopped)
            result = execute_nfo_fixes(plan, lambda: self._stopped, self.log.emit)
            self.stats = result
            self.progress.emit(100 if not result["cancelled"] and not result.get("fail") else 0)
            self.finished.emit(result["fixed"], result["renamed"])
        except Exception as exc:
            self.stats = {"error": str(exc)}
            self.log.emit("NFO修复失败：" + str(exc))
            self.finished.emit(0, 0)


class NFOPage(QWidget):
    """NFO 关联修复页面 — 支持拖入目录。"""

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        # 必须保存：_ai_check_nfo() 会读 self.cfg.ai_enabled / ai_base_url 等
        self.cfg = cfg
        self._dir: str | None = None
        self._worker: NFOWorker | None = None
        self._preview_worker = None
        self._plan = None
        self._preview_timer = preview_timer(self, lambda: self._preview(automatic=True))
        self.setAcceptDrops(True)
        self._setup_ui()

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        layout.addWidget(PageHeader("NFO 关联修复", "为 .ts 转码后的 .mp4 更新引用及关联文件名。确认后才修改，并保留备份。"))

        dir_row = QHBoxLayout()
        self.dir_label = QLabel("未选择目录")
        self.dir_label.setProperty("cssClass", "path-display")
        dir_row.addWidget(self.dir_label, 1)

        dir_row.addWidget(FileInputActions(self, self._receive_directories, files=False))
        layout.addLayout(dir_row)

        self.progress = QProgressBar()
        self.progress.setValue(0)
        layout.addWidget(QLabel("修复计划与日志"))
        self.log_panel = LogPanel()
        self.log_panel.setPlaceholderText("添加转码后的文件夹。小目录自动预览，含子目录时可手动扫描。")
        layout.addWidget(self.log_panel, 1)

        self.btn_preview = QPushButton("预览修复计划")
        self.btn_preview.setToolTip("只读扫描目录，不会修改文件。")
        self.btn_preview.clicked.connect(self._preview)
        self.btn_start = QPushButton("审阅并修复…")
        self.btn_start.setProperty("cssClass", "accent")
        self.btn_start.clicked.connect(self._start)
        self.btn_start.setEnabled(False)

        self.btn_ai = QPushButton("AI 检查 NFO 冲突")
        self.btn_ai.setToolTip(
            "扫描目录，找出同一视频存在多个 NFO 的目录，用 AI 判断哪个最优、哪些冗余（只给建议，不自动删）。"
        )
        self.btn_ai.clicked.connect(self._ai_check_nfo)

        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop)
        self.status = QLabel("未选择文件夹")
        self._action_footer = ActionBar(
            self.btn_start, secondary=(self.btn_preview,), running=(self.btn_stop,),
            status=self.status, progress=self.progress, more=(self.btn_ai,),
        )
        layout.addWidget(self._action_footer)

    # ── AI 冲突 NFO 检查 ──
    def _preview(self, *, automatic=False):
        self._preview_timer.stop()
        if busy(self):
            return
        if not self._dir:
            self.log_panel.log_warning("请先选择媒体库目录。")
            return
        from utils.nfo import preview_nfo_fixes
        from utils.video_preflight import ManualPreview

        # A failed or cancelled refresh must never leave an older plan executable.
        self._plan = None
        self.btn_start.setEnabled(False)
        self.progress.setValue(0)
        self.log_panel.clear()
        directory, extensions = self._dir, tuple(self.cfg.subtitle_extensions)

        def build(cancel):
            try:
                return preview_nfo_fixes([directory], cancel, subtitle_exts=extensions,
                                         automatic=automatic)
            except ManualPreview as exc:
                return {"manual": str(exc)}

        self._preview_worker = CallWorker(build)
        self._preview_worker.settings = directory, extensions
        self._preview_worker.result.connect(self._show_plan)
        self._start_read(self._preview_worker, "生成 NFO 与关联资源修复计划")

    def _start_read(self, worker, title):
        worker.error.connect(self._read_failed)
        worker.finished.connect(self._read_finished)
        self.btn_stop.setEnabled(start_task(self, worker, title))
        if self.btn_stop.isEnabled():
            self.status.setText(title + "…")
            self.log_panel.log_info(title + "…")
        else:
            self.status.setText("未启动，请查看日志。")

    def _read_failed(self, message):
        self.log_panel.log_error(message)
        self.status.setText("读取失败，请核对目录后重试。")

    def _read_finished(self):
        self.btn_stop.setEnabled(False)
        if self.sender()._stopped:
            self.status.setText("检查已取消。")
            self.log_panel.log_warning("已取消本次检查，未修改文件。")
        elif self.status.text().endswith("…"):
            self.status.setText("检查结束，详见日志。")

    def _show_plan(self, plan):
        if getattr(self.sender(), "_stopped", False):
            return
        if self.sender() and self.sender().settings != (self._dir, tuple(self.cfg.subtitle_extensions)):
            self.status.setText("目录或字幕设置已改变，请重新预览。")
            return
        if isinstance(plan, dict) and plan.get("manual"):
            self.status.setText(f"{plan['manual']}，请点「预览修复计划」。")
            self.log_panel.log_info(self.status.text())
            return
        self._plan = plan
        self.log_panel.clear()
        if not plan:
            self.status.setText("无需修复。")
            self.log_panel.log_info("未找到需要修复的 NFO 或关联文件。")
            return
        for row in plan:
            reason = "可修复" if row["status"] == "ready" else "目标已存在"
            source = os.path.relpath(row["source"], self._dir)
            target = os.path.relpath(row["target"], self._dir)
            change = f"{source} → {target}" if source != target else f"{source}（修正内容）"
            self.log_panel.log_info(f"{change} · {reason}")
        conflicts = sum(row["status"] != "ready" for row in plan)
        if conflicts:
            self.log_panel.log_warning(f"{conflicts} 项存在冲突。请先核对目标，再重新生成计划。")
        self.status.setText(f"{conflicts} 项冲突，请处理后重新预览。" if conflicts
                            else f"共 {len(plan)} 项改动。请核对原路径和目标路径。")
        self.btn_start.setEnabled(not conflicts)

    def _ai_check_nfo(self) -> None:
        if busy(self):
            return
        if not self._dir or not self.cfg.ai_enabled:
            self.log_panel.log_warning("请先添加文件夹。" if not self._dir else "请先在设置中启用 AI。")
            return
        cfg, directory = copy.deepcopy(self.cfg), self._dir

        def check(cancel):
            from collections import defaultdict
            from workers.ai import query_llm

            conflicts = []
            for root, _, files in os.walk(directory):
                if cancel():
                    return []
                by_video = defaultdict(list)
                for filename in files:
                    if filename.lower().endswith(".nfo"):
                        stem = Path(filename).stem.lower()
                        for suffix in (".ts", ".mp4", ".mkv"):
                            if stem.endswith(suffix):
                                stem = stem[: -len(suffix)]
                        by_video[stem].append(filename)
                for names in by_video.values():
                    if len(names) >= 2:
                        conflicts.append((root, names))
            output = []
            for root, names in conflicts[:8]:
                if cancel():
                    break
                records = [
                    name
                    + "\n"
                    + (read_text_any_encoding(os.path.join(root, name)) or "无法读取")[:4000]
                    for name in names
                ]
                prompt = (
                    "以下为同一视频不同NFO的真实内容片段。比较完整性/引用，仅给出建议与不确定性，不执行删除：\n"
                    + "\n".join(records)
                )
                output.append(
                    query_llm(
                        cfg.ai_base_url,
                        cfg.ai_key,
                        cfg.ai_model,
                        [{"role": "user", "content": prompt}],
                        timeout=90,
                    )
                )
            return output

        self._ai_nfo_worker = CallWorker(check)
        self._ai_nfo_worker.result.connect(
            lambda rows: self.log_panel.log_info("\n".join(rows) or "未发现同一视频的NFO冲突。")
        )
        self._start_read(self._ai_nfo_worker, "比较同一视频的 NFO 内容")

    # ── 拖拽支持 ──
    def dragEnterEvent(self, event):
        accept_url_drag(self, event)

    def dropEvent(self, event):
        receive_url_drop(self, event, self._receive_directories)

    def _receive_directories(self, paths):
        if busy(self):
            return
        if len(paths) != 1 or not os.path.isdir(paths[0]):
            report_input_error(
                self, "本页一次处理一个媒体库文件夹。请单独添加文件夹，不要选择文件或多个目录。"
            )
            return
        self._set_dir(paths[0])

    def _set_dir(self, d: str) -> None:
        if busy(self):
            return
        self._dir = d
        self.dir_label.setText(d)
        self.dir_label.setToolTip(d)
        self.status.setText("小目录将自动预览。也可手动预览全部子目录。")
        self._preview_timer.start()
        self.log_panel.clear()
        self.progress.setValue(0)
        self._plan = None
        self.btn_start.setEnabled(False)

    def _browse(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择媒体库目录")
        if d:
            self._set_dir(d)

    def _start(self) -> None:
        if busy(self, mutating=True):
            return
        if not self._dir:
            return
        if (self._plan and self._preview_worker is not None and
                self._preview_worker.settings != (self._dir, tuple(self.cfg.subtitle_extensions))):
            self._plan = None
            self.btn_start.setEnabled(False)
            self.status.setText("目录或字幕设置已改变，请重新预览。")
            return
        if not self._plan or any(row["status"] != "ready" for row in self._plan):
            QMessageBox.information(self, "先审阅计划", "请先只读生成计划，排除关联文件冲突。")
            return
        plan = self._plan
        if not ScrollableListDialog.ask(
            self, title="确认 NFO 修复计划",
            headline=f"将修复 {len(plan)} 项，原文件会保留备份。",
            lines=[(row["source"] + " → " + row["target"] if row["source"] != row["target"]
                    else row["source"] + "（修正内容）") for row in plan],
            ok_text="开始修复",
        ):
            return
        if plan is not self._plan or busy(self, mutating=True):
            self.log_panel.log_warning("计划已变化或另有写入任务，请稍后重新审阅。")
            return

        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.log_panel.clear()
        self.progress.setValue(0)

        self._worker = NFOWorker(self._dir)
        self._worker.plan = list(self._plan)
        self._worker.log.connect(self.log_panel.log)
        self._worker.progress.connect(self.progress.setValue)
        self._worker.finished.connect(self._on_finished)
        if start_task(self, self._worker):
            self.status.setText("正在修复…")
        else:
            self.status.setText("未启动，请查看日志。")
            self.btn_start.setEnabled(True)
            self.btn_stop.setEnabled(False)

    def _stop(self) -> None:
        self._preview_timer.stop()
        stop_page(self)
        self.btn_stop.setEnabled(False)

    def shutdown(self) -> None:
        self._preview_timer.stop()
        stop_page(self)

    def _on_finished(self, fixed: int, renamed: int) -> None:
        self._plan = None
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.log_panel.log("─" * 50)
        stats = getattr(self._worker, "stats", {})
        if stats.get("operations"):
            # The task center may already have cached an empty backup list.
            # No video content changed, so do not enqueue a reanalysis.
            events.media_changed.emit([])
        if stats.get("cancelled") or getattr(self._worker, "_stopped", False):
            self.status.setText("修复已取消，详见日志。")
            self.progress.setValue(0)
            self.log_panel.log_warning(f"已取消；内容修正 {fixed} 项，关联重命名 {renamed} 项。")
        elif stats.get("error") or stats.get("fail"):
            self.status.setText("部分或全部修复失败，请检查日志。")
            self.progress.setValue(0)
            self.log_panel.log_error(
                "NFO修复失败或部分失败：" + str(stats.get("error") or stats.get("fails") or "")
            )
        else:
            self.status.setText(f"内容修正 {fixed} 项，关联重命名 {renamed} 项。")
            self.log_panel.log_success(
                f"NFO修复完成：内容修正 {fixed} 项，关联重命名 {renamed} 项。"
            )
