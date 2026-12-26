"""Tests with fake executables. Nothing probes the host or a media library."""

from pathlib import Path
import runpy
import subprocess
import sys

import pytest


def test_silent_launcher_uses_error_reporting_wrapper():
    root = Path(__file__).parents[1]
    script = (root / "start-silent.vbs").read_text(encoding="ascii")
    assert r"\main.pyw" in script
    setup = (root / "start.bat").read_text(encoding="ascii")
    assert "pythonw.exe" in setup and "main.pyw" in setup
    assert setup.index("goto :check") < setup.index("-m venv")
    assert "numpy" in setup and "QtWidgets" in setup


def test_pythonw_wrapper_preserves_nonzero_exit(monkeypatch):
    from types import ModuleType

    module = runpy.run_path(str(Path(__file__).parents[1] / "main.pyw"))
    monkeypatch.setitem(sys.modules, "PySide6", ModuleType("PySide6"))

    def fail(*_args, **_kwargs):
        raise SystemExit(7)

    monkeypatch.setattr(runpy, "run_path", fail)
    assert module["main"]() == 7


def test_background_tool_calls_hide_windows_and_reject_failed_version(monkeypatch, tmp_path):
    from censor.sampling import _ffmpeg_version
    from utils import tools
    from utils.proc import creation_flags
    from utils.replacement import transcode_container

    options = []

    def run(command, **kwargs):
        options.append(kwargs)
        if "-version" in command:
            return subprocess.CompletedProcess(command, 1, stdout=b"ffmpeg version 7.4")
        return subprocess.CompletedProcess(command, 1, stderr="expected failure")

    _ffmpeg_version.cache_clear()
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(tools, "resolve_tool", lambda _: "dummy")
    version = _ffmpeg_version("dummy")
    _ffmpeg_version.cache_clear()
    with pytest.raises(ValueError, match="expected failure"):
        transcode_container(tmp_path / "video.mkv", ".mp4", log=lambda *_: None)
    assert len(options) == 2
    for entry in options:
        assert entry["creationflags"] == creation_flags()
        assert entry["stdin"] == subprocess.DEVNULL
    assert version == (0, 0)


def test_explicit_and_bundled_tool_locations_do_not_scan_path(monkeypatch, tmp_path):
    from utils import tools

    monkeypatch.setattr(tools.shutil, "which", lambda name: pytest.fail("unexpected PATH search"))
    monkeypatch.setattr(tools, "program_dirs", lambda: [tmp_path])
    exe = tmp_path / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    exe.touch()
    exe.chmod(0o755)
    assert tools.find_binary("ffmpeg", [exe]) == str(exe)
    assert tools.find_binary("ffmpeg") == str(exe)


@pytest.mark.parametrize("kind", ["whisper", "lada"])
def test_discovery_respects_cancel_and_explicit_tool_before_enumerating_drives(
    monkeypatch, tmp_path, kind
):
    from utils import lada_tool, tool_search, whisper_tool

    monkeypatch.setattr(tool_search, "drives", lambda: pytest.fail("unexpected drive scan"))
    find = whisper_tool.find_infer_exe if kind == "whisper" else lada_tool.find_lada_cli
    path = tmp_path / "explicit.exe"
    path.touch()
    assert find(str(path)) == path
    assert find("", should_stop=lambda: True) is None


def test_failed_program_and_compiled_names_do_not_establish_hardware_readiness(monkeypatch):
    from utils import tools

    def fake(cmd, **kwargs):
        # An unrelated executable could exit with 0 and print plausible names.
        return subprocess.CompletedProcess(cmd, 0, stdout=b" V..... h264_nvenc\nlibx264\ncuda\n")

    monkeypatch.setattr(subprocess, "run", fake)
    assert not tools.probe_encoder("bogus", "libx264", use_cache=False)
    assert not tools.probe_hwaccel("bogus", "cuda", use_cache=False)
    report = tools.probe_hardware("bogus")
    assert report["encoders"] == []
    assert not report["recommended_encoder"]
    assert report["error"]


def test_hardware_detection_checks_cancellation_between_commands(monkeypatch):
    from utils import tools

    calls = []
    monkeypatch.setattr(tools, "probe_encoder", lambda *a, **kw: calls.append(a) or False)
    monkeypatch.setattr(tools, "probe_hwaccel", lambda *a, **kw: pytest.fail("continued probing"))
    report = tools.probe_hardware("fake", should_stop=lambda: bool(calls))
    assert len(calls) == 1 and report["cancelled"]


def test_best_encoder_stops_at_first_confirmed_choice(monkeypatch):
    from utils import tools

    calls = []
    monkeypatch.setattr(tools, "probe_encoder", lambda _tool, name, **kw: calls.append(name) or True)
    assert tools.best_encoder("fake") == tools.ENCODER_CANDIDATES[0]
    assert calls == [tools.ENCODER_CANDIDATES[0]]
