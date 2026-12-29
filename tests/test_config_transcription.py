"""Transcription hints and spoken language: off by default, safe with odd values."""
import json

import pytest

from jarvis.config import get_default_config, load_settings

KEYS = ("whisper_hints_enabled", "whisper_hint_words", "whisper_language")


def load(tmp_path, monkeypatch, values):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(values), encoding="utf-8")
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
    return load_settings()


@pytest.mark.parametrize("values, expected", [
    ({}, "auto"), ({"speech_detector": "webrtc"}, "webrtc"), ({"speech_detector": " SILERO "}, "silero"),
    ({"speech_detector": "unknown"}, "auto"), ({"speech_detector": None}, "auto"),
])
def test_auto_detection_respects_explicit_choices(tmp_path, monkeypatch, values, expected):
    assert load(tmp_path, monkeypatch, values).speech_detector == expected


@pytest.mark.unit
def test_defaults_leave_every_option_off(tmp_path, monkeypatch):
    cfg, defaults = load(tmp_path, monkeypatch, {}), get_default_config()
    for key in KEYS:
        assert getattr(cfg, key) == defaults[key]
        assert not defaults[key]


@pytest.mark.unit
def test_values_are_read_and_tidied(tmp_path, monkeypatch):
    cfg = load(tmp_path, monkeypatch, {
        "whisper_hints_enabled": True, "whisper_hint_words": [" MATLAB ", "", "PowerToys"],
        "whisper_language": " EN "})
    assert cfg.whisper_hints_enabled is True
    assert cfg.whisper_hint_words == ["MATLAB", "PowerToys"]
    assert cfg.whisper_language == "en"


@pytest.mark.unit
def test_wrong_types_fall_back_to_off(tmp_path, monkeypatch):
    cfg = load(tmp_path, monkeypatch, {
        "whisper_hint_words": 5, "whisper_language": None})
    assert cfg.whisper_hint_words == []
    assert cfg.whisper_language == ""
