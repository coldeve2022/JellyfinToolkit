"""Local-only intake workflow. A disposable CPU child replaces just the external CLI."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import config
from automation import intake_subtitles as subs
from automation.plans import file_identity
from utils.file_ops import OperationJournal


CAPTION = "1\n00:00:00,200 --> 00:00:02,700\n你好，今天去看电影。\n"
KW = dict(cancel=lambda: False, log=lambda _: None)


def make_row(folder, name="film"):
    video = folder / f"{name}.mp4"
    video.write_bytes(b"synthetic only")
    return dict(
        id=name, src=str(video), dst=str(video), kind="matched",
        verification=dict(ok=True, path=str(video), size=video.stat().st_size, dur=3.0,
                          audio=True, tag=True, dbsize=True, identity=file_identity(video)),
    )


def read_one(cfg, row):
    return subs.inspect(cfg, [row], **KW, progress=lambda _: None)[row["id"]]


def test_inventory_reads_each_directory_once_and_never_writes(tmp_path, monkeypatch):
    cfg = config.ToolkitConfig()
    rows = [make_row(tmp_path, name) for name in ("A", "A.2", "B", "C", "D", "E", "F")]
    (tmp_path / "A.2.ZH.srt").write_text(CAPTION, encoding="utf8")
    (tmp_path / "A.part.srt").write_text(CAPTION, encoding="utf8")
    (tmp_path / "B.Zh.ASS").write_text(
        "[Events]\nFormat: Start,End,Text\nDialogue: 0:00:00.01,0:00:02.30,你好，谢谢。",
        encoding="utf8",
    )
    (tmp_path / "C.ssa").write_text("[Script Info]\nTitle:标题不得作为中文正文", encoding="utf8")
    (tmp_path / "D.eng.srt").write_text(CAPTION.replace("你好，今天去看电影。", "Hello world"), encoding="utf8")
    (tmp_path / "E.srt").write_bytes(b"\xff\xff")
    (tmp_path / "Subs").mkdir()
    (tmp_path / "Subs" / "F.zh.vtt").write_text(
        "WEBVTT\n\n00:00.500 --> 00:02.900\n你好，明天见。", encoding="utf8"
    )
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    scans = []
    real = os.scandir

    def counted(folder):
        scans.append(Path(folder))
        return real(folder)

    progress = []
    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", counted)
        results = subs.inspect(cfg, rows, **KW, progress=progress.append)
    assert progress[-1] == 100 and scans.count(tmp_path) == 1
    assert results["A"]["state"] == "missing"
    assert all(results[name]["state"] == "skipped_existing" for name in ("A.2", "B", "F"))
    assert results["B"]["last_ms"] == 2300 and results["B"]["cue_count"] == 1
    assert results["C"]["state"] == "review" and not results["C"]["can_review"]
    assert results["D"]["language"] == "en" and results["D"]["state"] == "review"
    assert results["E"]["state"] == "review" and not results["E"]["can_review"]
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


@pytest.mark.parametrize(("change", "state"), [
    ({"audio": False}, "skipped_no_audio"), ({"audio": None}, "review"),
    ({"ok": False}, "stale"), ({"dbsize": False}, "stale"), ({"tag": False}, "stale"),
    ({"size": 9001}, "stale"), ({"identity": None}, "stale"),
])
def test_invalid_or_unknown_verification_never_spawns(tmp_path, change, state):
    row = make_row(tmp_path)
    row["verification"].update(change)
    result = subs.generate_item(config.ToolkitConfig(), row, tmp_path / "batch", **KW)
    assert result["state"] == state and not (tmp_path / "batch").exists()


def test_template_and_shared_stem_do_not_trigger_generation(tmp_path):
    cfg = config.ToolkitConfig()
    assert read_one(cfg, make_row(tmp_path, "theme_video"))["state"] == "skipped_template"
    row = make_row(tmp_path)
    (tmp_path / "film.mkv").touch()
    assert read_one(cfg, row)["state"] in ("stale", "review")


PROGRAM = r"""
from pathlib import Path
import sys
mode = sys.argv[1]
if "--help" in sys.argv:
    print("  --device NAME\n  --task TASK\n  --sub_formats LIST\n  --output_dir DIR\n  --overwrite")
    raise SystemExit(0)
assert "--task=translate" in sys.argv and "--device=cpu" in sys.argv
assert "--overwrite" not in sys.argv
video = Path(sys.argv[-1])
assert video.name == 'input.mp4' and video.read_bytes() == b'synthetic only'
out = Path(next(a.split('=',1)[1] for a in sys.argv if a.startswith('--output_dir=')))
text = "1\n00:00:00,200 --> 00:00:02,700\n你好，今天去看电影。\n"
if mode == "empty":
    text = ""
if mode == "overflow":
    text = text.replace("02,700", "17,000")
if mode != "missing":
    (out / "input.srt").write_text(text, encoding="utf-8")
if mode == "nonzero":
    raise SystemExit(1)
