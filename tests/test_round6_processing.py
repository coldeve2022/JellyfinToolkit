"""Qt and subprocess regressions for burst logs, flow control and progress."""

from pathlib import Path
import subprocess
import sys

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from config import ToolkitConfig
from ui.pages import lada, subtitle_gen
from ui.pages.tasks import TaskCenterPage
from ui.services import Events, TaskManager, busy
from workers import lada_restore


PROGRAM = r"""
import sys, time
from pathlib import Path
kind = sys.argv[1]
root = Path(__file__).parent
args = sys.argv[2:]
if "--help" in args:
    (root / "probing").touch()
    if (root / "stall").exists():
        time.sleep(20)
    print("  --input FILE\n  --output DIR\n  --output-file-pattern TEXT" if kind == "lada"
          else "  --output_dir DIR\n  --sub_formats LIST")
    raise SystemExit(0)
if kind == "lada":
    source = Path(args[args.index("--input") + 1])
    out = Path(args[args.index("--output") + 1]) / (source.stem + ".restored.mp4")
else:
    source = Path(args[-1])
    out = Path(next(a.split("=", 1)[1] for a in args if a.startswith("--output_dir="))) / (source.stem + ".srt")
source.with_suffix(".started").touch()
print("first", flush=True)
for i in range(1200):
    print("Processing video: 37%")
print(source.stem+"-quiet-tail", flush=True)
while not source.with_suffix(".release").exists():
    time.sleep(.02)
print("Processing video: 100%", flush=True)
if (root / (source.stem + ".fail")).exists():
    raise SystemExit(1)
out.write_text("1\n00:00:00,000 --> 00:00:01,000\nsynthetic\n")
"""


