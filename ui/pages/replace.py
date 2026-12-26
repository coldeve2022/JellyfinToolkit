"""Reviewed local video version management with preserved inheritance snapshots."""

from __future__ import annotations

from ui.services import busy, start_task, stop_page

import os
import json
import hashlib
import uuid
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import QThread, Signal, Qt, QUrl
from PySide6.QtGui import QCursor, QDesktopServices
from PySide6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QLabel,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QSizePolicy,
    QComboBox,
    QMessageBox,
    QMenu,
)

from config import ToolkitConfig

from ui.glass import GlassTabWidget
from ui.workflow import ActionBar, PageHeader
from ui.video_preflight import preview_timer
from utils.video_preflight import ManualPreview, direct_files
from ui.widgets import (DragDropListWidget, LogPanel, FileInputActions,
                        ScrollableListDialog)
from utils.censor_tags import update_jellyfin_db_tags
from utils.nfo import update_nfo_censor_tags
from utils.nfo_source import find_nfo
from ui.services import CallWorker, events, after_stopped
from utils.media_upgrade import MediaUpgradeService
from utils.replacement import mark_duplicate_targets

_UPGRADE_RUNNABLE = ('ready', 'container_convert')

#: 配对状态的中文名（原来直接把 ready / ambiguous 抛给用户看）
_UPGRADE_STATUS = {
    'ready': '就绪',
    'ambiguous': '要选版本',
    'container_convert': '要转封装',
    'not_found': '没找到新版本',
    'conflict': '冲突',
    'blocked': '已阻止',
    'replaced': '已替换',
    'needs_attention': '待核对',
    'verified': '已核对',
    'failed': '失败',
    'cancelled': '已取消',
}


def apply_candidate_choice(rows, index, path) -> bool:
    """把第 ``index`` 行要用的新版本定成 ``path``。

    纯函数：只改传入的行数据，不碰界面。UI 负责弹菜单，这里负责改状态 ——
    这样"能不能选、选完变什么"可以直接测。
    """
    if not isinstance(rows, list) or not (0 <= index < len(rows)):
        return False
    entry = rows[index]
    candidates = entry.get('candidates') or []
    if path not in candidates:
        return False
    if path != entry.get('target'):
        entry['target_identity'] = None
    entry['target'] = path
    entry['convert_container'] = Path(entry['source']).suffix.lower() != Path(path).suffix.lower()
    entry['status'] = 'container_convert' if entry['convert_container'] else 'ready'
    entry['error'] = ''
    # 标记"这是用户手动从候选里指定的"：保存快照时不能拿重新预览的结果
    # 严格比对 target —— 重新预览时这一行仍然是多候选（target 为空），
    # 严格比会判定"计划已变化"，于是保存失败、让你重新预览、又回到待选 —— 死循环。
    entry['chosen'] = True
    mark_duplicate_targets(rows)
    return True


def drop_plan_row(rows, index) -> bool:
    """从配对计划里移除一行（踢出无法解决的文件，让其余继续）。

    ``not_found``（没有新版本）、``conflict``（多行抢同一个原文件）这类问题
    没法靠"选一个"解决；没有移除入口的话，一行就能卡住整批。
    """
    if not isinstance(rows, list) or not (0 <= index < len(rows)):
        return False
    del rows[index]
    mark_duplicate_targets(rows)
    return True


