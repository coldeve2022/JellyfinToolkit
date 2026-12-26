"""Serial batch counters and presentation shared by workers and Qt views.

Percentages and console output never imply a file count or an ETA. Only
completed, successful, non-skipped work contributes a duration sample.
"""

from __future__ import annotations

import math
import time


STATUS = {
    "running": "进行中",
    "stopping": "正在停止",
    "cancelled": "已取消",
    "failed": "失败",
    "succeeded": "完成",
    "interrupted": "运行中断",
}
ACTIVE = ("running", "stopping")
COUNT_KEYS = ("completed", "total", "success", "failed", "skipped")
COUNT_HINT = "已完成包括成功、失败和跳过。中途取消的项目不计入已完成。"
ETA_HINT = "按本批成功项的平均用时估算，扣除当前项已用时间。跳过、失败和暂停时间不计入样本。"


def preferred_active(records):
    """Prefer active batches over incidental reads. Input is oldest first."""
    best = rank = None
    for record in records:
        if record.get("status") not in ACTIVE:
            continue
        scan = record.get("scan", {})
        counted = bool(scan.get("total")) and scan.get("completed") is not None
        score = (
            record["status"] == "running",
            counted,
            not scan.get("paused", False),
            bool(scan.get("current") or scan.get("indices")),
        )
        if rank is None or score >= rank:
            best, rank = record, score
    return best


class BatchProgress:
    """Produce immutable-by-convention snapshots on the worker thread."""

    def __init__(self, total, phase, emit, *, clock=time.monotonic):
        self.total = total
        self.phase = phase
        self.emit = emit
        self.clock = clock
        self.success = self.failed = self.skipped = 0
        self._samples = self._elapsed = 0
        self._started = None
        self._detail = ""

    def start(self, detail, *, phase=None):
        if phase:
            self.phase = phase
        self._started = self.clock()
        self._detail = detail
        self._publish()

    def stage(self, phase):
        """An observed transition within this item, not a new item or a percentage."""
        self.phase = phase
        self._publish()

    def finish(self, success, *, skipped=False, cached=False):
        duration = self.clock() - self._started
        self._started = None
        self._detail = ""
        if skipped:
            self.skipped += 1
        elif success:
            self.success += 1
            if duration > 0 and not cached:
                self._elapsed += duration
                self._samples += 1
        else:
            self.failed += 1
        self._publish()

    def paused(self):
        self._publish(paused=True)

    def _publish(self, *, paused=False):
        done = self.success + self.failed + self.skipped
        current = done + 1 if self._started is not None else None
        # Absolute, process-local deadline. If an item overruns the prediction,
        # show unknown until another observation arrives, never "0s remaining".
        deadline = None
        if self._samples and current is not None:
            deadline = self._started + self._elapsed / self._samples * (self.total - done)
        self.emit(dict(
            phase=self.phase, detail=self._detail, current=current, paused=paused,
            completed=done, total=self.total, progress=int(100 * done / max(1, self.total)),
            success=self.success, failed=self.failed, skipped=self.skipped,
            item_started=self._started, eta_deadline=deadline, samples=self._samples,
        ))


def task_status(record):
    status = record["status"]
    if status == "running":
        if record.get("scan", {}).get("paused"):
            return "已暂停"
        if record.get("pause_pending"):
            return "本组后暂停" if len(record.get("scan", {}).get("indices", ())) > 1 else "本项后暂停"
        if record.get("scan", {}).get("waiting_memory"):
            return "等待显存"
    return STATUS.get(status, status)


def task_eta(record, *, now=None):
    if record["status"] not in ACTIVE:
        return "—"
    data = record.get("scan", {})
    deadline = data.get("eta_deadline")
    if (not deadline or not data.get("samples") or not math.isfinite(deadline)
            or record["status"] == "stopping" or record.get("pause_pending") or data.get("paused")
            or data.get("waiting_memory")):
        return "未知"
    remaining = math.ceil(deadline - (time.monotonic() if now is None else now))
    if remaining <= 0:
        return "未知"
    minutes, seconds = divmod(remaining, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"约 {hours} 时 {minutes:02} 分"
    if minutes:
        return f"约 {minutes} 分 {seconds:02} 秒"
    return f"约 {seconds} 秒"


def task_item_timing(record, *, now=None):
    data = record.get("scan", {})
    started = data.get("item_started")
    if record["status"] not in ACTIVE:
        return ""
    slots = data.get("slots", ())
    if slots:
        def describe(slot):
            pct = slot.get("percent")
            part = "准备中" if pct is None else "收尾中" if pct >= 100 else f"{pct}%"
            return f"#{slot['index']} {part}"
        if len(slots) > 1:
            return "　".join(map(describe, slots))
        phase = describe(slots[0])
    elif data.get("current"):
        phase = data.get("phase", "")
    else:
        return ""
    if started is None:
        return ""
    elapsed = max(0, int((time.monotonic() if now is None else now) - started))
    minutes, seconds = divmod(elapsed, 60)
    hours, minutes = divmod(minutes, 60)
    stamp = f"{hours:02}:{minutes:02}:{seconds:02}"
    return f"{phase} · 本项已用 {stamp}"


def task_counts(record):
    data = record.get("scan", {})
    current = "未知"
    if record["status"] not in ACTIVE or data.get("paused") or data.get("waiting_memory"):
        current = "—"
    elif data.get("current"):
        current = f"第 {data['current']} 项"
    elif data.get("indices"):
        current = "第 " + "、".join(map(str, data["indices"])) + " 项"
    elif data.get("active"):
        current = f"{len(data['active'])} 项处理中"
    total = data.get("total")
    if record.get("indeterminate") and not total:
        total = None
    counts = f"{data['completed']}/{total}" if total is not None and "completed" in data else "未知"
    return current, counts


def task_percent(record):
    if record.get("indeterminate"):
        return "准备中" if record["status"] == "running" else "—"
    return f"{record['progress']}%"


def task_summary(record):
    """One stable line for the main window, task center and batch page."""
    current, counts = task_counts(record)
    parts = [task_status(record), task_percent(record)]
    if current != "—":
        parts.append(f"当前 {current}")
    if counts != "未知" or record["status"] in ACTIVE:
        parts.append(f"已完成 {counts}")
    if record["status"] in ACTIVE:
        parts.append(f"预计剩余 {task_eta(record)}")
    return " · ".join(parts)


def task_history_row(record):
    """Never persist tool output, paths, credentials or monotonic timestamps."""
    row = {key: record[key] for key in (
        "id", "title", "status", "started", "ended", "progress", "mutating", "indeterminate"
    ) if key in record}
    batch_id = record.get("intake_id")
    if (isinstance(batch_id, str) and len(batch_id) == 32
            and all(c in "0123456789abcdef" for c in batch_id)):
        row["intake_id"] = batch_id
    scan = record.get("scan")
    if isinstance(scan, dict):
        row["scan"] = {k: scan[k] for k in COUNT_KEYS if type(scan.get(k)) is int}
    return row


def read_task_history(rows):
    """Validate rows independently. A malformed record cannot break the window."""
    if not isinstance(rows, list):
        return []
    records = {}
    for row in rows:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(key), str) for key in ("id", "title", "status", "started")
        ):
            continue
        record = task_history_row(row)
        try:
            record["progress"] = max(0, min(100, int(record["progress"])))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if record["status"] in ACTIVE:
            record["status"] = "interrupted"
        if not isinstance(record.get("ended"), str):
            record.pop("ended", None)
        records[record["id"]] = record
    return list(records.values())[-200:]