@pytest.fixture
def setup_page(tmp_path, qapp, qtbot, monkeypatch):
    manager = TaskManager()
    monkeypatch.setattr(TaskManager, "_instance", manager)
    events = Events()
    monkeypatch.setattr(lada, "events", events)
    monkeypatch.setattr(subtitle_gen, "events", events)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    cli = tmp_path / "tool.exe"
    cli.touch()
    script = tmp_path / "fixture.py"
    script.write_text(PROGRAM, encoding="utf-8")
    original = subprocess.Popen
    processes = []

    def create(kind, *, concurrency=1, gate=False):
        def launch(cmd, *args, **kwargs):
            if str(cmd[0]) == str(cli):
                child = original([sys.executable, str(script), kind, *cmd[1:]], *args, **kwargs)
                processes.append(child)
                return child
            return original(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", launch)
        cfg = ToolkitConfig(
            whisper_tool_path=str(cli), whisper_device="cpu", lada_cli_path=str(cli),
            lada_cpu_affinity="off", lada_validate_output=False, lada_parallel_workers=concurrency,
            lada_device="cuda:0", lada_vram_gate=gate,
        )
        page = lada.LadaPage(cfg) if kind == "lada" else subtitle_gen.SubtitleGenPage(cfg)
        center = TaskCenterPage(cfg)
        for widget in (page, center):
            qtbot.addWidget(widget)
            widget.resize(900, 900)
            widget.show()
        paths = [tmp_path / f"movie{i}.mp4" for i in range(3)]
        for path in paths:
            path.write_bytes(b"synthetic video")
        page._add_paths(list(map(str, paths)))
        return page, center, paths, processes

    yield create
    manager.stop_all()
    qtbot.waitUntil(lambda: not manager.running(), timeout=8000)
    assert all(child.poll() is not None for child in processes)
    manager._timer.stop()
    manager.deleteLater()


def click(button):
    assert button.isVisible() and button.isEnabled()
    QTest.mouseClick(button, Qt.LeftButton)


@pytest.mark.parametrize("kind,slots", [("whisper", 1), ("lada", 2)])
def test_burst_pause_resume_and_stop(setup_page, qtbot, kind, slots):
    page, center, paths, processes = setup_page(kind, concurrency=slots)
    click(page.btn_start)
    log_batches, progress = [], []
    page.worker.log.connect(log_batches.append)
    if kind == "lada":
        page.worker.file_progress.connect(lambda path, value: progress.append((path, value)))
    try:
        qtbot.waitUntil(lambda: all(p.with_suffix(".started").exists() for p in paths[:slots]),
                        timeout=10000)
        qtbot.waitUntil(lambda: all(p.stem + "-quiet-tail" in page.log_panel.toPlainText()
                                    for p in paths[:slots]), timeout=6000)
        assert page.log_panel.toPlainText().count("Processing video: 37%") == 1200 * slots
        assert len(log_batches) < 100
        if kind == "lada":
            assert len(progress) == 2
            qtbot.waitUntil(lambda: "37%" in page.lbl_status.text())
            assert "第 1、2 项" in center.summary.text()
        assert "已完成 0/3" in center.summary.text()
        click(page.btn_pause)
        qtbot.waitUntil(lambda: "后暂停" in center.summary.text())
        if slots == 2:
            # Finish the second slot first; it must not take the third video.
            paths[1].with_suffix(".fail").touch()
            paths[1].with_suffix(".release").touch()
            qtbot.waitUntil(lambda: "已完成 1/3" in center.summary.text())
            assert "第 1 项" in center.summary.text()
        paths[0].with_suffix(".release").touch()
        qtbot.waitUntil(lambda: "已暂停" in center.summary.text(), timeout=8000)
        assert f"已完成 {slots}/3" in center.summary.text()
        assert "预计剩余 未知" in center.summary.text()
        assert not paths[slots].with_suffix(".started").exists()
        click(page.btn_pause)
        qtbot.waitUntil(paths[slots].with_suffix(".started").exists, timeout=6000)
        click(center.btn_stop)
        qtbot.waitUntil(lambda: not busy(page), timeout=6000)
        record = center.manager.records[-1]
        assert record["status"] == "cancelled"
        assert record["scan"]["completed"] == slots
        assert record["scan"]["success"] == 1
        assert record["scan"]["failed"] == slots - 1
        assert all(child.poll() is not None for child in processes)
        assert page.btn_start.isEnabled() and not page.btn_pause.isEnabled()
    finally:
        page.worker.stop()


@pytest.mark.parametrize("kind", ["whisper", "lada"])
@pytest.mark.parametrize("manual", [True, False])
def test_cancel_silent_probe(setup_page, tmp_path, qtbot, kind, manual):
    page, center, paths, processes = setup_page(kind)
    (tmp_path / "stall").touch()
    if manual:
        click(page.btn_tool)
        click(page.btn_probe)
    else:
        click(page.btn_start)
    qtbot.waitUntil((tmp_path / "probing").exists, timeout=6000)
    click(page.btn_stop)
    qtbot.waitUntil(lambda: not busy(page), timeout=5000)
    assert center.manager.records[-1]["status"] == "cancelled"
    assert len(processes) == 1 and processes[0].poll() is not None
    assert not any(p.with_suffix(".started").exists() for p in paths)
    assert not page.btn_stop.isEnabled()


def test_memory_gate_is_visible_and_interruptible(setup_page, qtbot, monkeypatch):
    page, center, paths, _ = setup_page("lada", concurrency=2, gate=True)
    monkeypatch.setattr(lada_restore.gpu, "vram_used_gb", lambda *a: 100.)
    click(page.btn_start)
    qtbot.waitUntil(lambda: "等待显存" in center.summary.text(), timeout=6000)
    assert "预计剩余 未知" in center.summary.text()
    click(page.btn_stop)
    qtbot.waitUntil(lambda: not busy(page), timeout=1500)
    assert center.manager.records[-1]["status"] == "cancelled"
    assert not any(p.with_suffix(".started").exists() for p in paths)


def test_pausing_final_inflight_slot_does_not_strand_empty_queue(setup_page, qtbot):
    page, center, paths, processes = setup_page("lada")
    page.list_files.takeItem(2)
    page.list_files.takeItem(1)
    click(page.btn_start)
    qtbot.waitUntil(paths[0].with_suffix(".started").exists, timeout=6000)
    click(page.btn_pause)
    paths[0].with_suffix(".release").touch()
    qtbot.waitUntil(lambda: not busy(page), timeout=5000)
    assert center.manager.records[-1]["status"] == "succeeded"
    assert page.worker.stats["ok"] == 1 and len(processes) == 2


def test_gate_exception_is_an_error_and_releases_the_queue(setup_page, qtbot, monkeypatch):
    page, center, paths, _ = setup_page("lada", concurrency=2, gate=True)

    def unavailable(*_):
        raise OSError("fixture gate failure")

    monkeypatch.setattr(lada_restore.gpu, "vram_used_gb", unavailable)
    click(page.btn_start)
    qtbot.waitUntil(lambda: not busy(page), timeout=6000)
    assert center.manager.records[-1]["status"] == "failed"
    assert "fixture gate failure" in center.manager.records[-1]["error"]
    assert all(not p.with_suffix(".started").exists() for p in paths)
    assert page.btn_start.isEnabled()


def test_help_output_is_not_limited_to_the_tail(tmp_path):
    from utils.engine_output import probe_output

    code, text = probe_output(
        [sys.executable, "-c", "print('  --output_dir DIR'); print('detail\\n' * 800)"],
        5, lambda: False,
    )
    assert code == 0 and text.startswith("  --output_dir")
    assert text.count("detail") == 800
