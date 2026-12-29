import json

from jarvis import config


def test_invalid_numbers_use_defaults_and_warn_without_the_value(tmp_path, monkeypatch, capsys):
    path = tmp_path / "config.json"
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
    defaults = config.get_default_config()
    numbers = [k for k, v in defaults.items() if type(v) in (int, float)] + ["tts_piper_speaker"]
    path.write_text(json.dumps({"_config_version": 7, **dict.fromkeys(numbers, "5m")}))
    settings = config.load_settings()
    warnings = capsys.readouterr().out
    assert "5m" not in warnings
    for key in numbers:
        assert getattr(settings, key) == defaults[key], key
        assert key in warnings, key
