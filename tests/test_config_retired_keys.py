"""Keys a previous release wrote to config.json that mean nothing now."""
import json

import pytest

from jarvis.config import get_default_config, load_settings, read_config_file


@pytest.mark.unit
@pytest.mark.parametrize("value", [True, False, "nonsense"])
def test_a_wake_screen_effect_switch_loads_quietly_and_other_keys_stay(tmp_path, monkeypatch, capsys, value):
    others = {"_config_version": 7, "orb_colour": "violet", "web_chat_port": 9888, "future": {"x": True}}
    path = tmp_path / "config.json"
    path.write_text(json.dumps({**others, "wake_overlay_enabled": value}), encoding="utf-8")
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))

    cfg = load_settings()

    assert cfg.web_chat_port == 9888
    assert read_config_file() == others
    assert "wake_overlay_enabled" not in get_default_config()
    assert "wake_overlay" not in "".join(capsys.readouterr())
