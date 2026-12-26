"""Settings and individual media pages share defaults, never uncommitted drafts."""

import json

import pytest
from PySide6.QtWidgets import QMessageBox

from config import ToolkitConfig
from ui.pages.settings import SettingsPage
from ui.services import refresh_configuration


@pytest.fixture
def settings(qtbot, monkeypatch):
    monkeypatch.setattr("utils.library_source.describe", lambda *a: "isolated")
    monkeypatch.setattr("utils.tools.resolve_tool", lambda *a, **kw: None)
    monkeypatch.setattr("utils.tools.configure_tools", lambda *a, **kw: None)
    monkeypatch.setattr(QMessageBox, "information", lambda *a: None)
    cfg = ToolkitConfig()
    page = SettingsPage(cfg)
    qtbot.addWidget(page)
    return page


def test_unrelated_save_keeps_tools_selected_on_other_pages(settings, qtbot, tmp_path):
    from ui.pages.lada import LadaPage
    from ui.pages.subtitle_gen import SubtitleGenPage

    for page_class, name in ((SubtitleGenPage, "inference.exe"), (LadaPage, "local-tool.exe")):
        page = page_class(settings.cfg)
        qtbot.addWidget(page)
        page.input_tool.setText(str(tmp_path / name))
        page._save_tool_path()
    settings.spin_min.setValue(37)
    settings._save()
    loaded = ToolkitConfig.load()
    assert (
        loaded.whisper_tool_path
        == settings.input_whisper_tool.text()
        == str(tmp_path / "inference.exe")
    )
    assert (
        loaded.lada_cli_path == settings.input_lada_cli.text() == str(tmp_path / "local-tool.exe")
    )
    assert loaded.min_video_size_mb == 37


def test_appearance_save_does_not_invalidate_active_work(settings, qtbot):
    from ui.pages.automation import AutomationPage
    from automation.plans import config_identity

    other = AutomationPage(settings.cfg)
    qtbot.addWidget(other)
    other._preview_plan = {"id": "test"}
    settings.cfg.jellyfin_user_id = "resolved-viewer"
    before = config_identity(settings.cfg)
    settings.reduce_motion.setChecked(True)
    settings.combo_theme.setCurrentIndex(settings.combo_theme.findData("light"))
    settings._save()
    assert ToolkitConfig.load().jellyfin_user_id == "resolved-viewer"
    assert other._preview_plan == {"id": "test"}
    assert settings.cfg.reduce_motion
    assert config_identity(settings.cfg) == before
    settings.cfg.jellyfin_user_id = "another-viewer"
    assert config_identity(settings.cfg) != before


def test_settings_keep_draft_and_reset_can_clear_saved_path(settings, qtbot):
    settings.input_lada_cli.setText("deliberate local edit")
    settings.cfg.lada_cli_path = "external change"
    settings.show()
    assert settings.input_lada_cli.text() == "deliberate local edit"
    settings._save()
    assert settings.cfg.lada_cli_path == "deliberate local edit"
    settings._reset()
    settings._save()
    assert not settings.cfg.lada_cli_path


def test_min_size_propagates_to_idle_scanner_but_not_a_manual_override(settings, qtbot):
    from ui.pages.subtitle import SubtitlePage

    first, edited = SubtitlePage(settings.cfg), SubtitlePage(settings.cfg)
    qtbot.addWidget(first)
    qtbot.addWidget(edited)
    edited.spin_size.setValue(42)
    settings.spin_min.setValue(37)
    settings._save()
    refresh_configuration(first)
    refresh_configuration(edited)
    assert first.spin_size.value() == 37 and edited.spin_size.value() == 42


def test_refresh_preserves_unsaved_media_page_edits(settings, qtbot):
    from ui.pages.lada import LadaPage
    from ui.pages.repair import RepairPage
    from ui.pages.subtitle_gen import SubtitleGenPage

    subtitle = SubtitleGenPage(settings.cfg)
    lada = LadaPage(settings.cfg)
    repair = RepairPage(settings.cfg)
    for page in (subtitle, lada, repair):
        qtbot.addWidget(page)
    subtitle.input_out.setText("pending output")
    subtitle.combo_model.setEditText("my-model")
    lada.input_tool.setText("pending executable")
    repair.spin_crf.setValue(33)
    repair._scan_results["fixture"] = {"is_compatible": True}
    settings.cfg.whisper_tool_path = "new.exe"
    settings.cfg.lada_cli_path = "updated.exe"
    settings.cfg.transcode_crf = 25
    for page in (subtitle, lada, repair):
        refresh_configuration(page)
    assert subtitle.input_tool.text() == "new.exe"
    assert subtitle.input_out.text() == "pending output"
    assert subtitle.combo_model.currentText() == "my-model"
    assert lada.input_tool.text() == "pending executable"
    assert repair.spin_crf.value() == 33
    assert "fixture" in repair._scan_results


@pytest.mark.parametrize(
    "codec,hw",
    [("h264_vaapi", "vaapi"), ("h264_videotoolbox", "videotoolbox"), ("custom_encoder", "my_hw")],
)
def test_repair_uses_saved_encoder_and_keeps_temporary_override_local(
    settings, qtbot, monkeypatch, tmp_path, codec, hw
):
    from ui.pages.repair import RepairPage

    page = RepairPage(settings.cfg)
    qtbot.addWidget(page)
    settings._fill_codec_combo(codec)
    settings._fill_hw_combo(hw)
    settings._save()
    refresh_configuration(page)
    media = tmp_path / "synthetic.mp4"
    media.touch()
    page._on_files_dropped([str(media)])
    monkeypatch.setattr("ui.pages.repair.start_task", lambda *a, **kw: False)
    page._start_repair()
    assert (page._worker._gpu_codec, page._worker._hw_accel) == (codec, hw)
    page.combo_codec.setCurrentIndex(0)
    page.combo_hw.setCurrentIndex(0)
    page.spin_crf.setValue(18)
    page._start_repair()
    assert page._worker._gpu_codec == "" and page._worker._crf == 18
    assert (settings.cfg.ffmpeg_gpu_codec, settings.cfg.ffmpeg_hardware_accel) == (codec, hw)
    assert settings.cfg.transcode_crf == 23


@pytest.mark.parametrize(
    "key,value",
    [
        ("remote", "  "),
        ("local", "\t"),
        ("remote", 12),
        ("local", True),
        ("remote", ["not", "a", "path"]),
        ("local", {"x": "y"}),
    ],
)
def test_bad_mapping_does_not_replace_saved_values(settings, monkeypatch, key, value):
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    row = {"remote": "/movies", "local": "/local"}
    row[key] = value
    settings.input_mappings.setPlainText(json.dumps([row]))
    settings._save()
    assert errors and not settings.cfg.library_path_mappings


def test_mapping_whitespace_normalized_on_save(settings):
    settings.input_mappings.setPlainText('[{"remote":" /movies  ","local":" /local "}]')
    settings._save()
    assert settings.cfg.library_path_mappings == [{"remote": "/movies", "local": "/local"}]
