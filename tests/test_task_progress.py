"""No engine, media library or Qt event loop required."""
from utils.task_progress import (
    BatchProgress, task_counts, task_eta, task_history_row, task_status, task_summary,
)


def test_serial_progress_uses_measured_successes_only():
    now = [0]
    events = []
    batch = BatchProgress(5, "生成字幕", events.append, clock=lambda: now[0])
    record = {"status": "running", "progress": 0}
    batch.start("first")
    record["scan"] = events[-1]
    assert task_counts(record) == ("第 1 项", "0/5")
    assert task_eta(record, now=0) == "未知"
    now[0] += 30
    batch.finish(True, skipped=True)
    batch.start("second")
    now[0] += 90
    batch.finish(False)
    batch.start("third")
    record["scan"] = events[-1]
    assert task_counts(record) == ("第 3 项", "2/5")
    assert task_eta(record, now=120) == "未知"
    now[0] += 40
    batch.finish(True)
    batch.paused()
    record["scan"] = events[-1]
    assert task_status(record) == "已暂停"
    assert task_eta(record, now=160) == "未知"
    now[0] += 3600
    batch.start("fourth")
    record["scan"] = events[-1]
    assert task_counts(record) == ("第 4 项", "3/5")
    assert task_eta(record, now=3760) == "约 1 分 20 秒"
    assert task_eta(record, now=3800) == "约 40 秒"
    assert task_eta(record, now=3840) == "未知"
    now[0] += 20
    batch.finish(True)
    batch.start("fifth")
    record["scan"] = events[-1]
    assert task_eta(record, now=3780) == "约 30 秒"
    assert record["scan"]["samples"] == 2
    assert events[0]["completed"] == 0
    record["pause_pending"] = True
    assert task_status(record) == "本项后暂停"
    assert task_eta(record, now=3780) == "未知"
    record["status"] = "stopping"
    assert task_status(record) == "正在停止"
    record["status"] = "cancelled"
    assert task_counts(record) == ("—", "4/5")
    assert "预计剩余" not in task_summary(record)


def test_history_keeps_counts_only_and_handles_old_records():
    old = dict(id="id", title="任务", status="running", progress=90, started="now")
    assert "当前 未知" in task_summary(old)
    assert "已完成 未知" in task_summary(old)
    assert "预计剩余 未知" in task_summary(old)
    old.update(logs=["secret"], detail="secret", error="secret", scan={
        "completed": 7, "total": 11, "detail": "secret", "active": [{"path": "secret"}],
        "eta_deadline": 12345, "success": "secret",
    })
    assert task_counts(old) == ("1 项处理中", "7/11")
    saved = task_history_row(old)
    assert "secret" not in str(saved)
    assert saved["scan"] == {"completed": 7, "total": 11}


def test_discovery_never_implies_zero_files_or_serial_index():
    record = dict(status="running", progress=0, indeterminate=True,
                  scan=dict(completed=0, total=0, discovered=50))
    assert task_counts(record) == ("未知", "未知")
    assert "准备中" in task_summary(record)
    assert "0%" not in task_summary(record)
    record["status"] = "failed"
    assert "准备中" not in task_summary(record)


def test_bad_or_duplicate_history_rows_do_not_break_selection():
    from utils.task_progress import read_task_history

    row = dict(id="a", title="fixture", started="now", progress="16", status="running", ended=None)
    rows = [row, None, dict(row, id="b", progress=None), dict(row, title="new")]
    history = read_task_history(rows)
    assert len(history) == 1
    assert history[0]["title"] == "new"
    assert history[0]["progress"] == 16
    assert history[0]["status"] == "interrupted"
    assert "ended" not in history[0]