"""


@pytest.fixture
def cli(tmp_path, monkeypatch):
    tool = tmp_path / "infer.exe"
    tool.touch()
    script = tmp_path / "engine.py"
    script.write_text(PROGRAM, encoding="utf8")
    actual = subprocess.Popen
    mode = ["normal"]
    commands = []

    def launch(cmd, **kw):
        assert str(cmd[0]) == str(tool)
        commands.append(cmd)
        return actual([sys.executable, "-I", "-B", str(script), mode[0], *cmd[1:]], **kw)

    monkeypatch.setattr(subprocess, "Popen", launch)
    cfg = config.ToolkitConfig(whisper_tool_path=str(tool), whisper_device="cpu",
                               whisper_overwrite=True, whisper_sub_formats="vtt")
    row = make_row(tmp_path)
    row["subtitle"] = read_one(cfg, row)
    return cfg, row, tmp_path / "batch", commands, mode


def test_private_generation_explicit_review_reinspection_and_rollback(cli):
    cfg, row, batch, commands, _ = cli
    final = Path(row["dst"]).with_suffix(".srt")
    candidate = subs.generate_item(cfg, row, batch, **KW)
    assert candidate["state"] == "review" and candidate["can_review"], candidate
    assert "今天" in candidate["preview"] and candidate["coverage"] == pytest.approx(.9)
    assert Path(candidate["path"]).is_relative_to(batch) and not final.exists()
    assert cfg.whisper_overwrite and cfg.whisper_sub_formats == "vtt"
    assert not list(batch.rglob("*.mp4")) and not (config.DATA_DIR / "media_operations.db").exists()
    row["subtitle"] = json.loads(json.dumps(candidate))
    assert subs.generate_item(cfg, row, batch, **KW) == row["subtitle"] and len(commands) == 2
    approved = subs.review_item(cfg, row, batch, **KW)
    assert approved["state"] == "approved" and approved["operation_id"], approved
    assert final.read_text(encoding="utf8").strip() == CAPTION.strip()
    row["subtitle"] = approved
    assert read_one(cfg, row)["operation_id"] == approved["operation_id"]
    rollback = subs.rollback_item(cfg, row, batch, **KW)
    assert rollback["ok"] and rollback["rolled_back"] and not final.exists()
    assert Path(rollback["path"]).is_file()
    assert OperationJournal().get(approved["operation_id"])["state"] == "rolled_back"


@pytest.mark.parametrize("mode", ["empty", "nonzero", "missing", "overflow"])
def test_invalid_cli_result_not_installable(cli, mode):
    cfg, row, batch, _, args = cli
    args[0] = mode
    result = subs.generate_item(cfg, row, batch, **KW)
    assert result["state"] == "failed" and not result["can_review"]
    assert not Path(row["dst"]).with_suffix(".srt").exists()
    assert not list(batch.rglob("*.srt"))


@pytest.mark.parametrize("case", ["candidate", "new_sidecar", "changed_video", "tamper_target"])
def test_human_approval_and_rollback_revalidate(cli, case):
    cfg, row, batch, _, _ = cli
    row["subtitle"] = subs.generate_item(cfg, row, batch, **KW)
    video = Path(row["dst"])
    final = video.with_suffix(".srt")
    if case == "candidate":
        Path(row["subtitle"]["path"]).write_bytes(b"edited")
    if case == "new_sidecar":
        final.write_bytes(b"other editor")
    if case == "changed_video":
        video.write_bytes(b"replacement")
    result = subs.review_item(cfg, row, batch, **KW)
    if case == "tamper_target":
        assert result["state"] == "approved"
        row["subtitle"] = result
        final.write_bytes(b"other editor")
        assert not subs.rollback_item(cfg, row, batch, **KW)["ok"]
    else:
        assert result["state"] == "stale"
    if case in ("new_sidecar", "tamper_target"):
        assert final.read_bytes() == b"other editor"
    else:
        assert not final.exists()


def test_existing_ambiguous_track_manual_acceptance_is_read_only(cli):
    cfg, row, batch, commands, _ = cli
    existing = Path(row["dst"]).with_suffix(".zh.srt")
    existing.write_text(CAPTION.replace("你好，今天去看电影。", "東京"), encoding="utf8")
    original = existing.read_bytes()
    row["subtitle"] = subs.generate_item(cfg, row, batch, **KW)
    assert row["subtitle"]["state"] == "review" and row["subtitle"]["can_review"]
    row["subtitle"] = subs.review_item(cfg, row, batch, **KW)
    assert row["subtitle"]["state"] == "approved"
    result = subs.rollback_item(cfg, row, batch, **KW)
    assert result["ok"] and not result["rolled_back"]
    assert not commands and existing.read_bytes() == original


def test_cancel_before_input_cannot_create_candidate(cli):
    cfg, row, batch, commands, _ = cli
    with pytest.raises(InterruptedError):
        subs.generate_item(cfg, row, batch, cancel=lambda: True, log=lambda _: None)
    assert not commands and not batch.exists()