class ReplaceWorker(QThread):
    """后台替换线程 — 索引原库后匹配 restored 文件。

    安全策略：执行已审阅的同一匹配计划；保留事务备份和日志，
    失败回滚，成功后可在任务中心恢复。
    """

    log = Signal(str)
    finished = Signal(int, int)  # 成功数, 未匹配数

    def __init__(
        self,
        restored_paths: list[str],
        library_paths: list[str],
        marker: str = "restored",
        cfg: ToolkitConfig | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self._restored = restored_paths
        self._library = library_paths
        self._marker = marker
        self._cfg = cfg
        self._db_backed_up = False
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True

    def run(self) -> None:
        from utils.replacement import preview_replacements, execute_replacements

        try:
            plan = getattr(self, "plan", None)
            if plan is None:
                plan = preview_replacements(
                    self._restored, self._library, self._marker, lambda: self._stopped
                )
            stats = execute_replacements(plan, should_stop=lambda: self._stopped, log=self.log.emit)
            self.stats = stats
            stats['metadata'] = []
            sync_tags = bool(getattr(self._cfg, "sync_uncensored_tags", True))
            if not sync_tags:
                self.log.emit("设置已关闭标签同步，未改动 NFO 或数据库标签。")
            for operation in stats.get("operations", []):
                if sync_tags and operation.get("ok") and not self._stopped:
                    try:
                        outcome = self._sync_censor_metadata(operation["target"])
                    except Exception as exc:
                        outcome = dict(target=operation['target'], status='failed', error=str(exc))
                        self.log.emit(f'文件已替换；元数据同步失败：{exc}')
                    stats['metadata'].append(outcome)
            stats['metadata_failed'] = sum(row.get('status') == 'failed' for row in stats['metadata'])
            if stats['metadata_failed']:
                stats.setdefault('error', f"文件替换后有 {stats['metadata_failed']} 项标签同步失败")
            self.finished.emit(stats["ok"], stats["fail"])
        except Exception as exc:
            self.stats = {"error": str(exc)}
            self.log.emit(f"替换失败：{exc}")
            self.finished.emit(0, 1)

    def _sync_censor_metadata(self, target: str) -> dict:
        """替换成功后同步 NFO 与 Jellyfin 数据库的“有码 → 无码破解”。"""
        nfo = find_nfo(target)
        result = dict(target=target, status='completed', nfo='skipped', server='skipped')
        if nfo:
            ok, detail = update_nfo_censor_tags(nfo)
            result['nfo'] = 'completed' if ok else 'failed'
            result['nfo_detail'] = detail
            if not ok:
                result['status'] = 'failed'
            self.log.emit(("  ✅ " if ok else "  ⚠️ ") + f"NFO 标签：{detail}")
        else:
            self.log.emit("  ⚠️ 未找到同名 NFO，跳过 NFO 标签同步")

        if not self._cfg or getattr(self._cfg, "library_source", "") == "api":
            self.log.emit("  未选择本地库，跳过 Jellyfin 数据库标签同步")
            return result
        db_path = getattr(self._cfg, "jellyfin_db_path", "")
        if not db_path or not Path(db_path).exists():
            self.log.emit(
                "  ⚠️ 未找到本地库文件，跳过数据库标签同步"
                f"（配置值：{db_path or '空'}）。\n"
                "     换名后的条目会在服务器下次扫描时自动更新；"
                "若使用 Emby 或「服务器 API」模式，请在服务器端刷新媒体库。"
            )
            return result
        backup = not self._db_backed_up
        ok, detail = update_jellyfin_db_tags(db_path, target, backup=backup, log=self.log.emit)
        if ok:
            self._db_backed_up = True
        result['server'] = 'completed' if ok else 'failed'
        result['server_detail'] = detail
        if not ok:
            result['status'] = 'failed'
        self.log.emit(("  ✅ " if ok else "  ⚠️ ") + f"Jellyfin 数据库：{detail}")
        return result


def _configuration_key(cfg, *, legacy_theme=None):
    context = {key: value for key, value in vars(cfg).items() if key not in ("theme", "reduce_motion")}
    if legacy_theme is not None:
        context["theme"] = legacy_theme
    return hashlib.sha256(json.dumps(context, sort_keys=True, default=str).encode()).hexdigest()


def _matches_configuration_key(cfg, saved_key):
    # v3.30.2 hashed the theme. Support either old palette on verification
    # without weakening any viewer, data source, path or credential checks.
    return any(saved_key == _configuration_key(cfg, legacy_theme=theme)
               for theme in (None, "dark", "light"))


def _save_upgrade_reference(data_dir, prepared, context_key, state):
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    reference = {key: prepared[key] for key in ('snapshot_id', 'snapshot_path', 'snapshot_sha256')}
    reference.update(context_key=context_key, state=state)
    temporary = data_dir / ('latest-' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as fh:
            json.dump(reference, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, data_dir / 'latest.json')
    finally:
        temporary.unlink(missing_ok=True)


class UpgradeWorker(QThread):
    """Generic owned worker: never invokes ReplaceWorker or metadata tag updaters."""
    result = Signal(object)
    error = Signal(str)
    log = Signal(str)

    def __init__(self, cfg, data_dir, phase, payload):
        super().__init__()
        self.cfg = deepcopy(cfg)
        self.data_dir = Path(data_dir)
        self.phase = phase
        self.payload = deepcopy(payload)
        self._stopped = False

    def stop(self):
        self._stopped = True
        self.requestInterruption()

    def _save_reference(self, prepared, state):
        try:
            _save_upgrade_reference(self.data_dir, prepared, _configuration_key(self.cfg), state)
        except (OSError, ValueError, KeyError):
            self.log.emit('上次快照引用未能保存；已生成的独立快照及文件操作日志仍保留。')

    def run(self):
        def cancel():
            return self._stopped
        try:
            if self.phase == "preview" and getattr(self, "automatic", False):
                direct_files(self.payload[0] + self.payload[1], 64)
            service = MediaUpgradeService(self.cfg, data_dir=self.data_dir)
            if self.phase == 'preview':
                value = service.preview(*self.payload, cancel=cancel, hash_files=False)
            elif self.phase == 'prepare':
                value = service.prepare(self.payload, cancel=cancel, log=self.log.emit)
                self._save_reference(value, 'prepared')
            elif self.phase == 'execute':
                value = service.execute(self.payload, cancel=cancel, log=self.log.emit)
                self._save_reference(self.payload, 'executed')
            elif self.phase == 'verify':
                value = service.verify(self.payload, cancel=cancel, log=self.log.emit)
                failures = [r for r in value.get("rows", []) if r.get("status") != "verified"
                            and not r.get("local_only")]
                if failures:
                    value["error"] = failures[0].get("error") or "继承核对未通过"
                elif not value.get("rows"):
                    value["error"] = "没有可核对的记录"
            elif self.phase == 'reload':
                latest = self.data_dir / 'latest.json'
                if not latest.exists():
                    raise ValueError('还没有保存过快照。请先预览配对，再选择「审阅并替换…」。')
                reference = json.loads(latest.read_text(encoding='utf-8'))
                if not _matches_configuration_key(self.cfg, reference.get('context_key')):
                    raise ValueError('上次快照属于其他服务器/配置；请重新预览并保存快照')
                prepared = service.load_snapshot(reference['snapshot_id'], reference['snapshot_sha256'])
                value = {'prepared': prepared, 'state': reference.get('state')}
            else:
                raise ValueError('未知版本管理阶段')
            # Mutation results must be reported even when stop was requested,
            # so the page can notify other views about changed/recovered files.
            if not self._stopped or self.phase == 'execute':
                self.result.emit(value)
        except ManualPreview as exc:
            if not self._stopped:
                self.result.emit({"manual": str(exc)})
        except Exception as exc:
            if not self._stopped:
                self.error.emit(str(exc))


class ReplacePage(QWidget):
    """Table-first version upgrades; legacy restored pairing remains available."""

    def __init__(self, cfg: ToolkitConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._worker = None
        self._plan = None
        self._prepared = None
        self._executed = False
        self._revision = 0
        self._prepared_context = None
        self._report_path = None
        self._preview_timer = preview_timer(self, self._auto_preview)
        self._setup_ui()
        self.list_restored.paths_changed.connect(self._queue_changed)
        self.list_library.paths_changed.connect(self._queue_changed)
        events.config_changed.connect(self._invalidate_plan)

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 10)
        layout.setSpacing(8)
        self.intake_button = QPushButton("从库匹配新片")
        self.intake_button.setToolTip("将左侧的新文件交给新片入库，按编号从当前媒体库寻找旧版。保留此页清单。")
        self.intake_button.clicked.connect(self._to_intake)
        layout.addWidget(PageHeader("视频版本管理", "手动对照新旧文件。只有新片时，可从库中匹配旧版。",
                                    actions=(self.intake_button,)))
        self.match_mode = QComboBox()
        self.match_mode.setAccessibleName("配对方式")
        self.match_mode.addItem('通用本地版本：按完整标识配对并保留元数据', 'upgrade')
        self.match_mode.addItem('兼容：按 restored 文件名配对', 'restored')
        self.match_mode.addItem('兼容：按作品标识配对本地候选', 'release')
        self.match_mode.currentIndexChanged.connect(self._queue_changed)
        layout.addWidget(self.match_mode)
        splitter = QSplitter()
        splitter.setChildrenCollapsible(False)
        splitter.setMaximumHeight(134)
        for label, callback, role, attribute in (
            ('本地新版本 / 文件夹', self._add_to_restored, 'restored', 'list_restored'),
            ('媒体库原文件 / 文件夹', self._add_to_library, 'library', 'list_library')):
            box = QWidget()
            column = QVBoxLayout(box)
            column.setContentsMargins(0, 0, 6, 0)
            heading = QLabel(label)
            column.addWidget(heading)
            column.addWidget(FileInputActions(self, callback, role=role))
            paths = DragDropListWidget()
            paths.setAccessibleName(label)
            paths.setMinimumHeight(50)
            paths.setMaximumHeight(78)
            paths.paths_changed.connect(
                lambda items, title=heading, name=label: title.setText(f"{name}  ·  {len(items)}")
            )
            paths.files_dropped.connect(callback)
            column.addWidget(paths)
            setattr(self, attribute, paths)
            splitter.addWidget(box)
        layout.addWidget(splitter)
        self.pairs = QTableWidget(0, 5)
        self.pairs.setHorizontalHeaderLabels(['本地新版本', '保留路径的原文件', '完整标识', '状态', '元数据 / 用户状态'])
        self.pairs.setEditTriggers(QTableWidget.NoEditTriggers)
        self.pairs.setSelectionBehavior(QTableWidget.SelectRows)
        self.pairs.setWordWrap(False)
        self.pairs.cellDoubleClicked.connect(self._choose_candidate)
        self.pairs.setContextMenuPolicy(Qt.CustomContextMenu)
        self.pairs.customContextMenuRequested.connect(self._pair_menu)
        self.pairs.setProperty('taskInteractive', True)
        self.pairs.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.pairs.horizontalHeader().setStretchLastSection(True)
        for col, width in enumerate((150, 170, 100, 95)):
            self.pairs.setColumnWidth(col, width)
        self.pairs.setMinimumHeight(116)
        self.results = GlassTabWidget()
        self.results.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.results.setMinimumHeight(150)
        self.results.addTab(self.pairs, "配对结果")
        self.log_panel = LogPanel()
        self.results.addTab(self.log_panel, "处理日志")
        layout.addWidget(self.results, 1)
        for attribute, text, callback in (
            ('btn_preview', '预览配对', self._preview),
            ('btn_start', '审阅并替换…', self._start),
            ('btn_verify', '核对继承', self._verify_upgrade),
            ('btn_reload', '载入上次记录', self._reload_upgrade),
            ('btn_records', '查看记录', self._open_records),
            ('btn_stop', '停止', self._stop)):
            button = QPushButton(text)
            button.clicked.connect(callback)
            setattr(self, attribute, button)
        self.btn_start.setProperty('cssClass', 'accent')
        self.btn_clear = QPushButton("清空配对清单")
        self.btn_clear.setToolTip("移除两侧输入和预览结果，磁盘文件保持不变。")
        self.btn_clear.clicked.connect(self._clear)
        self.stats = QLabel('分别加入本地新版本和媒体库原文件，再预览配对。')
        self.stats.setWordWrap(True)
        self.stats.setProperty('cssClass', 'muted-label')
        self._action_footer = ActionBar(
            self.btn_start, secondary=(self.btn_preview, self.btn_verify),
            running=(self.btn_stop,), status=self.stats,
            more=(self.btn_reload, self.btn_records, None, self.btn_clear),
        )
        layout.addWidget(self._action_footer)
        self._sync_buttons()

    def _to_intake(self):
        open_batch = getattr(self.window(), "open_intake", None)
        if not callable(open_batch) or busy(self):
            self.stats.setText("请在主窗口中使用，并等待当前任务结束。")
            return
        paths = [item.data(Qt.UserRole) for item in self.list_restored.selectedItems()]
        open_batch(paths or self.list_restored.get_all_paths())

    def _generic(self):
        return self.match_mode.currentData() == 'upgrade'

    def _context(self):
        return self._revision, _configuration_key(self.cfg)

    def _sync_buttons(self):
        rows = self._plan.get('rows', []) if isinstance(self._plan, dict) else (self._plan or [])
        # "要转封装"和"就绪"一样能执行：转换是程序自己做的，不需要用户干预
        ready = bool(rows) and all(row.get('status') in _UPGRADE_RUNNABLE for row in rows)
        prepared_rows = self._prepared.get('rows', []) if self._prepared else []
        prepared_ready = bool(prepared_rows) and all(
            row.get('status') in _UPGRADE_RUNNABLE for row in prepared_rows)
        self.btn_verify.setVisible(self._generic() and self._executed)
        self.btn_reload.setEnabled(self._generic())
        self.btn_records.setEnabled(self._generic())
        self.btn_start.setEnabled((prepared_ready or ready)
                                  and not self._executed if self._generic() else ready)
        self.btn_verify.setEnabled(self._generic() and bool(self._prepared) and self._executed)
        self.btn_stop.setEnabled(busy(self))

    def _queue_changed(self, *_):
        self._invalidate_plan()
        if not self.list_restored.count() or not self.list_library.count():
            return
        if self._generic() and self.list_restored.count() + self.list_library.count() <= 64:
            self.stats.setText("小批本地文件将自动配对，也可点「预览配对」立即检查。")
            self._preview_timer.start()
        else:
            self.stats.setText("兼容模式或大批量清单请点「预览配对」。")

    def _auto_preview(self):
        if self._generic() and self._plan is None:
            self._preview(automatic=True)

    def _invalidate_plan(self, *args):
        self._preview_timer.stop()
        self._revision += 1
        self._plan = None
        self._prepared = None
        self._prepared_context = None
        self._executed = False
        if isinstance(self._worker, UpgradeWorker) and self._worker.isRunning():
            self._worker.stop()
        self.pairs.setRowCount(0)
        self.stats.setText('分别加入本地新版本和媒体库原文件，再预览配对。'
                           if not self.list_restored.count() or not self.list_library.count()
                           else '输入或设置已变化，请重新预览配对。')
        self._sync_buttons()
        self.btn_start.setEnabled(False)
        if busy(self):
            after_stopped(self, self._sync_buttons)

    def _run_upgrade(self, phase, payload, *, review=False, automatic=False):
        from config import DATA_DIR
        context = self._context()
        worker = UpgradeWorker(deepcopy(self.cfg), Path(DATA_DIR) / 'media_upgrades', phase, payload)
        worker.automatic = automatic
        self._worker = worker
        worker.log.connect(self.log_panel.log)
        worker.error.connect(self._report_error)
        worker.result.connect(lambda result: self._upgrade_result(phase, result, context, review=review))
        worker.finished.connect(lambda: after_stopped(self, self._sync_buttons))
        self.btn_stop.setEnabled(True)
        started = start_task(self, worker, {'preview': '预览本地视频版本配对', 'prepare': '保存版本继承快照',
            'execute': '按已审阅快照替换本地视频', 'verify': '验证版本元数据和用户状态继承',
            'reload': '载入上次版本继承快照'}[phase], mutating=phase == 'execute')
        self.btn_stop.setEnabled(started)

    def _report_error(self, message):
        self.log_panel.log_error(message)
        self.stats.setText("操作失败，请查看处理日志。")
        self.results.setCurrentWidget(self.log_panel)

    def _preview(self, *, automatic=False):
        self._preview_timer.stop()
        if busy(self):
            return
        restored, library = self.list_restored.get_all_paths(), self.list_library.get_all_paths()
        if not restored or not library:
            message = '请先添加' + ('本地新版本。' if not restored else '媒体库原文件。')
            self.stats.setText(message)
            self.log_panel.log_warning(message)
            return
        self._invalidate_plan()
        if self._generic():
            self.stats.setText("正在只读配对，尚未创建快照…")
            self._run_upgrade('preview', (restored, library), automatic=automatic)
            return
        from utils.replacement import preview_replacements, preview_release_replacements
        mode = self.match_mode.currentData()
        marker = self.cfg.restored_suffix_marker
        context = self._context()
        self._worker = CallWorker(lambda cancel: preview_release_replacements(restored, library, cancel)
            if mode == 'release' else preview_replacements(restored, library, marker, cancel))
        self._worker.result.connect(lambda plan: self._show_plan(plan) if context == self._context() else None)
        self._worker.error.connect(self._report_error)
        self._worker.finished.connect(lambda: after_stopped(self, self._sync_buttons))
        self.btn_stop.setEnabled(start_task(self, self._worker, '生成本地视频配对计划'))

    def _show_plan(self, plan):
        if isinstance(plan, dict) and plan.get("manual"):
            self.stats.setText(f"{plan['manual']}，请点「预览配对」。")
            return
        self._plan = plan
        rows = plan.get('rows', []) if isinstance(plan, dict) else plan
        self._render_rows(rows)
        self._sync_buttons()
        if not rows:
            self.stats.setText('没有可配对的视频，请检查输入目录、文件名和配对方式。')
        elif all(row.get("status") in _UPGRADE_RUNNABLE for row in rows):
            self.stats.setText(f'配对计划 {len(rows)} 项，可审阅并替换。')
        elif self._generic():
            self.stats.setText(f'配对计划 {len(rows)} 项。双击选择原文件，或右键移除冲突项。')
        else:
            self.stats.setText('兼容模式需要唯一匹配。请调整输入后重新预览配对。')

    def _render_rows(self, rows):
        self.results.setCurrentWidget(self.pairs)
        self.pairs.setRowCount(0)
        for entry in rows:
            row = self.pairs.rowCount()
            self.pairs.insertRow(row)
            # 降级提示（如"没配 API Key，本次只换本地文件"）必须盖过默认说明，
            # 否则用户会以为观看进度也跟着搬过去了
            summary = entry.get('inheritance_note') or entry.get('inheritance_summary', '')
            if entry.get('server'):
                summary = f"元数据已快照；{len(entry['server'].get('users', {}))} 个用户状态；保留 NFO/字幕"
            # 标签同步结果：NFO 与 Jellyfin 两边分别标，失败要能一眼看出来
            steps = (entry.get('tag_sync') or {}).get('steps') or {}
            if steps:
                marks = {'updated': '已改', 'skipped': '跳过',
                         'failed': '失败', 'unsupported': '不支持'}
                summary += (f"；标签：NFO {marks.get(steps.get('nfo'), '—')}"
                            f"、Jellyfin {marks.get(steps.get('server'), '—')}")
            if entry.get('error'):
                summary = entry['error'] + (f"（{summary.split('；标签：')[-1]}）"
                                            if '；标签：' in summary else '')
            status = entry.get('status', '')
            candidates = entry.get('candidates', [])
            pair_text = entry.get('target') or ' / '.join(candidates)
            for col, value in enumerate((entry.get('source', ''), pair_text,
                    entry.get('identifier', ''), _UPGRADE_STATUS.get(status, status), summary)):
                text = str(value)
                if col == 0 or (col == 1 and entry.get("target")):
                    text = os.path.basename(text) or text
                cell = QTableWidgetItem(text)
                tip = str(value)
                if status == 'ambiguous' and self._generic():
                    tip += '\n双击这一行，选择要保留路径的原文件'
                elif status == 'container_convert':
                    tip += '\n确认替换后，先尝试转换为原文件封装格式。'
                cell.setToolTip(tip)
                self.pairs.setItem(row, col, cell)

    def _pair_menu(self, pos) -> None:
        if busy(self) or self._executed:
            return
        row = self.pairs.rowAt(pos.y())
        rows = self._plan.get('rows', []) if isinstance(self._plan, dict) else []
        if not (0 <= row < len(rows)):
            return
        entry = rows[row]
        menu = QMenu(self)
        if entry.get('status') in ('ambiguous', 'conflict') and entry.get('candidates'):
            menu.addAction('选择原文件…', lambda: self._choose_candidate(row))
        menu.addAction('从配对里移除', lambda: self._drop_row(row))
        menu.exec(self.pairs.viewport().mapToGlobal(pos))

    def _drop_row(self, row: int) -> None:
        if busy(self) or self._executed:
            return
        rows = self._plan.get('rows', []) if isinstance(self._plan, dict) else []
        if not drop_plan_row(rows, row):
            return
        self._revision += 1
        self._prepared = None
        self._prepared_context = None
        self._show_plan(self._plan)
        self.log_panel.log('已从本次配对里移除该文件；原文件不会被改动')

    def _choose_candidate(self, row: int, _column: int = 0) -> None:
        """Select the original media path when a candidate has several matches."""
        if busy(self) or self._executed:
            return
        rows = self._plan.get('rows', []) if isinstance(self._plan, dict) else []
        if not (0 <= row < len(rows)):
            return
        entry = rows[row]
        status = entry.get('status', '')
        if status not in ('ambiguous', 'conflict'):
            return
        candidates = entry.get('candidates') or []
        if not candidates:
            self.log_panel.log_warning('这一行没有可选的原文件，请检查右侧的媒体库原文件清单。')
            return
        menu = QMenu(self)
        for path in candidates:
            action = menu.addAction(os.path.basename(path))
            action.setToolTip(path)
            action.setData(path)
        context = self._context()
        chosen = menu.exec(QCursor.pos())
        if chosen is None or context != self._context() or busy(self):
            return
        if not apply_candidate_choice(rows, row, chosen.data()):
            return
        self._revision += 1
        self._prepared = None
        self._prepared_context = None
        self._show_plan(self._plan)
        if entry.get('convert_container'):
            suffix = Path(entry['target']).suffix
            self.log_panel.log(f'已选定：{os.path.basename(entry["target"])}'
                               f'（封装不同，替换前会用 ffmpeg 无损转换成 {suffix}）')
        else:
            self.log_panel.log(f'已选定：{os.path.basename(entry["target"])}')

    def _prepare_upgrade(self, *, review=False):
        if busy(self) or not self._generic() or not isinstance(self._plan, dict):
            return
        self._prepared = None
        self.stats.setText('正在校验文件并准备继承快照…')
        self._run_upgrade('prepare', self._plan, review=review)

    def _open_records(self):
        from config import DATA_DIR
        path = Path(self._report_path) if self._report_path else Path(DATA_DIR) / 'media_upgrades'
        if not path.exists() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.stats.setText('暂时没有可打开的记录。')
            self.log_panel.log_warning('暂时没有可打开的记录。')

    def _verify_upgrade(self):
        if busy(self) or not self._generic() or not self._prepared or not self._executed:
            return
        self.log_panel.log('验证当前服务器状态；请先确认服务器受控刷新已完成。状态变化将保留快照供人工审阅。')
        self._run_upgrade('verify', self._prepared)

    def _reload_upgrade(self):
        if busy(self) or not self._generic():
            return
        from config import DATA_DIR

        if not (Path(DATA_DIR) / 'media_upgrades' / 'latest.json').exists():
            self.stats.setText('暂无上次记录，请先预览配对。')
            self.log_panel.log_warning(
                '还没有保存过快照。预览配对后选择「审阅并替换…」。')
            return
        self._invalidate_plan()
        self._run_upgrade('reload', None)

    def _upgrade_result(self, phase, result, context, *, review=False):
        if phase == 'execute':
            changed = [row['target'] for row in result.get('operations', []) if row.get('ok') or row.get('state') == 'partial']
            if changed:
                events.media_changed.emit(changed)
        if context != self._context():
            self.log_panel.log_warning('输入或配置已变化，旧任务结果未作为当前计划；可在任务中心审阅已执行的文件操作。')
            return
        self._report_path = result.get('report_path') or self._report_path
        if phase == 'preview':
            self._show_plan(result)
        elif phase == 'prepare':
            self._prepared = result
            self._prepared_context = context
            self._render_rows(result.get('rows', []))
            blocked = sum(row.get('status') not in _UPGRADE_RUNNABLE for row in result.get('rows', []))
            self.stats.setText(f"继承快照已保存：{result['snapshot_id']}；未替换视频。" + (f' {blocked} 项未就绪，详见表格。' if blocked else ' 请审阅配对和快照摘要后确认替换。'))
            if review and not blocked:
                after_stopped(self, lambda: self._start() if context == self._context() else None)
        elif phase == 'execute':
            self._executed = True
            self._render_rows(result.get('rows', []))
            tag_failed = sum(1 for row in result.get('rows', [])
                             if (row.get('tag_sync') or {}).get('error'))
            self.stats.setText(
                f"本地替换成功 {result.get('replaced', result.get('ok', 0))}；失败 {result.get('fail', 0)}；"
                f"待验证/人工处理 {result.get('needs_attention', 0)}。"
                + (f" 标签同步失败 {tag_failed} 项。" if tag_failed else '')
                + (' 已停止。' if result.get('cancelled') else '')
                + ' 服务器刷新排队不表示继承已完成。')
            if result.get('error'):
                self.log_panel.log_error(result['error'])
        elif phase == 'verify':
            rows = result.get('rows', [])
            self._render_rows(rows)
            verified = sum(r.get('status') == 'verified' for r in rows)
            local = sum(bool(r.get('local_verified')) for r in rows)
            if not rows:
                self.stats.setText("没有可核对的记录，请检查快照。")
            elif all(r.get("local_only") and r.get("local_verified") for r in rows):
                self.stats.setText(f"本地视频和关联文件核对通过 {local} 项。未配置服务器，无法验证观看状态。")
            else:
                self.stats.setText(f"本地文件核对通过 {local}/{len(rows)} · 服务器继承核对通过 "
                                   f"{verified}/{len(rows)} · 待人工处理 {len(rows) - verified} 项。")
        elif phase == 'reload':
            self._prepared = result['prepared']
            self._prepared_context = context
            self._executed = result.get('state') == 'executed'
            self._render_rows(self._prepared.get('rows', []))
            # Restarted snapshots are for verification only; execution requires a fresh review.
            self._executed = True
            self.stats.setText('上次继承快照已载入，仅用于验证；再次替换请重新预览并保存快照。')
        self._sync_buttons()

    def _accept_new_queue(self):
        if not (self.list_restored.count() or self.list_library.count()):
            return True
        return QMessageBox.question(
            self, "更换配对清单",
            "视频版本管理中已有文件。要清空当前配对清单并接收新文件吗？磁盘上的文件不会改动。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) == QMessageBox.Yes and not busy(self)

    def receive_originals(self, paths):
        if busy(self):
            self.log_panel.log_warning('当前任务仍在运行，原文件未加入；请停止或等待后重试。')
            return False
        if not paths:
            return False
        if self._generic() and list(dict.fromkeys(paths)) == self.list_library.get_all_paths():
            return True
        if not self._accept_new_queue():
            return False
        self._clear()
        self.match_mode.setCurrentIndex(self.match_mode.findData('upgrade'))
        self._add_to_library(paths)
        self.stats.setText("已接收原文件。请在左侧添加本地新版本。")
        self.log_panel.log('已将原视频加入版本管理队列；仅加入队列，尚未替换。请手动加入已下载的本地新版本。')

    def receive_outputs(self, restored, originals, *, mode='restored'):
        if busy(self) or not restored or not self._accept_new_queue():
            return False
        self._clear()
        self.match_mode.setCurrentIndex(max(0, self.match_mode.findData(mode)))
        self._add_to_restored(restored)
        self._add_to_library(originals)
        self._preview()

    def receive_candidates(self, candidates, originals):
        if len(candidates) > 1 or len(originals) > 1:
            # Batch handoffs use the no-hash preview. Do not hash many full
            # videos or prepare inheritance snapshots before explicit review.
            if busy(self) or not candidates or not originals or not self._accept_new_queue():
                return False
            self._clear()
            self.match_mode.setCurrentIndex(self.match_mode.findData("upgrade"))
            self._add_to_restored(candidates)
            self._add_to_library(originals)
            return True
        return self.receive_outputs(candidates, originals, mode='release')

    def _add_to_restored(self, paths):
        if busy(self):
            return
        self.list_restored.add_items((os.path.basename(path) or path, path) for path in paths)

    def _add_to_library(self, paths):
        if busy(self):
            return
        self.list_library.add_items((os.path.basename(path) or path, path) for path in paths)

    def _start(self):
        if busy(self, mutating=True):
            return
        if self._generic():
            if self._executed:
                return
            rows = self._prepared.get('rows', []) if self._prepared else []
            if (not rows or self._prepared_context != self._context()
                    or any(row.get('status') not in _UPGRADE_RUNNABLE for row in rows)):
                rows = self._plan.get('rows', []) if isinstance(self._plan, dict) else []
                if rows and all(row.get('status') in _UPGRADE_RUNNABLE for row in rows):
                    self._prepare_upgrade(review=True)
                return
            converts = sum(1 for row in rows if row.get('convert_container'))
            notes = ['原件保留可恢复备份。启用状态标签同步时，NFO 标签可能更新。',
                     '服务器刷新完成后可核对收藏和播放状态。']
            if converts:
                notes.insert(0, f'其中 {converts} 条封装不同，会先用 ffmpeg 无损转封装'
                                f'（-c copy，不重新编码）再替换。')
            if ScrollableListDialog.ask(
                    self, title='确认本地版本替换',
                    headline=f'将替换 {len(rows)} 个文件，清单如下：',
                    rows=rows, notes='\n'.join(notes)) and self._prepared_context == self._context():
                self._run_upgrade('execute', self._prepared)
            return
        if not self._plan or any(row['status'] not in _UPGRADE_RUNNABLE for row in self._plan):
            return
        context = self._context()
        sync_note = ('兼容模式将同步状态标签。' if self.cfg.sync_uncensored_tags
                     else '已关闭标签同步，仅替换文件。')
        if any(row.get("convert_container") for row in self._plan):
            sync_note += '封装不同的文件将先无损转封装。'
        if not ScrollableListDialog.ask(
                self, title='确认兼容替换计划',
                headline=f'将替换 {len(self._plan)} 个文件，清单如下：',
                rows=self._plan,
                notes=sync_note + '原件保留备份。成功后新版本文件将移入原路径。'):
            return
        if context != self._context() or not self._plan:
            self.log_panel.log_warning('输入或设置已变更，请重新预览配对。')
            return
        self._worker = ReplaceWorker(self.list_restored.get_all_paths(), self.list_library.get_all_paths(), self.cfg.restored_suffix_marker, deepcopy(self.cfg))
        self._worker.plan = deepcopy(self._plan)
        self._worker.log.connect(self.log_panel.log)
        self._worker.finished.connect(self._on_finished)
        self.btn_stop.setEnabled(start_task(self, self._worker))

    def _stop(self):
        self._preview_timer.stop()
        if self._worker and self._worker.isRunning():
            self._worker.stop()
            self.stats.setText("已请求停止，等待安全收尾。")
            self.log_panel.log_warning('已请求停止；正在等待安全检查或回滚完成。')
            self.btn_start.setEnabled(False)

    def _on_finished(self, replaced, not_found):
        stats = getattr(self._worker, 'stats', {})
        self._plan = None
        self.stats.setText(f"兼容模式文件替换：成功 {replaced} / 失败 {not_found}；元数据同步失败 {stats.get('metadata_failed', 0)}。")
        changed = [row['target'] for row in stats.get('operations', []) if row.get('ok')]
        if changed:
            events.media_changed.emit(changed)
        after_stopped(self, self._sync_buttons)

    def _clear(self):
        if busy(self):
            return
        self._invalidate_plan()
        self.list_restored.clear()
        self.list_library.clear()
        self.log_panel.clear()
        self.results.setCurrentWidget(self.pairs)
        self.stats.setText('分别加入本地新版本和媒体库原文件，再预览配对。')

    def shutdown(self):
        self._preview_timer.stop()
        stop_page(self)
