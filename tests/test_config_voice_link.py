"""Voice link settings: off by default, a port of its own, and a field in Settings for each."""
import json

import pytest

from jarvis.config import get_default_config, load_settings


def load(tmp_path, monkeypatch, values=None):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(values or {}))
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
    return load_settings()


KEYS = [k for k in get_default_config() if k.startswith("voice_link_")]


@pytest.mark.unit
class TestVoiceLinkSettings:
    def test_defaults_load_unchanged_and_it_is_off(self, tmp_path, monkeypatch):
        cfg, defaults = load(tmp_path, monkeypatch), get_default_config()
        assert KEYS and all(getattr(cfg, key) == defaults[key] for key in KEYS)
        assert cfg.voice_link_enabled is False

    def test_only_a_real_true_turns_it_on(self, tmp_path, monkeypatch):
        assert load(tmp_path, monkeypatch, {"voice_link_enabled": True}).voice_link_enabled is True
        assert load(tmp_path, monkeypatch, {"voice_link_enabled": "yes"}).voice_link_enabled is False

    def test_its_port_is_not_one_another_server_uses(self):
        defaults = get_default_config()
        assert defaults["voice_link_port"] not in (8765, defaults["remote_access_port"], defaults["web_chat_port"])

    @pytest.mark.parametrize("bad", [0, 80, 70000, "8771", None, True])
    def test_an_unusable_port_falls_back(self, tmp_path, monkeypatch, bad):
        assert load(tmp_path, monkeypatch, {"voice_link_port": bad}).voice_link_port == \
            get_default_config()["voice_link_port"]

    def test_every_key_has_a_settings_field(self):
        from desktop_app.settings_window import FIELD_METADATA
        assert set(KEYS) <= {field.key for field in FIELD_METADATA}

    def test_the_three_candidate_voices_can_be_chosen(self):
        from jarvis.voice_link.voices import is_voice, voice_choices
        ids = [voice for voice, _label in voice_choices()]
        assert ids[0] == "" and all(is_voice(voice) for voice in ids[1:])
        assert {"kokoro:af_heart", "kokoro:bm_george", "piper:en_GB-alan-medium"} <= set(ids)
