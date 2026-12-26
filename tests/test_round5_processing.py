"""Qt → child process → on-disk assertions, with all inputs generated under tmp_path."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog

from config import ToolkitConfig
from ui.pages import lada, repair, subtitle_gen
from ui.services import Events, TaskManager, busy
from utils import tools
from utils.file_ops import OperationJournal


def run(*cmd):
    return subprocess.run(
        list(map(str, cmd)), check=True, capture_output=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


@pytest.fixture
def binaries(monkeypatch):
    paths = {name: shutil.which(name) for name in ("ffmpeg", "ffprobe")}
    if not all(paths.values()):
        pytest.skip("Requires local FFmpeg and FFprobe")
    monkeypatch.setattr(tools, "resolve_tool", lambda name: paths[name])
    return paths["ffmpeg"], paths["ffprobe"]


@pytest.fixture
def manager(qapp, qtbot, monkeypatch):
    value = TaskManager()
    monkeypatch.setattr(TaskManager, "_instance", value)
    isolated = Events()
    monkeypatch.setattr(subtitle_gen, "events", isolated)
    monkeypatch.setattr(lada, "events", isolated)
    yield value
    value.stop_all()
    qtbot.waitUntil(lambda: not value.running(), timeout=10000)
    value._timer.stop()
    value.deleteLater()


def click(button):
    assert button.isVisible() and button.isEnabled(), button.text()
    QTest.mouseClick(button, Qt.LeftButton)


def open_page(qtbot, monkeypatch, cls, cfg, video):
    page = cls(cfg)
    qtbot.addWidget(page)
    page.resize(900, 900)
    page.show()
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *a, **k: ([str(video)], ""))
    from ui.widgets import FileInputActions
    click(page.findChild(FileInputActions).files_button)
    return page


def make_video(ffmpeg, path, *, sub=False, duration=2.4):
    options = []
    if sub:
        sidecar = path.with_suffix(".srt")
        sidecar.write_text("1\n00:00:00,000 --> 00:00:01,500\nSynthetic\n", encoding="utf8")
        options = ["-i", sidecar, "-c:s", "srt"]
    run(ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "testsrc2=size=160x90:rate=12", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        *options, "-t", duration, "-c:v", "libx264", "-threads:v", 1, "-pix_fmt", "yuv420p",
        "-c:a", "aac", path)
    return path


def check_output(binaries, output, *, sub=False):
    ffmpeg, ffprobe = binaries
    data = json.loads(run(ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", output))
    streams = {row["codec_type"]: row for row in data["streams"]}
    assert streams["video"]["codec_name"] == "h264"
    assert (streams["video"]["width"], streams["video"]["height"]) == (160, 90)
    assert streams["audio"]["codec_name"] == "aac"
    assert float(data["format"]["duration"]) == pytest.approx(2.4, abs=.15)
    if sub:
        assert streams["subtitle"]["codec_name"] == "mov_text"
        assert b"Synthetic" in run(ffmpeg, "-v", "error", "-i", output, "-map", "0:s:0", "-f", "srt", "-")
    run(ffmpeg, "-nostdin", "-v", "error", "-xerror", "-i", output,
        "-map", "0:V:0", "-map", "0:a?", "-f", "null", "-")


@pytest.mark.parametrize("case", ["repair", "transcode", "subtitles", "invalid", "stale"])
def test_real_ffmpeg_actions(manager, qtbot, tmp_path, monkeypatch, binaries, case):
    cfg = ToolkitConfig(ffmpeg_gpu_codec="libx264", ffmpeg_hardware_accel="none", transcode_crf=30)
    source = tmp_path / ("movie.mkv" if case in ("transcode", "subtitles", "stale") else "movie.mp4")
    if case == "invalid":
        source.write_bytes(b"unreadable synthetic media")
    else:
        make_video(binaries[0], source, sub=case == "subtitles")
    original = source.read_bytes()
    page = open_page(qtbot, monkeypatch, repair.RepairPage, cfg, source)
    QTest.keyClick(page.cb_skip_small, Qt.Key_Space)
    if case == "repair":
        QTest.keyClick(page.cb_transcode, Qt.Key_Space)
    else:
        click(page.btn_scan)
        qtbot.waitUntil(lambda: not busy(page), timeout=20000)
        assert page.result_table.rowCount() == 1
        if case == "stale":
            original += b"later edit"
            source.write_bytes(original)
    click(page.btn_start)
    qtbot.waitUntil(lambda: not busy(page), timeout=30000)
    record = manager.records[-1]
    assert not list(tmp_path.glob("temp_*"))
    if case in ("invalid", "stale"):
        assert record["status"] == "failed" and page._worker.stats["failed"] == 1
        assert source.read_bytes() == original
        if case == "stale":
            assert not source.with_suffix(".mp4").exists()
        return
    assert record["status"] == "succeeded", page.log_panel.toPlainText()
    assert record["scan"]["success"] == 1
    check_output(binaries, source.with_suffix(".mp4"), sub=case == "subtitles")
    if case == "repair":
        assert source.read_bytes() != original
        entry = next(r for r in OperationJournal().all() if r["kind"] == "video_repair")
        assert Path(entry["backup_path"]).read_bytes() == original
        assert OperationJournal().restore(entry["id"])["ok"]
    assert source.read_bytes() == original


@pytest.mark.parametrize("fault", ["overhang", "undecodable"])
def test_metadata_alone_cannot_validate_video(tmp_path, binaries, fault):
    from workers.ffmpeg import FFmpegRepairWorker
    from utils.lada_tool import validate_output_timing

    ffmpeg, ffprobe = binaries
    source = make_video(ffmpeg, tmp_path / "source.mp4")
    target = tmp_path / "synthetic.mp4"
    if fault == "overhang":
        short = make_video(ffmpeg, tmp_path / "short.mp4", duration=.6)
        run(ffmpeg, "-v", "error", "-i", short, "-i", source, "-map", "0:v:0",
            "-map", "1:a:0", "-c", "copy", target)
    else:
        packets = json.loads(run(ffprobe, "-v", "error", "-select_streams", "v:0",
                                 "-show_packets", "-show_entries", "packet=pos,size",
                                 "-of", "json", source))["packets"]
        payload = bytearray(source.read_bytes())
        pos, size = int(packets[0]["pos"]), int(packets[0]["size"])
        payload[pos:pos+size] = bytes(size)
        target.write_bytes(payload)
    raw = run(ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", target)
    assert float(json.loads(raw)["format"]["duration"]) == pytest.approx(2.4, abs=.15)
    assert not validate_output_timing(source, target, ffprobe)[0]
    worker = FFmpegRepairWorker([str(source)])
    assert not worker._validate_output(source, target)[0]


@pytest.mark.parametrize("video", [True, False])
def test_cover_art_is_not_the_video_stream(tmp_path, binaries, video):
    from utils.video_health import analyze_video
    from utils.lada_tool import validate_output_timing

    ffmpeg, ffprobe = binaries
    base = make_video(ffmpeg, tmp_path / "base.mp4")
    output = tmp_path / "with-cover.mp4"
    cover = tmp_path / "poster.jpg"
    run(ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x64",
        "-frames:v", "1", "-threads:v", "1", cover)
    extra = ["-map", "0:v:0"] if video else []
    run(ffmpeg, "-v", "error", "-i", base, "-i", cover, *extra, "-map", "0:a:0",
        "-map", "1:v:0", "-c", "copy", "-disposition:v:" + str(int(video)), "attached_pic", output)
    info = analyze_video(output, ffprobe=ffprobe)
    if video:
        assert info["is_compatible"] and info["video_codec"] == "h264" and info["width"] == 160
    else:
        assert info["probe_failed"] and not info["is_compatible"]
        assert not validate_output_timing(base, output, ffprobe)[0]


def test_cli_input_change_during_real_repair_cannot_replace_new_video(
    manager, qtbot, tmp_path, monkeypatch, binaries,
):
    from utils import proc

    video = make_video(binaries[0], tmp_path / "movie.mp4")
    replacement = make_video(binaries[0], tmp_path / "other.mp4", duration=1.2).read_bytes()
    cfg = ToolkitConfig(ffmpeg_gpu_codec="libx264", ffmpeg_hardware_accel="none")
    page = open_page(qtbot, monkeypatch, repair.RepairPage, cfg, video)
    QTest.keyClick(page.cb_skip_small, Qt.Key_Space)
    QTest.keyClick(page.cb_transcode, Qt.Key_Space)
    real = proc.run_streaming

    def run_and_edit(cmd, **kwargs):
        result = real(cmd, **kwargs)
        if cmd[-1].endswith(".mp4") and result["code"] == 0:
            video.write_bytes(replacement)
        return result

    monkeypatch.setattr(proc, "run_streaming", run_and_edit)
    click(page.btn_start)
    qtbot.waitUntil(lambda: not busy(page), timeout=20000)
    assert video.read_bytes() == replacement
    assert manager.records[-1]["status"] == "failed"
    assert not list(tmp_path.glob("temp_*"))


# Substitute only the executable prefix. The application's actual CLI building,
# pipes, stdout reader, process-tree cancellation, staging and Qt signals run.
ENGINE = r"""
import sys, time, shutil
from pathlib import Path
kind, case = sys.argv[1:3]
args = sys.argv[3:]
if "--help" in args:
    print("  --input FILE\n  --output DIR\n  --output-file-pattern TEXT" if kind == "lada"
          else "  --output_dir DIR\n  --sub_formats LIST")
    raise SystemExit(0)
