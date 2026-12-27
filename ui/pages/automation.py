"""自动化工作台页面。"""

from __future__ import annotations

from ui.services import busy, start_task, stop_page, events


from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QProgressBar,
    QTextEdit,
    QMessageBox,
    QFileDialog,
    QStackedWidget,
    QScrollArea,
    QFrame,
)

from config import ToolkitConfig
from ui.widgets import LogPanel, ScrollableListDialog
from ui.glass import GlassTabWidget, GlassTabs
from ui.forms import Section, check
from ui.workflow import ActionBar, ActionMenu, PageHeader
from workers.automation import AutomationWorker
from ui.services import accept_snapshot, state_context


def _describe_action(action):
    kind = action.get("kind")
    entry = action.get("entry") or {}
    if kind == "jellyfin_clean":
        name = entry.get("name") or entry.get("item_id") or "未知条目"
        tags = "、".join(map(str, entry.get("removed") or []))
        location = entry.get("path") or entry.get("item_id")
        return f"清理标签 · {name} · {location} · 移除 {tags}"
    if kind == "merge":
        return "合并分集 · " + " + ".join(action.get("inputs", [])) + " → " + str(action.get("target"))
    title = {"dedup": "隔离重复版本", "delete": "隔离低分作品", "replace": "替换版本",
             "nfo_fix": "修复 NFO"}.get(kind, kind or "未识别操作")
    parts = [title, action.get("path"), action.get("target"), action.get("reason")]
    return " · ".join(str(part) for part in parts if part)


