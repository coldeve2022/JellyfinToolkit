"""Click-driven local workflows. Stub CLI boundaries, not file installation or validation."""

from pathlib import Path
from threading import Event
from threading import get_ident

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog

from config import ToolkitConfig
from ui.pages import subtitle_gen, lada, repair
from ui.services import busy, Events
from utils import whisper_tool, lada_tool, proc, subtitle_clean


@pytest.fixture
def generation(qtbot, tmp_path, monkeypatch):
    exe = tmp_path / "fake.exe"
    exe.touch()
    page = subtitle_gen.SubtitleGenPage(ToolkitConfig(
        whisper_tool_path=str(exe), whisper_overwrite=True, whisper_device="cpu"
    ))
    qtbot.addWidget(page)
    page.show()
    monkeypatch.setattr(subtitle_gen, "events", Events())
    probes, commands = [], []

    def probe(tool, *, should_stop=None):
        probes.append(get_ident())
        return {"ok": True, "options": {"--device", "--output_dir", "--sub_formats"}}

    def engine(cmd, **kwargs):
        commands.append(cmd)
        dest = Path(next(x.split("=", 1)[1] for x in cmd if x.startswith("--output_dir=")))
        source = Path(cmd[-1])
        if source.name != "broken.mp4":
            (dest / source.with_suffix(".srt").name).write_text(
                "1\n00:00:01,000 --> 00:00:03,000\nsynthetic\n"
            )
        return {"code": 0, "error": ""}

    monkeypatch.setattr(whisper_tool, "probe", probe)
    monkeypatch.setattr(proc, "run_streaming", engine)
    return page, probes, commands


def click(control):
    assert control.isVisible() and control.isEnabled()
    QTest.mouseClick(control, Qt.LeftButton)


def test_folder_to_validated_subtitles_keeps_manual_queue(generation, tmp_path, monkeypatch, qtbot):
    page, probes, commands = generation
    folder = tmp_path / "chosen"
    folder.mkdir()
    for stem in ("manual", "present", "first", "second", "broken", "trailer"):
        (folder / f"{stem}.mp4").write_bytes(b"fixture")
    (folder / "present.zh.srt").write_text("preserve")
    page._add_paths([folder / "manual.mp4"])
    assert not probes and not commands
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a: str(folder))
    click(page.btn_quick)
    qtbot.waitUntil(lambda: page.worker is not None and not busy(page), timeout=5000)
    assert len(probes) == 1 and probes[0] != get_ident()
    assert {Path(cmd[-1]).name for cmd in commands} == {"first.mp4", "second.mp4", "broken.mp4"}
    assert all("--device=cpu" in cmd and "--overwrite" not in cmd for cmd in commands)
    assert page.worker.stats["ok"] == 2 and page.worker.stats["fail"] == 1
    assert (folder / "first.srt").is_file() and (folder / "second.srt").is_file()
    assert (folder / "present.zh.srt").read_text() == "preserve"
    assert not (folder / "manual.srt").exists()
    assert page.list_files.get_all_paths() == [str(folder / "manual.mp4"), str(folder / "broken.mp4")]


def test_refilter_and_repeat_use_existing_inventory(generation, tmp_path, monkeypatch, qtbot):
    page, probes, commands = generation
    original = subtitle_clean.find_subtitles
    checks = []

    def lookup(*args, **kwargs):
        checks.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(subtitle_clean, "find_subtitles", lookup)
    file = tmp_path / "film.mp4"
    file.touch()
    file.with_suffix(".vtt").write_text("old")
    page._add_paths([file])
    assert page.list_files.count() == 1
    page.combo_formats.setEditText("vtt")
    assert page.list_files.count() == 0
    click(page.chk_only_missing)
    assert page.list_files.count() == 1
    click(page.chk_only_missing)
    page.combo_formats.setEditText("srt")
    assert page.list_files.count() == 1 and len(checks) == 1
    for name in ("film", "next", "last"):
        if name != "film":
            other = tmp_path / f"{name}.mp4"
            other.touch()
            page._add_paths([other])
        if name == "last":
            Path(page.cfg.whisper_tool_path).write_bytes(b"new version")
        click(page.btn_start)
        qtbot.waitUntil(lambda: not busy(page))
        assert page.list_files.count() == 0
    assert len(probes) == 2 and len(commands) == 3
    assert file.with_suffix(".vtt").read_text() == "old"


def test_lada_runtime_probe_uses_verified_single_device_only(qtbot, tmp_path, monkeypatch):
    from workers import lada_restore

    cli = tmp_path / "fake.exe"
    cli.touch()
    movie = tmp_path / "feature.mp4"
    movie.touch()
    cfg = ToolkitConfig(lada_cli_path=str(cli), lada_device="", lada_validate_output=False,
                        lada_cpu_affinity="off", lada_vram_gate=False)
    page = lada.LadaPage(cfg)
    qtbot.addWidget(page)
    page.show()
    calls, devices = [], []

    def cli_command(cli, flags, timeout, *, should_stop=None):
        calls.append(flags[0])
        if flags[0] == "--help":
            return 0, "  --input FILE\n  --output DIR\n  --device NAME\n  --list-devices"
        return 0, "Name      Description\n--------- -----------\ncuda:3    local GPU"

    def run(cli, path, destination, **options):
        devices.append(options["device"])
        (Path(destination) / "feature.restored.mp4").write_bytes(b"synthetic")
        return {"code": 0}

    monkeypatch.setattr(lada_tool, "_run", cli_command)
    monkeypatch.setattr(lada_tool, "run_one", run)
    monkeypatch.setattr(lada_restore.cpu_affinity, "detect_affinity", lambda *a: {})
    monkeypatch.setattr(lada_restore.cpu_affinity, "describe_affinity", lambda info: "")
    page._add_paths([movie])
    assert not calls
    click(page.btn_start)
    qtbot.waitUntil(lambda: not busy(page))
    assert calls == ["--help", "--list-devices"]
    assert devices == ["cuda:3"] and cfg.lada_device == ""


def test_healthy_input_never_starts_encoder_probes(qtbot, tmp_path, monkeypatch):
    from workers import ffmpeg
    page = repair.RepairPage(ToolkitConfig())
    qtbot.addWidget(page)
    page.show()
    video = tmp_path / "movie.mp4"
    video.touch()
    page._on_files_dropped([str(video)])
    page.cb_skip_small.setChecked(False)
    calls = []
    monkeypatch.setattr(ffmpeg, "_ffmpeg_path", lambda: "fixture")
    monkeypatch.setattr(ffmpeg, "analyze_video", lambda _: {"is_corrupted": False, "is_compatible": True})
    monkeypatch.setattr(ffmpeg.FFmpegRepairWorker, "_resolve_codec", lambda _: calls.append(True))
    click(page.btn_start)
    qtbot.waitUntil(lambda: not busy(page))
    assert page._worker.stats["skipped"] == 1 and not calls


def test_cancel_quick_discovery_never_starts_inference(generation, tmp_path, monkeypatch, qtbot):
    page, probes, commands = generation
    entered, release = Event(), Event()
    video = tmp_path / "unprocessed.mp4"
    video.touch()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a: str(tmp_path))

    def delayed(*args, **kwargs):
        entered.set()
        release.wait(4)
        yield str(video)

    monkeypatch.setattr("utils.file_scan.iter_media_files", delayed)
    click(page.btn_quick)
    try:
        qtbot.waitUntil(entered.is_set)
        click(page.btn_stop)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not busy(page))
    qtbot.wait(75)
    assert "取消检查" in page.lbl_status.text()
    assert not probes and not commands and not page.worker
