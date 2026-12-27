"""Shared UI events and owned task lifecycle. No worker may outlive its owner unnoticed."""

from __future__ import annotations

import copy
import json
import time
import uuid
import weakref
from datetime import datetime

from shiboken6 import isValid

from utils.task_progress import read_task_history, task_history_row

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QLineEdit,
    QSpinBox,
    QDoubleSpinBox,
    QPushButton,
)


class Events(QObject):
    labels_changed = Signal()
    config_changed = Signal()
    subtitle_ready = Signal(list)
    subtitles_changed = Signal(list)
    restored_ready = Signal(list, list)
    media_changed = Signal(list)
    censor_changed = Signal(list)
    user_state_changed = Signal(str, str)  # configuration context, absolute data directory
    replacement_ready = Signal(list, list)
    lada_ready = Signal(list)
    media_upgrade_requested = Signal(list)
    #: 检查页 →「找无码版」：只处理这些文件对应的作品，而不是全部已确认有码
    release_lookup_requested = Signal(list)


events = Events()
_library_snapshots = {}
_library_epoch = 0


def _snapshot_key(cfg):
    import hashlib
    from config import DATA_DIR

    fields = {
        name: getattr(cfg, name, None)
        for name in (
            "library_source",
            "server_type",
            "jellyfin_server",
            "jellyfin_user_id",
            "jellyfin_db_path",
            "jellyfin_data_dir",
            "_resolved_source_binding",
            "library_path_mappings",
            "library_scope_ids",
            "library_scope_paths",
            "library_scope_confirmed",
            "library_scope_source",
            "exclude_path_keywords",
            "jellyfin_api_key",
            "ai_enabled",
            "ai_base_url",
            "ai_model",
            "engine",
            "enhance_match",
            "score_th_keep",
            "score_th_delete",
        )
    }
    fields["workspace"] = str(DATA_DIR)
    fields["epoch"] = _library_epoch
    return hashlib.sha256(
        json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def publish_snapshot(cfg, data):
    if data.get("error") or data.get("cancelled") or "items" not in data:
        return
    key = _snapshot_key(cfg)
    previous = _library_snapshots.get(key)
    if previous and data.get("_reused_score") and data["_reused_score"] == previous["score_id"]:
        return previous
    scored = "results" in data and isinstance(data.get("labels"), dict)
    # Keep one coherent graph: Scored.item and the corresponding item in
    # items must still identify the same object after a copy.
    from workers.library_snapshot import PreparedCatalog
    prepared = data.pop("_prepared_catalog", None)
    saved = (prepared if isinstance(prepared, PreparedCatalog) else PreparedCatalog(data)).graph
    snapshot = {
        "generation": previous["generation"] if previous and scored else uuid.uuid4().hex,
        "items": saved["items"],
        "score": saved if scored else None,
        "score_id": uuid.uuid4().hex if scored else None,
    }
    _library_snapshots.clear()
    _library_snapshots[key] = snapshot
    return snapshot


def current_collection(owner):
    snapshot = _library_snapshots.get(_snapshot_key(owner.cfg))
    if not snapshot or snapshot["generation"] != getattr(owner, "_library_generation", None):
        return None
    return snapshot


def library_payload(owner, *, item_ids=None):
    """An opaque in-process handoff, never arbitrary paths or a write approval."""
    snapshot = current_collection(owner)
    if not snapshot:
        return None
    score_id = getattr(owner, "_library_score_id", None)
    if score_id and snapshot["score_id"] != score_id:
        return None
    payload = {"generation": snapshot["generation"], "score_id": score_id}
    if item_ids is not None:
        if not score_id or not item_ids:
            return None
        payload["item_ids"] = list(dict.fromkeys(item_ids))
    return payload


def send_library(owner, label, *, item_ids=None):
    payload = library_payload(owner, item_ids=item_ids)
    window = owner.window()
    if not payload:
        status = getattr(window, "statusBar", None)
        if status:
            status().showMessage("媒体库或分析结果已更新，请先刷新当前页。", 8000)
        return False
    route = getattr(window, "continue_library", None)
    return bool(route and route(label, payload))


def continue_analysis(owner, payload, callback):
    """Reuse a verified result or score the current collection, never rescan on a handoff."""
    from config import DATA_DIR
    from utils.labels import LabelStore

    if busy(owner) or not isinstance(payload, dict):
        return False
    cfg = owner.cfg
    snapshot = _library_snapshots.get(_snapshot_key(cfg))
    if not snapshot or snapshot["generation"] != payload.get("generation"):
        return False
    if payload.get("score_id") and snapshot["score_id"] != payload["score_id"]:
        return False
    labels = LabelStore(DATA_DIR / "smart.db", context=state_context(cfg)).all()
    score = snapshot["score"]
    if score and labels != score["labels"]:
        if payload.get("score_id"):
            return False
        score = None
    ids = payload.get("item_ids")
    if ids is not None and (
        not score or not payload.get("score_id") or not isinstance(ids, list) or not ids
        or not all(isinstance(sid, str) for sid in ids)
        or not set(ids) <= {r.item.id for r in score["results"]}
    ):
        return False
    worker = SnapshotAnalyzeWorker(
        snapshot, cfg, labels, cfg.score_th_keep / 100, cfg.score_th_delete / 100,
        reuse=bool(score), item_ids=ids,
    )
    owner.analyzer = worker
    owner.log.clear()
    owner.progress.setValue(0)
    worker.log.connect(owner.log.log)
    worker.progress.connect(owner.progress.setValue)
    worker.finished.connect(callback)
    return start_task(owner, worker, "读取已有分析结果" if score else "使用已扫描的媒体库分析")


def accept_snapshot(owner, data):
    if data.get("error") or data.get("cancelled"):
        return False
    if getattr(owner, "_snapshot_request_key", _snapshot_key(owner.cfg)) != _snapshot_key(
        owner.cfg
    ):
        data["error"] = "任务期间媒体库、分析范围或观看用户发生变化，旧结果已丢弃，请重新扫描。"
        return False
    if data.get("_source_generation"):
        current = _library_snapshots.get(_snapshot_key(owner.cfg), {})
        if current.get("generation") != data["_source_generation"] or (
            data.get("_reused_score") and current.get("score_id") != data["_reused_score"]
        ):
            data["error"] = "分析期间库快照已变化，请刷新后重试。"
            return False
    from utils.state_context import bind_resolved_context
    from utils.labels import LabelStore
    from config import DATA_DIR

    before_context = state_context(owner.cfg)
    before = owner.cfg.jellyfin_user_id
    context = bind_resolved_context(owner.cfg, data)
    owner._state_context = context
    if hasattr(owner, "store"):
        owner.store = LabelStore(DATA_DIR / "smart.db", context=context)
        owner.labels = owner.store.all()
    if hasattr(owner, "deck_state"):
        from utils.deck_state import DeckState

        owner.deck_state = DeckState(DATA_DIR / "smart.db", context=context)
        owner._skipped = owner.deck_state.skipped()
    if before != owner.cfg.jellyfin_user_id:
        owner.cfg.save()
    if before_context != context:
        events.config_changed.emit()
        events.labels_changed.emit()
    if (
        isinstance(data.get("labels"), dict)
        and data["labels"] != LabelStore(DATA_DIR / "smart.db", context=context).all()
    ):
        data["error"] = "分析期间人工反馈发生变化，旧结果已丢弃，请重新分析。"
        return False
    snapshot = publish_snapshot(owner.cfg, data)
    if snapshot:
        owner._library_generation = snapshot["generation"]
        owner._library_score_id = snapshot["score_id"]
    return True


def finish_analysis(owner, data, *required):
    """Accept complete, current results only. Cancellation is a normal UI action."""
    from PySide6.QtWidgets import QMessageBox

    if data.get("cancelled"):
        owner.progress.setValue(0)
        owner.log.log_warning("已取消，本次分析结果未应用。")
        return False
    if not data.get("error") and any(data.get(key) is None for key in required):
        data["error"] = "分析结果不完整，请重新扫描。"
    if not accept_snapshot(owner, data):
        owner.progress.setValue(0)
        message = str(data.get("error") or "分析结果已失效，请重新扫描。")
        owner.log.log_error(message)
        QMessageBox.warning(owner, "未应用本次分析结果", message)
        return False
    owner.progress.setValue(100)
    return True


def invalidate_snapshots(*args):
    global _library_epoch
    _library_epoch += 1
    _library_snapshots.clear()


def invalidate_scores():
    for snapshot in _library_snapshots.values():
        snapshot.update(score=None, score_id=None)


events.config_changed.connect(invalidate_snapshots)
events.media_changed.connect(invalidate_snapshots)
events.labels_changed.connect(invalidate_scores)


class SnapshotAnalyzeWorker(QThread):
    log = Signal(str)
    progress = Signal(int)
    finished = Signal(dict)

    def __init__(self, snapshot, source, labels, th_keep, th_delete, *, reuse=False, item_ids=None):
        super().__init__()
        self._generation = snapshot["generation"]
        self._items = snapshot["items"]
        self._score = snapshot["score"] if reuse else None
        self._score_id = snapshot["score_id"]
        self._item_ids = tuple(item_ids) if item_ids is not None else None
        self.source, self.labels = copy.deepcopy(source), dict(labels)
        self.th_keep, self.th_delete = th_keep, th_delete
        self._stopped = False

    def stop(self):
        self._stopped = True

    def run(self):
        from utils.scoring_service import score_snapshot
        from workers.library_snapshot import copy_catalog, deliver_catalog

        try:
            if self._stopped:
                self.finished.emit({"cancelled": True})
                return
            if self._score is not None:
                self.log.emit("已沿用同一范围和观看账号的评分结果，无需重新扫描或评分。")
                result = copy_catalog(self._score)
                result["_reused_score"] = self._score_id
            else:
                self.log.emit("使用已扫描的媒体库分析。在库概览重新扫描可刷新文件信息。")
                result = score_snapshot(
                    copy_catalog(self._items), self.source, self.labels,
                    th_keep=self.th_keep, th_delete=self.th_delete,
                )
            result["_source_generation"] = self._generation
            if self._item_ids is not None:
                result["_requested_items"] = self._item_ids
            if self._stopped:
                self.finished.emit({"cancelled": True, "error": "分析已取消"})
            else:
                self.progress.emit(100)
                deliver_catalog(self, result)
        except Exception as exc:
            self.finished.emit({"error": str(exc)})
        finally:
            # Pages retain finished workers. Drop the old catalog reference now.
            self._items = self._score = None


def analysis_worker(cfg, labels, exclude_keywords=None, th_keep=None, th_delete=None):
    snapshot = _library_snapshots.get(_snapshot_key(cfg))
    if snapshot is not None:
        return SnapshotAnalyzeWorker(snapshot, cfg, labels, th_keep, th_delete)
    from workers.scorer import AnalyzeWorker

    return AnalyzeWorker(
        cfg, labels, exclude_keywords=exclude_keywords, th_keep=th_keep, th_delete=th_delete
    )


def page_workers(page):
    from shiboken6 import isValid
    seen = set()
    for value in vars(page).values():
        if isinstance(value, QThread) or callable(getattr(value, "isRunning", None)):
            if isinstance(value, QObject) and not isValid(value):
                continue
            seen.add(id(value))
            yield value
    try:
        children = page.findChildren(QThread)
    except RuntimeError:
        children = []
    for value in children:
        if id(value) not in seen:
            yield value


def _cancel_deferred(page):
    if isinstance(page, QObject) and not isValid(page):
        return
    page._task_epoch = getattr(page, '_task_epoch', 0) + 1
    dispatch = getattr(page, '_task_dispatch', None)
    if dispatch is not None and isValid(dispatch):
        dispatch.cancel()


def stop_page(page):
    _cancel_deferred(page)
    manager = TaskManager.instance()
    for task_id, entry in list(manager._active.items()):
        if entry["owner"] is page:
            manager.stop(task_id)
    for worker in page_workers(page):
        if worker.isRunning():
            stop = getattr(worker, "stop", None)
            if callable(stop):
                stop()
            elif isinstance(worker, QThread):
                worker.requestInterruption()


class CallWorker(QThread):
    result = Signal(object)
    error = Signal(str)

    def __init__(self, function):
        super().__init__()
        self.function = function
        self._stopped = False

    def stop(self):
        self._stopped = True
        self.requestInterruption()

    def run(self):
        try:
            if not self._stopped:
                result = self.function(lambda: self._stopped)
                if not self._stopped:
                    self.result.emit(result)
        except Exception as exc:
            self.error.emit(str(exc))


class _OwnedTaskStarts(QObject):
    """Pending starts belong to the page and participate in stop/shutdown."""
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.pending = {}
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(40)
        self.timer.timeout.connect(self.flush)
        TaskManager.instance()._dispatchers.add(self)

    def enqueue(self, worker, title, mutating):
        self.pending[id(worker)] = (worker, title, mutating, getattr(self.owner, '_task_epoch', 0))
        self.timer.start()

    def cancel(self):
        self.timer.stop()
        requests, self.pending = self.pending, {}
        for worker, _, _, _ in requests.values():
            if isinstance(worker, QObject) and not isValid(worker):
                continue
            stop = getattr(worker, 'stop', None)
            if callable(stop):
                stop()
            elif isinstance(worker, QThread) and isValid(worker):
                worker.requestInterruption()

    def flush(self):
        if not self.pending:
            return
        manager = TaskManager.instance()
        if manager.running(self.owner):
            self.timer.start()
            return
        if not self.pending:  # polling can dispatch a cancellation
            return
        key = next(iter(self.pending))
        # A dependent write already accepted by start_task must not be lost
        # if a different page still owns the global writer slot.
        if self.pending[key][2] and any(e["record"]["mutating"] for e in manager._active.values()):
            self.timer.start()
            return
        worker, title, mutating, epoch = self.pending.pop(key)
        if epoch == getattr(self.owner, '_task_epoch', 0):
            start_task(self.owner, worker, title, mutating)
        if self.pending:
            self.timer.start()


class TaskManager(QObject):
    HISTORY_LIMIT = 200
    changed = Signal()
    _instance = None

    def __init__(self, parent=None):
        super().__init__(parent)
        self.records = []
        from config import DATA_DIR

        self.history_warning = ""
        self._history_readonly = False
        self._history_retry = QTimer(self)
        self._history_retry.setSingleShot(True)
        self._history_retry.timeout.connect(self._retry_history)
        try:
            history = json.loads((DATA_DIR / "task_history.json").read_text(encoding="utf-8-sig"))
            if not isinstance(history, list):
                raise ValueError("记录格式错误")
            self.records = read_task_history(history)[-self.HISTORY_LIMIT:]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError) as exc:
            self._history_readonly = True
            self.history_warning = f"无法读取任务历史，已保留原文件。本次记录仅在当前会话可见。\n{exc}"
        self._active = {}
        self._dispatchers = weakref.WeakSet()
        self._continuation_owners = weakref.WeakSet()
        self._timer = QTimer(self)
        self._timer.setInterval(35)
        self._dirty = False
        self._last_update = 0.
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _tick(self):
        self._poll()
        if not self._active:
            self._dirty = False
            return
        now = time.monotonic()
        counting_down = False
        for entry in self._active.values():
            record, worker = entry["record"], entry["worker"]
            if record["status"] == "running" and getattr(worker, "_stopped", False) is True:
                record["status"] = "stopping"
                self._dirty = True
            pause = getattr(worker, "_paused", False) is True
            if record.get("pause_pending", False) != pause:
                record["pause_pending"] = pause
                self._dirty = True
            if record.get("scan", {}).get("item_started") is not None:
                counting_down = True
        # One refresh per burst, independent of log frequency. Keep estimates
        # moving even when the child process emits nothing for several minutes.
        if (self._dirty and now - self._last_update >= .12
                or counting_down and now - self._last_update >= 1):
            self._last_update = now
            self._dirty = False
            self.changed.emit()

    @classmethod
    def instance(cls):
        if cls._instance is None or (isinstance(cls._instance, QObject) and not isValid(cls._instance)):
            cls._instance = cls()
        return cls._instance

    def _callback(self, method, task_id, *, packed=False):
        receiver = weakref.ref(self)
        def deliver(*values):
            manager = receiver()
            if manager is not None and isValid(manager):
                getattr(manager, method)(task_id, values if packed else (values[0] if values else None))
        return deliver

    def running(self, owner=None):
        self._poll()
        return any(owner is None or entry["owner"] is owner for entry in self._active.values())

    def track_pending_owner(self, owner):
        """Include an owned pending pipeline in stop_all, even between tasks."""
        self._continuation_owners.add(owner)

    def submit(self, worker, owner, title, mutating=False, resources=()):
        self.start_error = ""
        self._poll()
        if mutating:
            from automation.intake import monitor_owner
            active = monitor_owner()
            if active and not (getattr(worker, "action", None) in ("reconnect", "release_monitor")
                               and active == getattr(worker, "intake_id", None)):
                self.start_error = "映简批次尚未确认结束。请在自动化工作台的新片入库中重连，避免同时写入。"
                return False
        if isinstance(worker, QObject) and not isValid(worker):
            self.start_error = f"{title} 未启动，后台对象已失效。"
            return False
        if self.running(owner) or any(
            mutating and entry["record"]["mutating"] for entry in self._active.values()
        ):
            return False
        resource_set = set(resources)
        if any(resource_set.intersection(entry["resources"]) for entry in self._active.values()):
            return False
        if type(worker).__name__ in (
            "AnalyzeWorker",
            "SnapshotAnalyzeWorker",
            "IngestWorker",
            "RerankWorker",
            "AutomationWorker",
        ):
            owner._snapshot_request_key = _snapshot_key(owner.cfg)
            worker._prepare_catalog = True
        task_id = uuid.uuid4().hex
        record = {
            "id": task_id,
            "title": title,
            "status": "running",
            "mutating": bool(mutating),
            "started": datetime.now().isoformat(timespec="seconds"),
            "progress": 0,
            "detail": "",
            "logs": [],
        }
        # Only a validated local batch key can be used to reopen a saved intake.
        from automation.intake import valid_id
        if valid_id(getattr(worker, "intake_id", None)):
            record["intake_id"] = worker.intake_id
        source = owner
        while isinstance(source, QObject) and isValid(source):
            module = type(source).__module__
            if module.startswith("ui.pages."):
                record["origin"] = module.rsplit(".", 1)[-1]
                break
            source = source.parent()
        controls = {}
        buttons = {}
        preserve_review = isinstance(worker, QObject) and worker.property('taskPreserveReview') is True
        candidates = owner.findChildren(QObject)
        footer = getattr(owner, "_action_footer", None)
        if footer is not None and not owner.isAncestorOf(footer):
            candidates += footer.findChildren(QObject)
        # Save each widget's LOCAL state before disabling any ancestor.  Using
        # isEnabled() after disabling a table captures False for its headers,
        # then permanently disables them when the task restores the controls.
        # WA_ForceDisabled also distinguishes an explicitly disabled control
        # from one merely inheriting a disabled page/container.
        for control in candidates:
            # Pages may explicitly preserve read-only browsing during a task.
            # Inherit the opt-in so table headers/scrollbars remain usable too.
            ancestor = control
            while ancestor is not None and ancestor is not owner and ancestor is not footer:
                if (ancestor.property('taskInteractive')
                        or (preserve_review and ancestor.property('taskReviewInteractive'))):
                    break
                ancestor = ancestor.parent()
            if ancestor is not None and ancestor is not owner and ancestor is not footer:
                continue
            if isinstance(control, QPushButton) and not any(
                token in control.text() for token in ("停止", "暂停", "继续")
            ):
                buttons[control] = not control.testAttribute(Qt.WA_ForceDisabled)
            if isinstance(
                control,
                (QAbstractItemView, QCheckBox, QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox),
            ):
                controls[control] = not control.testAttribute(Qt.WA_ForceDisabled)
        for control in [*buttons, *controls]:
            control.setEnabled(False)
        # Owned worker inputs have already been copied in the constructor.
        # In particular, never copy a whole catalog a second time in submit().
        for attr in ("cfg", "_cfg", "source", "labels", "items", "_options"):
            if attr in getattr(worker, "private_inputs", ()):
                continue
            value = getattr(worker, attr, None)
            if value is not None and not isinstance(value, (str, bytes)):
                try:
                    setattr(worker, attr, copy.deepcopy(value))
                except (TypeError, ValueError):
                    pass
        self.records.append(record)
        self._active[task_id] = {
            "worker": worker,
            "owner": owner,
            "record": record,
            "controls": controls,
            "buttons": buttons,
            "resources": resource_set,
            "stopping": False,
        }
        worker.finished.connect(self._callback('_result', task_id, packed=True))
        if hasattr(worker, "result"):
            worker.result.connect(self._callback('_result', task_id, packed=True))
        if hasattr(worker, "error"):
            worker.error.connect(self._callback('_error', task_id))
        if hasattr(worker, 'task_status'):
            worker.task_status.connect(self._callback('_task_status', task_id))
        elif hasattr(worker, "progress"):
            worker.progress.connect(self._callback('_progress', task_id, packed=True))
        if hasattr(worker, "log"):
            worker.log.connect(self._callback('_log', task_id))
        if hasattr(worker, "logged"):
            worker.logged.connect(self._callback('_log', task_id))
        try:
            worker.start()
        except Exception as exc:
            self.start_error = f"{title} 启动失败：{exc}"
            record.update(status="failed", error=self.start_error,
                          ended=datetime.now().isoformat(timespec="seconds"))
            self._restore_controls(self._active.pop(task_id))
            self._save_history()
            self.changed.emit()
            return False
        if mutating:
            # Persist the start as well as the outcome. If the process is
            # interrupted, read_task_history will flag the unfinished write.
            self._save_history()
        self.changed.emit()
        return True

    def _result(self, task_id, args):
        entry = self._active.get(task_id)
        if not entry:
            return
        entry["reported"] = True
        for button in entry["buttons"]:
            try:
                # Enabling a command in the result handler is an explicit local
                # decision, even while its parent menu is still task-locked.
                if not button.testAttribute(Qt.WA_ForceDisabled):
                    entry["buttons"][button] = True
                button.setEnabled(False)
            except RuntimeError:
                continue  # The owning view may have closed after work finished.
        for value in args:
            # A list can also contain arbitrary catalog records. Only consume
            # explicit per-operation outcomes, never infer a task from their tags.
            if isinstance(value, list):
                for row in value:
                    if isinstance(row, dict) and row.get("ok") is False:
                        entry["record"]["error"] = str(row.get("error") or row.get("message") or "部分项失败")
                continue
            if not isinstance(value, dict):
                continue
            status = value.get("status")
            if isinstance(value.get("items"), list) and ("summary" in value or "results" in value):
                entry["catalog_count"] = len(value["items"])
            if (value.get("error") or value.get("fail") or value.get("fails")
                    or value.get("failed") or value.get("ok") is False
                    or status in ("failed", "partial", "error", "interrupted")):
                failed = value.get("fails")
                if isinstance(failed, list):
                    failed = "\n".join(map(str, failed[:10]))
                entry["record"]["error"] = str(
                    value.get("error") or failed or value.get("message") or
                    entry["record"].get("error") or "任务未全部完成，请检查处理结果"
                )
            if value.get("cancelled") or status == "cancelled":
                entry["stopping"] = True

    def _error(self, task_id, value):
        if task_id in self._active:
            self._active[task_id]["record"]["error"] = str(value or "后台任务失败，未提供详细原因")
            self._dirty = True

    def _progress(self, task_id, args):
        if task_id in self._active and args and isinstance(args[-1], (int, float)):
            record = self._active[task_id]["record"]
            percent = max(0, min(100, int(args[-1])))
            if record["progress"] != percent:
                record["progress"] = percent
                self._dirty = True

    def _task_status(self, task_id, payload):
        if task_id not in self._active or not isinstance(payload, dict):
            return
        record = self._active[task_id]['record']
        previous = record.get("scan")
        now = time.monotonic()
        record['detail'] = str(payload.get('detail', ''))
        record['phase'] = str(payload.get('phase', ''))
        record['indeterminate'] = payload.get('progress') is None
        if not record['indeterminate']:
            record['progress'] = max(0, min(100, int(payload['progress'])))
        record['scan'] = payload
        # Publish an item boundary promptly after a long, quiet operation.
        # Tiny items still share a single refresh per burst.
        entry = self._active[task_id]
        boundary = payload.get("current") is not None or payload.get("paused")
        if (previous is None or (boundary and now - entry.get("last_boundary", 0) >= .08 and
                (previous.get("current"), previous.get("paused")) !=
                (payload.get("current"), payload.get("paused")))):
            entry["last_boundary"] = now
            self._last_update = now
            self.changed.emit()
        else:
            self._dirty = True

    def _log(self, task_id, value):
        if task_id in self._active:
            record = self._active[task_id]["record"]
            lines = str(value).splitlines() or [""]
            if not hasattr(self._active[task_id]["worker"], "task_status"):
                record["detail"] = lines[-1][-4096:]
            record["logs"].extend(line[-4096:] for line in lines[-200:])
            del record["logs"][:-200]
            record["log_count"] = record.get("log_count", 0) + len(lines)
            self._dirty = True

    def stop(self, task_id):
        entry = self._active.get(task_id)
        if entry:
            _cancel_deferred(entry['owner'])
            entry["stopping"] = True
            entry["record"]["status"] = "stopping"
            worker = entry["worker"]
            stop = getattr(worker, "stop", None)
            if callable(stop):
                stop()
            else:
                # `submit()` 接受鸭子类型的 worker（只要有 start/finished），
                # 所以这里不能假定它一定有 Qt 的 requestInterruption。
                # 以前直接调用，遇到自定义 worker 就抛 AttributeError，
                # 连带 stop_all() 中断在半路 —— 剩下的任务再也停不下来。
                interrupt = getattr(worker, "requestInterruption", None)
                if callable(interrupt):
                    interrupt()
            self.changed.emit()

    def stop_all(self):
        owners = {entry['owner'] for entry in self._active.values()}
        owners.update(self._continuation_owners)
        owners.update(dispatch.owner for dispatch in self._dispatchers if isValid(dispatch))
        for owner in owners:
            _cancel_deferred(owner)
        for task_id in list(self._active):
            self.stop(task_id)

    def _poll(self):
        for task_id, entry in list(self._active.items()):
            worker = entry["worker"]
            # 本项目里 worker 不一定是 QObject：`submit()` 只要求有 start/finished，
            # 测试与部分内部实现用的是鸭子类型的可运行对象。对这类对象**不能**
            # 用 isValid 判断死活，否则会被当场当成"已销毁"，任务下一拍就被收掉。
            is_qt = isinstance(worker, QObject)
            alive = isValid(worker) if is_qt else True
            running = False
            if alive:
                try:
                    running = bool(worker.isRunning())
                except (RuntimeError, AttributeError):
                    running = False
            if running:
                continue
            # 有些 worker 跟着页面一起被销毁，但它们把结果留在 `stats` 里
            # （"A stopped parent-owned thread may already have been destroyed
            # with its page; its Python stats still describe the outcome"）。
            # 这种要照常结账；只有**Qt 对象已销毁且没有 stats** 的才无从判断。
            stats = getattr(worker, "stats", None)
            if is_qt and not alive and not isinstance(stats, dict):
                # 以前这种条目会一直留在 _active 里，而 submit() 判断"是否还有写
                # 任务在跑"是全局的 —— 于是它会让所有页面的写操作永久变成
                # "点了只弹一句等待"。收尾成 interrupted，35ms 内自愈。
                self._abandon(task_id, entry)
                continue
            if not entry.get("delivery_barrier_passed"):
                if not entry.get("delivery_barrier_scheduled"):
                    entry["delivery_barrier_scheduled"] = True
                    QTimer.singleShot(0, self, lambda tid=task_id: self._delivered(tid))
                continue
            if isinstance(stats, dict):
                self._result(task_id, (stats,))
            record = entry["record"]
            cancelled = entry["stopping"] or getattr(worker, "_stopped", False)
            if not cancelled and not record.get("error") and not entry.get("reported"):
                self._abandon(task_id, entry, "工作线程已退出，未收到任务结果。请核对文件后再重试。")
                continue
            record["status"] = (
                "cancelled" if cancelled else ("failed" if record.get("error") else "succeeded")
            )
            if getattr(worker, "monitoring_stopped", False):
                record["status"] = "interrupted"
            record["ended"] = datetime.now().isoformat(timespec="seconds")
            if record["status"] == "succeeded":
                record["progress"] = 100
                record["indeterminate"] = False
                if "catalog_count" in entry and "scan" not in record:
                    count = entry["catalog_count"]
                    record["scan"] = dict(completed=count, total=count)
            self._restore_controls(entry)
            del self._active[task_id]
            if is_qt and alive and worker.property('taskAutoDelete'):
                worker.deleteLater()
            self._trim_history(task_id)
            self._save_history()
            self.changed.emit()

    def _restore_controls(self, entry) -> None:
        """把任务期间禁用的控件恢复原状（控件可能已随页面销毁，逐个兜底）。"""
        for control, enabled in entry["controls"].items():
            try:
                control.setEnabled(enabled)
            except RuntimeError:
                pass
        for button, enabled in entry["buttons"].items():
            try:
                button.setEnabled(enabled)
            except RuntimeError:
                pass

    def _abandon(self, task_id, entry, reason="后台任务已随页面结束，未能回报结果") -> None:
        """收尾一个 worker 已消失的任务，别让它卡住全局写锁。"""
        record = entry["record"]
        record["status"] = "interrupted"
        record["ended"] = datetime.now().isoformat(timespec="seconds")
        record["error"] = record.get("error") or reason
        self._restore_controls(entry)
        self._active.pop(task_id, None)
        self._save_history()
        self.changed.emit()

    def _delivered(self, task_id):
        entry = self._active.get(task_id)
        if entry is not None:
            entry["delivery_barrier_passed"] = True
            self._poll()

    def _retry_history(self):
        from config import DATA_DIR

        if DATA_DIR == self._retry_root:
            self._save_history(self._retry_attempt)
            self.changed.emit()

    def _trim_history(self, completed=None):
        # Keep active operations even if hundreds of short jobs finish while
        # they run. A just-finished long job must survive this trim as well.
        limit = self.HISTORY_LIMIT + len(self._active)
        if len(self.records) > limit:
            discard = len(self.records) - limit
            keep = []
            for row in self.records:
                if discard and row["id"] != completed and row["id"] not in self._active:
                    discard -= 1
                else:
                    keep.append(row)
            self.records[:] = keep

    def _save_history(self, attempt=0):
        from config import DATA_DIR

        self._trim_history()
        self._history_retry.stop()
        if self._history_readonly:
            return
        delays = (80, 240, 650, 1500)
        tmp = None
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            path = DATA_DIR / "task_history.json"
            # Logs remain in memory; persisted summaries must not carry third-party secrets.
            # Preserve active jobs when applying the on-disk limit as well.
            active = [r for r in self.records if r["id"] in self._active]
            finished = [r for r in self.records if r["id"] not in self._active]
            rows = [task_history_row(row) for row in (finished + active)[-self.HISTORY_LIMIT:]]
            tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
            tmp.write_text(json.dumps(rows, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            tmp.replace(path)
            self.history_warning = ""
        except OSError as exc:
            if isinstance(exc, PermissionError) and attempt < len(delays):
                # A concurrent Windows reader can briefly deny file replacement.
                # Rebuild from current records, never install a stale snapshot.
                self._retry_root = DATA_DIR
                self._retry_attempt = attempt + 1
                self._history_retry.start(delays[attempt])
                self.history_warning = f"历史文件被占用，正在重试保存。\n{exc}"
            else:
                self.history_warning = f"本次任务历史未保存，请检查数据目录权限和可用空间。\n{exc}"
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass


_WRITE_WORKERS = {
    "TrashWorker",
    "ReplaceWorker",
    "NFOWorker",
    "CrossDBTransferWorker",
    "FFmpegRepairWorker",
    "MergeWorker",
    "RepairMergeWorker",
    "RollbackWorker",
    "LegacyMergeRenameWorker",
    "JellyfinCleanWorker",
    "JellyfinRestoreWorker",
    "WhisperGenWorker",
    "LadaRestoreWorker",
    "JellyfinRefreshWorker",
}
_TASK_LABELS = {
    "AnalyzeWorker": "读取媒体库并评分",
    "SnapshotAnalyzeWorker": "从库快照分析",
    "RerankWorker": "根据最新反馈重排",
    "IngestWorker": "扫描库概览",
    "TrashWorker": "可恢复隔离文件",
    "ReplaceWorker": "执行恢复视频替换计划",
    "NFOWorker": "执行NFO修复计划",
    "CrossDBTransferWorker": "迁移播放记录",
    "FFmpegRepairWorker": "修复或转码视频",
    "FFprobeAnalyzer": "检测视频健康",
    "MergeWorker": "合并已勾选分集",
    "ScanMergeWorker": "扫描分集与多版本",
    "RepairMergeWorker": "修复旧合并产物",
    "RepairScanWorker": "检测旧合并",
    "RollbackWorker": "恢复原分集备份",
    "JellyfinCleanWorker": "执行标签清洗计划",
    "JellyfinRestoreWorker": "恢复服务器标签",
    "WhisperGenWorker": "批量生成字幕",
    "LadaRestoreWorker": "处理马赛克并校验产物",
    "AIRecheckWorker": "AI内容复核",
    "AIScoreWorker": "AI内容语义打分",
    "AIDedupWorker": "AI重复版本建议",
    "AITasteWorker": "AI标签画像",
    "AIReportWorker": "生成AI画像报告",
    "_CensoredScan": "从库挑选待处理视频",
    "_MissingSubtitleScan": "从库检查字幕",
    "FileScannerWorker": "扫描字幕缺失",
    "CensorshipScanWorker": "按文件名分类视频",
}


def _notify_task_blocked(owner, reason: str, *, start_error=False) -> None:
    """告诉用户"这次点击被拒绝了"，但**不要弹模态框**。

    以前这里 `QMessageBox.information(...)`，两个问题：
    1. 模态框会阻塞调用方的事件循环 —— 无人值守/自动化环境里直接把进程挂死
       （全量测试"跑到某处就不动了"就是这么来的）；
    2. 对真人来说，弹框打断操作，而任务中心本来就有队列状态可看。
    """
    message = reason if start_error else f"当前还有任务在运行，这次操作没有开始：{reason}"
    log_panel = getattr(owner, "log_panel", None)
    log_warning = getattr(log_panel, "log_warning", None)
    if callable(log_warning):
        log_warning(message)
    try:
        window = owner.window()
        status = getattr(window, "statusBar", None)
        if callable(status):
            status().showMessage(message, 8000)
    except RuntimeError:
        pass


def start_task(owner, worker, title=None, mutating=None):
    # An auto-deleted worker may have been enqueued before a prerequisite
    # completed. Never inspect Qt properties or connect signals on a dead object.
    if isinstance(worker, QObject) and not isValid(worker):
        return False
    if not isValid(owner) or getattr(owner.window(), "_closing", False):
        stop = getattr(worker, "stop", None)
        if callable(stop):
            stop()
        return False
    if getattr(worker, '_stopped', False) is True:
        return False
    manager = TaskManager.instance()
    name = type(worker).__name__
    title = title or _TASK_LABELS.get(name, "后台任务")
    mutating = name in _WRITE_WORKERS if mutating is None else mutating
    pending = [entry for entry in manager._active.values() if entry["owner"] is owner]
    if pending:
        dispatch = getattr(owner, '_task_dispatch', None)
        if dispatch is None:
            dispatch = owner._task_dispatch = _OwnedTaskStarts(owner)
        dispatch.enqueue(worker, title, mutating)
        return True
    if not manager.submit(worker, owner, title, mutating):
        if getattr(manager, "start_error", ""):
            _notify_task_blocked(owner, manager.start_error, start_error=True)
        else:
            _notify_task_blocked(owner, "当前页面或媒体写操作仍在进行，可在任务中心等待或请求停止")
        return False
    return True


def busy(owner, mutating=False):
    manager = TaskManager.instance()
    return (
        manager.running(owner)
        or any(w.isRunning() for w in page_workers(owner))
        or (mutating and any(entry["record"]["mutating"] for entry in manager._active.values()))
    )


def after_stopped(owner, callback, *, finalize=False):
    """Cancellation invalidates pending starts, but an explicit finalizer may still restore controls."""
    TaskManager.instance().track_pending_owner(owner)
    epoch = getattr(owner, '_task_epoch', 0)
    def advance():
        if not isValid(owner) or (not finalize and epoch != getattr(owner, '_task_epoch', 0)):
            return
        if getattr(owner.window(), '_closing', False):
            return
        if busy(owner):
            QTimer.singleShot(40, owner, advance)
        else:
            callback()
    advance()


def import_media(owner, paths, callback):
    """Directory enumeration is asynchronous; direct-file additions remain cheap."""
    from pathlib import Path

    if not any(Path(path).is_dir() for path in paths):
        return False
    from utils.file_scan import iter_media_files

    roots = list(paths)
    extensions = list(owner.cfg.video_extensions)
    excludes = list(owner.cfg.exclude_path_keywords)
    worker = CallWorker(lambda cancel: list(iter_media_files(roots, extensions, excludes, cancel)))
    owner._import_worker = worker
    worker.result.connect(lambda files: after_stopped(owner, lambda: callback(files)))
    if hasattr(owner, "log_panel"):
        worker.error.connect(owner.log_panel.log_error)
    start_task(owner, worker, "收集目录中的正片视频")
    return True


def state_context(cfg):
    from utils.state_context import state_context as context

    return context(cfg)


def refresh_configuration(page):
    """Apply saved defaults to idle controls; invalidate plans on context change."""
    if busy(page):
        after_stopped(page, lambda: refresh_configuration(page))
        return
    cfg = page.cfg
    context = state_context(cfg)
    previous = getattr(page, "_state_context", context)
    page._state_context = context
    if hasattr(page, "store"):
        from config import DATA_DIR
        from utils.labels import LabelStore

        page.store = LabelStore(DATA_DIR / "smart.db", context=context)
        page.labels = page.store.all()
    if hasattr(page, "deck_state"):
        from config import DATA_DIR
        from utils.deck_state import DeckState

        page.deck_state = DeckState(DATA_DIR / "smart.db", context=context)
        page._skipped = page.deck_state.skipped()
    if hasattr(page, "db_label"):
        page.db_label.setText(page._source_text())
    if previous != context:
        for attr in ("items", "results", "deck_ids", "groups", "_delete_rows"):
            if hasattr(page, attr):
                setattr(page, attr, [])
        if hasattr(page, "on_context_changed"):
            page.on_context_changed()
        if hasattr(page, "_clear_card"):
            page._clear_card("媒体库、分析范围或观看用户已变更，请重新分析。")
        if hasattr(page, "_render_table"):
            page._render_table()
        if hasattr(page, "_render_tree"):
            page._render_tree()
        if hasattr(page, "_fill_tables"):
            page._fill_tables()
    if hasattr(page, "_probe_source") and page._probe_source != cfg.merge_ffmpeg_path:
        page._probe_source = cfg.merge_ffmpeg_path
        if page._scan_results:
            page._scan_results.clear()
            page.result_table.setRowCount(0)
            page.summary_label.setText("FFmpeg 路径已变化，请重新检测。")
    defaults = getattr(page, "media_defaults", None)
    changed = defaults.refresh() if defaults else set()
    if {"whisper_tool_path", "lada_cli_path"} & changed:
        page._refresh_tool_status()
    if hasattr(page, "set_ffprobe"):
        from utils.tools import resolve_tool

        page.set_ffprobe(resolve_tool("ffprobe") or "ffprobe")
