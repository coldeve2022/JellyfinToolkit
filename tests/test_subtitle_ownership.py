"""One real sidecar must not suppress or authorize writes for a shorter title."""

from pathlib import Path

import pytest

from config import ToolkitConfig
from tests.test_round4_processing import generation as generation
from utils import subtitle_clean, whisper_tool
from utils.file_ops import source_output_key

CAPTION = "1\n00:00:00,300 --> 00:00:03,000\n已有字幕\n"


@pytest.mark.parametrize("location", ["adjacent", "Subs", "subs", "output", "mapped"])
def test_longest_sibling_owns_language_variants_across_folders(tmp_path, location):
    video = tmp_path / "film.mp4"
    other = tmp_path / "film.2.MKV"
    episode = tmp_path / "film.2.disc.3.mp4"
    for path in (video, other, episode):
        path.touch()
    output = tmp_path / "output"
    folder = {
        "adjacent": tmp_path,
        "Subs": tmp_path / "Subs",
        "subs": tmp_path / "subs",
        "output": output,
        "mapped": output / source_output_key(episode),
    }[location]
    folder.mkdir(parents=True, exist_ok=True)
    owned = folder / "film.2.disc.3.zh-Hans.forced.srt"
    owned.write_text(CAPTION, encoding="utf8")
    index = subtitle_clean.SubtitleIndex(strict=True)

    def tracks(path):
        return subtitle_clean.find_subtitles(path, ["srt"], output, index=index)

    assert tracks(video) == []
    assert tracks(other) == []
    # On case-insensitive volumes both Subs and subs can refer to this
    # directory. Require exactly one result and verify its filesystem identity.
    track, = tracks(episode)
    assert track.samefile(owned)


def test_ownership_never_leaks_between_source_directories_or_scans(tmp_path):
    first, second, shared = (tmp_path / name for name in ("first", "second", "shared"))
    for folder in first, second, shared:
        folder.mkdir()
        (folder / "film.mp4").touch()
    sibling = first / "film.2.mkv"
    sibling.touch()
    (second / sibling.name).mkdir()
    (second / "film.2.jpg").touch()
    caption = shared / "film.2.chs.srt"
    caption.touch()
    index = subtitle_clean.SubtitleIndex()

    def tracks(folder, snapshot):
        return subtitle_clean.find_subtitles(folder / "film.mp4", output_dir=shared, index=snapshot)

    assert tracks(first, index) == []
    assert tracks(second, index) == [caption]
    sibling.unlink()
    assert tracks(first, index) == []
    assert tracks(first, subtitle_clean.SubtitleIndex()) == [caption]


@pytest.mark.parametrize("malformed_output", [False, True])
def test_inventory_to_batch_to_worker_never_replaces_neighbour(
    tmp_path, monkeypatch, malformed_output
):
    from automation._subtitle_inventory import DirectoryIndex
    from ui.pages.subtitle_gen import _inspect_inputs
    from workers.whisper_gen import WhisperGenWorker

    video, sibling = tmp_path / "film.mp4", tmp_path / "film.2.mp4"
    for path in video, sibling:
        path.write_bytes(b"synthetic")
    neighbour = tmp_path / "film.2.zh.srt"
    neighbour.write_text(CAPTION, encoding="utf8")
    before = neighbour.read_bytes()
    cfg = ToolkitConfig(whisper_overwrite=malformed_output, whisper_sub_formats="srt")
    inventory = DirectoryIndex(cfg, lambda: False)
    assert inventory.sidecars(video) == []
    assert inventory.sidecars(sibling) == [neighbour]
    facts, _ = _inspect_inputs([str(video), str(sibling)], cfg, lambda: False)
    assert facts == {str(video): set(), str(sibling): {"srt"}}

    def generate(_exe, source, **kwargs):
        assert source == str(video)
        name = neighbour.name if malformed_output else "film.srt"
        (Path(kwargs["output_dir"]) / name).write_text(
            CAPTION.replace("已有字幕", "新字幕"), encoding="utf8"
        )
        return {"code": 0}

    monkeypatch.setattr(whisper_tool, "run_one", generate)
    worker = WhisperGenWorker(cfg, [video], tmp_path / "never-invoked", {"--output_dir"})
    worker.run()
    assert worker.stats["skipped"] == 0
    assert worker.stats["fail"] == int(malformed_output)
    assert worker.stats["ok"] == int(not malformed_output)
    assert neighbour.read_bytes() == before
    if malformed_output:
        assert not video.with_suffix(".srt").exists()
    else:
        assert "新字幕" in video.with_suffix(".srt").read_text(encoding="utf8")


@pytest.mark.parametrize("appears_after_import", [False, True])
def test_single_transfer_survives_real_page_filter_and_recheck(
    generation, qtbot, tmp_path, appears_after_import
):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from ui.services import busy

    page, _, commands = generation
    short, long = tmp_path / "film.mp4", tmp_path / "film.2.mp4"
    for video in (short, long):
        video.write_bytes(b"synthetic")
    sibling = tmp_path / "film.2.zh.srt"
    sibling.write_text(CAPTION, encoding="utf8")
    assert page._add_paths([short])["added"] == 1
    assert page.list_files.get_all_paths() == [str(short)] and not commands
    existing = tmp_path / "film.zh.srt"
    if appears_after_import:
        existing.write_text(CAPTION, encoding="utf8")
    QTest.mouseClick(page.btn_start, Qt.LeftButton)
    qtbot.waitUntil(lambda: page.worker is not None and not busy(page), timeout=5000)
    assert sibling.read_text(encoding="utf8") == CAPTION
    if appears_after_import:
        assert not commands and page.worker.stats["skipped"] == 1
        assert existing.read_text(encoding="utf8") == CAPTION
    else:
        assert [Path(cmd[-1]) for cmd in commands] == [short]
        assert page.worker.stats["ok"] == 1 and short.with_suffix(".srt").is_file()
