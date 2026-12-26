"""Config I/O failures must leave original bytes intact."""

import json

import pytest

import config
from config import ToolkitConfig


@pytest.mark.parametrize("raw", [b"{", b"not json", b"[]", b"null", b"\xff\xfe"])
def test_unreadable_config_is_read_only_until_reload(raw):
    path = config.CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    cfg = ToolkitConfig.load()
    assert cfg.load_error
    assert not cfg.censor_sync_nfo and not cfg.censor_sync_jellyfin
    assert not cfg.release_enabled
    with pytest.raises(OSError, match="配置"):
        cfg.save()
    assert path.read_bytes() == raw
    # A repaired file must not be clobbered by the stale fallback instance.
    good = '{"theme":"light"}'
    path.write_text(good, encoding="utf8")
    with pytest.raises(OSError):
        cfg.save()
    assert path.read_text(encoding="utf8") == good
    assert ToolkitConfig.load().theme == "light"


def test_save_checks_disk_again_and_preserves_unknown_settings():
    path = config.CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = {"feature": ["keep", True]}
    path.write_text(json.dumps({"future": extra}), encoding="utf-8-sig")
    cfg = ToolkitConfig.load()
    assert not cfg.load_error
    cfg.theme = "light"
    cfg.save()
    data = json.loads(path.read_text(encoding="utf8"))
    assert data["future"] == extra and data["theme"] == "light"
    assert "load_error" not in data and "load_notes" not in data
    path.write_text("corrupted later", encoding="utf8")
    with pytest.raises(OSError):
        cfg.save()
    assert path.read_text(encoding="utf8") == "corrupted later"