class AutomationPage(QWidget):
    """把全软件功能串成一条自动化流水线，默认只读，勾选后才执行写操作。"""

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._worker: AutomationWorker | None = None
        self._failed = False
        self._cancelled = False
        self._preview_plan = None
        self._review_inputs = {}
        self._revision = 0
        self._setup_ui()
        events.config_changed.connect(self._invalidate_preview)
        events.media_changed.connect(self._invalidate_preview)
        events.subtitles_changed.connect(self._invalidate_preview)
        events.labels_changed.connect(self._invalidate_preview)

    def _setup_ui(self) -> None:
        from ui.intake import IntakePage
        from ui.workflow_editor import WorkflowEditor

        shell = QVBoxLayout(self)
        shell.setContentsMargins(14, 8, 14, 8)
        shell.setSpacing(5)

        self.btn_load_template = QPushButton("载入模板…")
        self.btn_load_template.clicked.connect(lambda: self._load_workflow())
        self.btn_save_template = QPushButton("保存模板…")
        self.btn_save_template.clicked.connect(lambda: self._save_workflow())
        self.templates = ActionMenu("模板", (self.btn_load_template, self.btn_save_template))
        self.sections = GlassTabs()
        self.sections.setAccessibleName("工作方式")
        self.sections.addTab("全库审计")
        self.sections.addTab("新片入库")
        self.sections.addTab("我的流程")
        self.sections.setFixedWidth(309)
        shell.addWidget(PageHeader("自动化工作台", actions=(self.templates, self.sections)))
        self.modes = QStackedWidget()
        shell.addWidget(self.modes, 1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        audit = QWidget()
        scroll.setWidget(audit)
        self.modes.addWidget(scroll)
        self.intake = IntakePage(self.cfg, self)
        self.modes.addWidget(self.intake)
        self.editor = WorkflowEditor(self.run_editor, self._pick_for_editor)
        self.modes.addWidget(self.editor)
        self.setAcceptDrops(True)
        root = QVBoxLayout(audit)
        root.setContentsMargins(0, 2, 4, 0)
        root.setSpacing(8)

        self.cb_scan_video = check("逐文件检查损坏/不兼容（较慢）")
        self.cb_pixelation_scan = check("画面像素化检查（复用有效缓存）")
        self.cb_release_lookup = check("查询已确认需替换的版本（联网）")
        self.cb_check_old = check("检查旧合并是否损坏")
        self.cb_merge = check("合并已通过检查的分集")
        self.cb_dedup = check("将重复版本移入隔离区")
        self.cb_delete = check("将低分未看作品移入隔离区")
        self.cb_jellyfin = check("清洗 Jellyfin 脏标签")
        groups = QHBoxLayout()
        for label, checks in (
            ("附加检查", (self.cb_scan_video, self.cb_pixelation_scan,
                         self.cb_release_lookup, self.cb_check_old)),
            ("执行时会修改数据", (self.cb_merge, self.cb_dedup, self.cb_delete, self.cb_jellyfin)),
        ):
            box = Section(label)
            for cb in checks:
                box.add(cb)
                cb.toggled.connect(self._invalidate_preview)
            groups.addWidget(box, 1)
        root.addLayout(groups)

        self.btn_audit = QPushButton("只读审计")
        self.btn_audit.setProperty("cssClass", "accent")
        self.btn_audit.clicked.connect(lambda: self._start(False))
        self.btn_run = QPushButton("审阅并执行…")
        self.btn_run.setProperty("cssClass", "danger")
        self.btn_run.clicked.connect(lambda: self._start(True))
        self.btn_run.setEnabled(False)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop)

        self.progress = QProgressBar()
        self.progress.setValue(0)
        self._failed = False

        self.log_panel = LogPanel()
        self.output_tabs = GlassTabWidget()
        self.report_box = QTextEdit()
        self.report_box.setReadOnly(True)
        self.report_box.setPlaceholderText("审计结束后显示各阶段统计和待确认的文件清单。")
        self.output_tabs.addTab(self.report_box, "报告与计划")
        self.output_tabs.addTab(self.log_panel, "运行日志")
        root.addWidget(self.output_tabs, 1)
        self.followups = QWidget()
        row = QHBoxLayout(self.followups)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QLabel("加入处理清单"), 1)
        self.destinations = {}
        for name in ("批量生成字幕", "视频修复转码"):
            button = QPushButton()
            button.setToolTip("把审计结果追加到目标清单，不会自动开始处理")
            button.clicked.connect(lambda _, target=name: self._send_results(target))
            self.destinations[name] = button
            row.addWidget(button)
        self.followups.hide()
        root.addWidget(self.followups)
        self.output_tabs.currentChanged.connect(self._show_followups)
        self.next_action = QLabel("选择需要的步骤后，先做只读审计。")
        self.next_action.setProperty("cssClass", "subtitle")
        self._action_footer = ActionBar(self.btn_audit, secondary=(self.btn_run,),
                                        running=(self.btn_stop,), progress=self.progress)
        self._action_footer.set_leading(self.next_action)
        self.btn_run.hide()
        shell.addWidget(self._action_footer)
        self.sections.currentChanged.connect(self._mode)

    def _mode(self, index):
        self.modes.setCurrentIndex(index)
        self.templates.setVisible(index == 0)
        self._action_footer.setVisible(index == 0)
        bar = getattr(self.window(), "scope_bar", None)
        if bar is not None and self.isVisible():
            bar.set_context(index == 0)

    def receive_intake(self, paths):
        if self.intake.running or busy(self):
            return False
        self.sections.setCurrentIndex(1)
        if not paths:
            return True
        return self.intake.receive(paths, from_library=True)

    def _pick_for_editor(self, folder):
        self.intake._pick(folder, receiver=lambda paths: self.run_editor(paths, dropped=False))

    def run_editor(self, paths, *, dropped=True):
        try:
            recipe = self.editor.current()
        except ValueError as exc:
            self.editor.notice.setText(str(exc))
            return False
        return self._start_recipe(paths, recipe, dropped=dropped)

    def receive_drop(self, paths):
        """Sidebar drops use only an explicitly saved default, never an unsaved edit."""
        import sqlite3
        try:
            recipe = self.editor.store.get()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.editor.notice.setText(f"读取默认流程失败 · {exc}")
            self.sections.setCurrentIndex(2)
            return False
        return self._start_recipe(paths, recipe) if recipe else self.receive_intake(paths)

    def _start_recipe(self, paths, recipe, *, dropped=True):
        if not paths or busy(self) or busy(self.intake) or self.intake.running:
            self.editor.notice.setText("工作台已有任务正在进行。请在任务中心查看进度。")
            return False
        started = self.intake.start_recipe(paths, recipe, dropped=dropped)
        if started:
            self.sections.setCurrentIndex(1)
        else:
            self.editor.notice.setText(self.intake.notice.text())
        return started

    def dragEnterEvent(self, event):
        from ui.widgets import accept_url_drag
        if busy(self) or self.intake.running:
            event.ignore()
            return
        accept_url_drag(self, event)

    def dropEvent(self, event):
        from ui.widgets import receive_url_drop
        receiver = self.run_editor if self.sections.currentIndex() == 2 else self.receive_drop
        receive_url_drop(self, event, receiver)

    def _options(self, apply_all: bool) -> dict:
        return {
            "scan_video": self.cb_scan_video.isChecked(),
            "pixelation_scan": self.cb_pixelation_scan.isChecked(),
            "release_lookup": self.cb_release_lookup.isChecked(),
            "check_old": self.cb_check_old.isChecked(),
            "apply_merge": apply_all and self.cb_merge.isChecked(),
            "apply_dedup": apply_all and self.cb_dedup.isChecked(),
            "apply_delete": apply_all and self.cb_delete.isChecked(),
            "apply_jellyfin_clean": apply_all and self.cb_jellyfin.isChecked(),
            "refresh_library": True,
            "selected_actions": [
                name
                for name, checkbox in (
                    ("merge", self.cb_merge),
                    ("dedup", self.cb_dedup),
                    ("delete", self.cb_delete),
                    ("jellyfin_clean", self.cb_jellyfin),
                )
                if checkbox.isChecked()
            ],
            "approved_plan_id": self._preview_plan["id"]
            if apply_all and self._preview_plan
            else "",
        }

    def _invalidate_preview(self, *args):
        self._revision += 1
        self._review_inputs.clear()
        self.followups.hide()
        if self._preview_plan:
            self.report_box.setPlainText("之前的计划已失效，请按当前选项重新执行只读审计。")
        self._preview_plan = None
        if hasattr(self, "btn_run"):
            self.btn_run.setEnabled(False)
            self.btn_run.hide()
            self.next_action.setText("步骤或范围已更改，请重新审计。")

    def _show_followups(self, *_):
        self.followups.setVisible(bool(self._review_inputs) and self.output_tabs.currentIndex() == 0)

    def _offer_results(self, stages):
        health = stages.get("repair_report") or {}
        inputs = {
            "批量生成字幕": (stages.get("subtitles") or {}).get("items", []),
            "视频修复转码": [*health.get("corrupted", []), *health.get("incompatible", [])],
        }
        for name, paths in inputs.items():
            # Failed probes are deliberately left out of repair candidates.
            valid = tuple(dict.fromkeys(path for path in paths if isinstance(path, str) and path))
            button = self.destinations[name]
            button.setVisible(bool(valid))
            if valid:
                self._review_inputs[name] = valid
                button.setText(f"{name}  ·  {len(valid)} 项")
        self._show_followups()

    def _send_results(self, name):
        paths = self._review_inputs.get(name)
        if not paths or busy(self) or not self._preview_plan:
            self.next_action.setText("请等审计完成后再转交有效结果。")
            return
        send = getattr(self.window(), "open_queue", None)
        if callable(send):
            send(name, paths)

    def _start(self, apply_all: bool) -> None:
        if busy(self, mutating=apply_all):
            return
        if self._worker and self._worker.isRunning():
            return
        if apply_all:
            if not self._preview_plan:
                QMessageBox.information(
                    self,
                    "先生成计划",
                    "先执行只读审计并审阅具体目标；更改配置/选项后需要重新生成计划。",
                )
                return
            actions = self._preview_plan.get("actions", [])
            if not actions:
                QMessageBox.information(self, "没有操作", "本次计划没有可执行的写入动作。")
                return
            plan = self._preview_plan
            lines = [_describe_action(action) for action in actions]
            if not ScrollableListDialog.ask(
                    self, title="二次确认", headline=f"执行已审阅的 {len(actions)} 项操作",
                    lines=lines, ok_text="确认执行"):
                return
            if plan is not self._preview_plan or busy(self, mutating=True):
                return
        options = self._options(apply_all)
        # A failed rescan, rejected worker or cancelled execution cannot revive an old approval.
        self._invalidate_preview()
        self.btn_audit.setEnabled(False)
        self.btn_run.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.progress.setValue(0)
        self._failed = False
        self._cancelled = False
        self.log_panel.clear()
        self.report_box.clear()
        self.output_tabs.setCurrentWidget(self.log_panel)

        self.next_action.setText("正在执行已确认的计划…" if apply_all else "正在审计当前范围…")
        self._worker = AutomationWorker(self.cfg, options)
        self._worker.audit_revision = self._revision
        self._worker.log.connect(self.log_panel.log)
        self._worker.progress.connect(self.progress.setValue)
        self._worker.report_ready.connect(self._on_report)
        self._worker.error.connect(self._on_error)
        self._worker.finished.connect(self._on_finished)
        if not start_task(
            self,
            self._worker,
            "执行已审核自动化计划" if apply_all else "全库只读审计",
            mutating=apply_all,
        ):
            self._on_error("任务未启动，请在任务中心查看当前操作。")
            self._on_finished()

    def _stop(self) -> None:
        if self._worker and self._worker.isRunning():
            self._worker.stop()
            self.log_panel.log_warning("已请求停止，等待当前阶段结束。")

    def _on_report(self, report: dict) -> None:
        self._review_inputs.clear()
        self.followups.hide()
        if report.get("status") == "planned" and getattr(
            self.sender(), "audit_revision", self._revision
        ) != self._revision:
            self._on_error("审计期间输入、配置或反馈已变化，请重新审计。")
            return
        previous_context = state_context(self.cfg)
        score = report.get("stages", {}).get("score")
        if report.get("status") == "planned" and isinstance(score, dict):
            if not accept_snapshot(self, score):
                report = dict(report, status="failed", error=score.get("error", "库结果已失效"))
        changed_context = previous_context != state_context(self.cfg)
        self._cancelled = report.get("status") == "cancelled"
        self._failed = not self._cancelled and (
            report.get("status") == "failed" or bool(report.get("error")))
        self._preview_plan = (
            report.get("plan")
            if report.get("status") == "planned" and not changed_context and not self._failed
            else None
        )
        status = report.get("status")
        if status not in ("planned", "succeeded", "failed", "cancelled"):
            self._on_error("未收到完整的执行报告，请核对处理结果。")
            return
        if self._failed and self._worker:
            self._worker.stats = {"status": "failed", "error": report.get("error") or "未能应用执行报告"}
        rows = [{"planned": "审计完成", "succeeded": "执行完成", "cancelled": "已取消",
                 "failed": "执行失败"}.get(status, "未确认完成")]
        stages = report.get("stages", {})
        for stage, title, columns in (
            ("collect", "采集", {"items": "条目", "paths": "路径", "remote_items": "仅远程"}),
            ("subtitles", "字幕", {"missing": "缺失"}),
            ("dedup_report", "重复", {"groups": "分组", "candidates": "候选"}),
            ("merge_plan", "合并", {"ready": "可合并", "needs_review": "待审阅", "conflict": "冲突"}),
            ("repair_report", "视频", {"corrupted": "损坏", "incompatible": "不兼容",
                                       "probe_failed": "无法检测"}),
        ):
            data = stages.get(stage) or {}
            details = []
            for key, label in columns.items():
                if key in data:
                    value = data[key]
                    details.append(f"{label} {len(value) if isinstance(value, list) else value}")
            if details:
                rows.append(title + "    " + " · ".join(details))
        rows.extend(str(warning) for warning in report.get("warnings", []))
        if self._preview_plan and not self._preview_plan.get("actions"):
            rows.append("本次没有可执行的写入操作。")
        actions = (report.get("plan") or {}).get("actions", [])
        if self._preview_plan:
            rows.extend(_describe_action(action) for action in actions)
        elif "operations" in report:
            results = {row["id"]: row for row in report["operations"]}
            applied = sum(r["state"] == "succeeded" for r in results.values())
            failed = sum(r["state"] == "failed" for r in results.values())
            protected = sum(r["state"] == "protected" for r in results.values())
            rows.insert(1, f"成功 {applied} · 失败 {failed} · 受保护跳过 {protected} · "
                           f"未完成 {len(actions) - applied - failed - protected}")
            labels = {"succeeded": "已执行", "protected": "已保护", "failed": "失败", "cancelled": "已取消"}
            for action in actions:
                outcome = results.get(action.get("id"), {})
                label = labels.get(outcome.get("state"), "未确认执行")
                rows.append(f"{label} · {_describe_action(action)}")
                detail = outcome.get("detail")
                if isinstance(detail, str) and detail and outcome.get("state") != "succeeded":
                    rows.append(detail)
            if results:
                events.media_changed.emit([])
        if report.get("error"):
            rows.append("错误：" + str(report["error"]))
        if changed_context:
            rows.append("已确认实际媒体库/观看用户。旧配置创建的计划已失效，请重新执行只读审计。")
        self.report_box.setPlainText("\n".join(rows))
        self.output_tabs.setCurrentWidget(self.report_box)
        if self._preview_plan:
            self._offer_results(stages)

    def _on_error(self, message: str) -> None:
        self._failed = True
        self._invalidate_preview()
        if self._worker:
            self._worker.stats = {"status": "failed", "error": str(message)}
        if not self.report_box.toPlainText():
            self.report_box.setPlainText("未完成 · " + str(message))
        self.log_panel.log_error(f"自动化失败：{message}")

    def _on_finished(self) -> None:
        if self._failed or self._cancelled or getattr(self._worker, "_stopped", False):
            self._invalidate_preview()
        self.btn_audit.setEnabled(True)
        count = len((self._preview_plan or {}).get("actions", []))
        self.btn_run.setEnabled(bool(count))
        self.btn_run.setVisible(bool(count))
        self.next_action.setText(
            "任务失败，请查看报告与日志。" if self._failed else
            "已取消，执行前需重新审计。" if self._cancelled or getattr(self._worker, "_stopped", False) else
            f"共 {count} 项待确认，请先核对报告。" if count else
            "审计结束，无待执行项。" if self._preview_plan else "请查看报告并核对结果。"
        )
        self.btn_stop.setEnabled(False)
        if self._failed:
            self.progress.setValue(0)
            self.log_panel.log_error("自动化失败，请查看执行报告和失败步骤。")
        elif self._cancelled or getattr(self._worker, "_stopped", False):
            self.progress.setValue(0)
            self.log_panel.log_warning("自动化已取消。")
        else:
            self.progress.setValue(100)
            self.log_panel.log_success("自动化已完成。")

    def shutdown(self) -> None:
        stop_page(self.intake)
        stop_page(self)

    def _save_workflow(self, path=None):
        if busy(self):
            return
        import json
        from pathlib import Path

        if path is None:
            path, _ = QFileDialog.getSaveFileName(self, "保存工作流模板", "", "JSON (*.json)")
        if not path:
            return
        flags = {
            name: getattr(self, "cb_" + name).isChecked()
            for name in ("scan_video", "check_old", "merge", "dedup", "delete", "jellyfin",
                         "pixelation_scan", "release_lookup")
        }
        try:
            Path(path).write_text(
                json.dumps({"version": 1, "steps": flags}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self.log_panel.log_success("已保存模板 · " + Path(path).name)
            self.output_tabs.setCurrentWidget(self.log_panel)
        except OSError as exc:
            QMessageBox.warning(self, "保存失败", str(exc))

    def _load_workflow(self, path=None):
        if busy(self):
            return
        import json
        from pathlib import Path

        if path is None:
            path, _ = QFileDialog.getOpenFileName(self, "载入工作流模板", "", "JSON (*.json)")
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            flags = data["steps"]
            names = ("scan_video", "check_old", "merge", "dedup", "delete", "jellyfin")
            if (
                data.get("version") != 1
                or not isinstance(flags, dict)
                or any(type(flags.get(name)) is not bool for name in names)
            ):
                raise ValueError("不支持的工作流模板。")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            QMessageBox.warning(self, "载入失败", str(exc))
            return
        self._invalidate_preview()
        for name in names:
            getattr(self, "cb_" + name).setChecked(flags[name])
        for name in ("pixelation_scan", "release_lookup"):
            getattr(self, "cb_" + name).setChecked(flags.get(name) is True)
        self.log_panel.log("已载入步骤模板；请先只读审计，审阅本次实际目标。")
        self.output_tabs.setCurrentWidget(self.log_panel)