if kind == "lada":
    source = Path(args[args.index("--input") + 1])
    out = Path(args[args.index("--output") + 1]) / (source.stem + ".restored.mp4")
else:
    source = Path(args[-1])
    fmt = next(v.split("=", 1)[1] for v in args if v.startswith("--sub_formats="))
    out = Path(next(v.split("=", 1)[1] for v in args if v.startswith("--output_dir="))) / (source.stem + "." + fmt)
print("Processing video: 100%", flush=True)
if case == "missing":
    raise SystemExit(0)
if case == "cancel":
    out.write_bytes(b"partial")
    source.with_suffix(".started").touch()
    time.sleep(45)
elif case in ("invalid", "invalid-lrc"):
    out.write_bytes(b"not a valid subtitle or video")
elif kind == "lada":
    shutil.copyfile(source if case != "audio" else source.with_suffix(".m4a"), out)
else:
    out.write_text("1\n00:00:00,100 --> 00:00:01,500\nSynthetic\n", encoding="utf8")
if case == "changed":
    source.write_bytes(source.read_bytes()+b"later edit")
if case == "nonzero":
    raise SystemExit(2)
"""


@pytest.mark.parametrize("kind,case", [
    (kind, case) for kind in ("whisper", "lada")
    for case in ("success", "missing", "invalid", "nonzero", "cancel", "changed")
] + [("lada", "audio"), ("whisper", "invalid-lrc")])
def test_external_cli_lifecycle(manager, qtbot, tmp_path, monkeypatch, binaries, kind, case):
    ffmpeg, ffprobe = binaries
    source = make_video(ffmpeg, tmp_path / "movie.mp4")
    original = source.read_bytes()
    if case == "audio":
        run(ffmpeg, "-v", "error", "-i", source, "-vn", "-c:a", "copy", source.with_suffix(".m4a"))
    script = tmp_path / "synthetic_cli.py"
    script.write_text(ENGINE, encoding="utf8")
    tool = tmp_path / ("infer.exe" if kind == "whisper" else "lada-cli.exe")
    tool.touch()
    popen = subprocess.Popen
    commands = []

    def start(cmd, *a, **kw):
        if isinstance(cmd, (list, tuple)) and str(cmd[0]) == str(tool):
            commands.append(cmd)
            cmd = [sys.executable, str(script), kind, case, *cmd[1:]]
        return popen(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", start)
    cfg = ToolkitConfig(
        whisper_tool_path=str(tool), whisper_device="cpu",
        whisper_sub_formats="lrc" if case == "invalid-lrc" else "srt",
        lada_cli_path=str(tool), lada_validate_output=True, lada_cpu_affinity="off",
        lada_vram_gate=False, lada_parallel_workers=1,
    )
    cls = lada.LadaPage if kind == "lada" else subtitle_gen.SubtitleGenPage
    page = open_page(qtbot, monkeypatch, cls, cfg, source)
    if kind == "lada":
        page.set_ffprobe(ffprobe)
    target = source.with_suffix(".restored.mp4" if kind == "lada" else "." + cfg.whisper_sub_formats)
    click(page.btn_start)
    if case == "cancel":
        qtbot.waitUntil(source.with_suffix(".started").is_file, timeout=10000)
        click(page.btn_stop)
    qtbot.waitUntil(lambda: not busy(page), timeout=20000)
    assert len(commands) == 2 and "--help" in commands[0]
    expected = original + (b"later edit" if case == "changed" else b"")
    assert source.read_bytes() == expected and not list(tmp_path.glob(".toolkit-*"))
    assert page.btn_start.isEnabled() and not page.btn_stop.isEnabled()
    record = manager.records[-1]
    if case == "success":
        assert record["status"] == "succeeded", page.log_panel.toPlainText()
        assert target.is_file() and record["scan"]["success"] == 1
        if kind == "lada":
            check_output(binaries, target)
            assert page._outputs == [str(target)] and page.btn_replace.isEnabled()
        else:
            assert "Synthetic" in target.read_text(encoding="utf8")
    else:
        expected = "cancelled" if case == "cancel" else "failed"
        assert record["status"] == expected, page.log_panel.toPlainText()
        assert not target.exists() and record["scan"]["success"] == 0
        if kind == "lada":
            assert not page.btn_replace.isEnabled()
        if case == "cancel":
            assert record["scan"]["completed"] == 0
