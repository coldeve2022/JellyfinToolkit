"""Exercise command construction and output validation using synthetic tool output."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import ToolkitConfig
from utils import file_ops, proc, whisper_tool
from utils.task_progress import task_item_timing
from workers.whisper_gen import WhisperGenWorker


SRT = "1\n00:00:01,000 --> 00:00:02,000\nhello\n"
VTT = "WEBVTT\n\n00:01.000 --> 00:02.000\nhello\n"


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "fixture.mp4"
    path.write_bytes(b"synthetic")
    return path


def test_real_command_path_has_only_supported_options_and_measured_stages(qapp, source, monkeypatch):
    cfg = ToolkitConfig(whisper_model="small", whisper_sub_formats="srt, .VTT, srt",
                        whisper_batching=True, whisper_max_batch_size=5)
    options = {"--model", "--enable_batching", "--output_dir", "--sub_formats"}
    worker = WhisperGenWorker(cfg, [source], "synthetic", options)
    updates = []
    worker.task_status.connect(updates.append)

    def fake(cmd, **kwargs):
        assert cmd[-1] == str(source)
        assert "--enable_batching" in cmd and "--model=small" in cmd
        assert "--sub_formats=srt,vtt" in cmd
        assert not any("batch_size=" in arg for arg in cmd)
        destination = Path(next(a.split("=", 1)[1] for a in cmd if a.startswith("--output_dir=")))
        assert destination != source.parent
        kwargs["on_line"]("Loading model 100%")
        assert updates[-1]["completed"] == updates[-1]["progress"] == 0
        (destination / "fixture.srt").write_text(SRT)
        (destination / "fixture.vtt").write_text(VTT)
        return dict(code=0, error="")

    monkeypatch.setattr(proc, "run_streaming", fake)
    worker.run()
    assert worker.stats["ok"] == 1 and not worker.stats["fail"]
    assert [event["phase"] for event in updates[:-1]] == [
        "准备字幕", "运行识别引擎", "校验字幕", "清理字幕", "安装字幕",
    ]
    assert len({event["item_started"] for event in updates[:-1]}) == 1
    # Use the middle of the second for a real clock. With an arbitrary
    # monotonic origin (e.g. 65.0000002), (start + 65) - start can be < 65.
    assert "00:01:05" in task_item_timing(
        {"scan": updates[1], "status": "running"}, now=updates[0]["item_started"] + 65.5,
    )
    assert updates[-1]["completed"] == 1
    assert all(source.with_suffix(ext).is_file() for ext in (".srt", ".vtt"))
    assert not whisper_tool.skipped_arguments({"model": "small"}, options)
    assert not list(source.parent.glob(".toolkit-infer-*"))


@pytest.mark.parametrize("now, expected", [
    (192.999, "00:01:04"),
    (193.0, "00:01:05"),
    (193.999, "00:01:05"),
    (194.0, "00:01:06"),
])
def test_engine_time_at_second_boundaries(now, expected):
    record = {"scan": {"item_started": 128.0, "current": 1, "phase": "运行识别引擎"},
              "status": "running"}
    assert task_item_timing(record, now=now) == f"运行识别引擎 · 本项已用 {expected}"


@pytest.mark.parametrize("new_content", [None, "", "WEBVTT\n\ninvalid"])
def test_incomplete_format_set_cannot_install_any_output(source, monkeypatch, new_content):
    cfg = ToolkitConfig(whisper_sub_formats="srt,vtt", whisper_overwrite=True)
    source.with_suffix(".srt").write_text("old")

    def fake(exe, path, **kwargs):
        staged = Path(kwargs["output_dir"])
        (staged / "fixture.srt").write_text(SRT)
        if new_content is not None:
            (staged / "fixture.vtt").write_text(new_content)
        return dict(code=0)

    monkeypatch.setattr(whisper_tool, "run_one", fake)
    worker = WhisperGenWorker(cfg, [source], "synthetic")
    worker.run()
    assert worker.stats["fail"] == 1 and not worker.stats["ok"]
    assert source.with_suffix(".srt").read_text() == "old"
    assert not source.with_suffix(".vtt").exists()
    assert not file_ops.OperationJournal().all()


@pytest.mark.parametrize("existing,overwrite", [(True, True), (False, True), (False, False)])
def test_competing_subtitle_is_preserved_and_batch_rolls_back(source, monkeypatch, existing, overwrite):
    cfg = ToolkitConfig(whisper_sub_formats="srt,vtt", whisper_overwrite=overwrite)
    if existing:
        source.with_suffix(".vtt").write_text("old")

    def fake(exe, path, **kwargs):
        assert path == str(source)
        staged = Path(kwargs["output_dir"])
        (staged / "fixture.srt").write_text(SRT)
        (staged / "fixture.vtt").write_text(VTT)
        source.with_suffix(".vtt").write_text("other editor")
        return dict(code=0)

    monkeypatch.setattr(whisper_tool, "run_one", fake)
    worker = WhisperGenWorker(cfg, [source], "synthetic")
    ok, _ = worker._one(str(source))
    assert not ok and source.with_suffix(".vtt").read_text() == "other editor"
    assert not source.with_suffix(".srt").exists()
    assert not list(source.parent.glob(".toolkit-infer-*"))


@pytest.mark.parametrize("action", ["success", "failure", "cancel", "full"])
def test_legacy_engine_uses_isolated_copy(source, monkeypatch, action):
    cfg = ToolkitConfig(whisper_output_dir=str(source.parent / "captions"))
    worker = WhisperGenWorker(cfg, [source], "synthetic", {"--sub_formats"})
    if action == "full":
        monkeypatch.setattr("workers.whisper_gen.shutil.disk_usage", lambda p: SimpleNamespace(free=0))
    elif action == "cancel":
        worker.log.connect(lambda msg: worker.stop())
    calls = []

    def fake(cmd, **kwargs):
        calls.append(cmd)
        copy = Path(cmd[-1])
        assert not copy.samefile(source) and copy.read_bytes() == source.read_bytes()
        assert not any(arg.startswith("--output_dir") for arg in cmd)
        copy.with_suffix(".srt").write_text(SRT)
        return dict(code=1 if action == "failure" else 0, error="")

    monkeypatch.setattr(proc, "run_streaming", fake)
    ok, why = worker._one(str(source))
    assert bool(calls) == (action in ("success", "failure"))
    assert ok == (action == "success"), why
    assert not source.with_suffix(".srt").exists()
    assert source.read_bytes() == b"synthetic"
    assert not list(source.parent.rglob(".toolkit-infer-*"))
    destination = file_ops.mapped_output_directory(source, cfg.whisper_output_dir)
    assert (destination / "fixture.srt").exists() == ok


def test_output_collision_between_checks_never_authorizes_overwrite(source, monkeypatch):
    target = source.with_suffix(".srt")
    old_exists = Path.exists

    def exists(path):
        result = old_exists(path)
        if path == target and not result:
            target.write_text("other editor")
        return result

    monkeypatch.setattr(Path, "exists", exists)
    result = file_ops.safe_replace(source, target, allow_overwrite=False)
    assert not result["ok"] and target.read_text() == "other editor"


def test_failed_help_is_not_evidence_of_legacy_tool(source, monkeypatch):
    monkeypatch.setattr(whisper_tool.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        stdout="  --batch_size SIZE", stderr="", returncode=2))
    assert not whisper_tool.probe(source)["ok"]
    with pytest.raises(ValueError):
        whisper_tool.output_formats("srt,mp4")
