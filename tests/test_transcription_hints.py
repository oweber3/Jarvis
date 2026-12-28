"""Local command transcription, independent of the shared dictation decoder."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from jarvis.listening import listener


def config(**settings):
    return SimpleNamespace(wake_word="Astra", windows_app_aliases={"Editor": "private.exe"},
                           windows_workspaces={"Bureau": {}}, **settings)


def test_names_only_normalised_and_bounded(monkeypatch):
    from jarvis.listening.transcription_hints import command_hints

    registry = SimpleNamespace(devices=lambda: [SimpleNamespace(name="Lámpara")])
    monkeypatch.setattr("jarvis.smarthome.service.get_home", lambda: SimpleNamespace(registry=registry))
    cfg = config(whisper_hint_words=["  Astra ", "Straße", "STRASSE", "", "My   Desk"])
    assert command_hints(cfg) == ["Astra", "Straße", "My Desk", "Editor", "Bureau", "Lámpara"]
    cfg.whisper_hint_words = ["x" * 500] + [f"Extra name {i}" for i in range(500)]
    hints = command_hints(cfg)
    assert hints[0] == "Astra"
    assert len(hints) <= 24
    assert len(", ".join(hints)) <= 200


@pytest.mark.parametrize("device", ["cpu", "cuda"])
@pytest.mark.parametrize("enabled", [False, True])
def test_command_decode(device, enabled, monkeypatch):
    cfg = config(whisper_hints_enabled=enabled, whisper_hint_words=["Extra"], whisper_language="")
    voice = listener.VoiceListener.__new__(listener.VoiceListener)
    voice.cfg = cfg
    voice._whisper_backend = "faster-whisper"
    voice._whisper_device = device
    voice.transcribe_lock = MagicMock()
    voice.model = MagicMock()
    voice.model.transcribe.return_value = ([], SimpleNamespace(language="fr"))
    logs = []
    monkeypatch.setattr(listener, "debug_log", lambda message, *args: logs.append(message))
    assert voice._transcribe_audio(None) == ("", "fr", ())
    options = voice.model.transcribe.call_args.kwargs
    short = enabled or device == "cpu"
    expected = dict(language=None, vad_filter=False, condition_on_previous_text=not short,
                    without_timestamps=short)
    if enabled:
        expected.update(beam_size=5, hotwords="Astra, Extra, Editor, Bureau")
    assert options == expected
    assert not any("Astra" in message or "Extra" in message for message in logs)


@pytest.mark.parametrize("backend", ["mlx", "faster-whisper"])
def test_fixed_language_without_hotwords(backend, monkeypatch):
    voice = listener.VoiceListener.__new__(listener.VoiceListener)
    voice.cfg = config(whisper_language="es", whisper_hints_enabled=backend == "mlx")
    voice._whisper_backend = backend
    voice._mlx_model_repo = "local"
    voice.transcribe_lock = MagicMock()
    voice.model = MagicMock()
    voice.model.supported_languages = ["es"]
    monkeypatch.setattr(listener, "mlx_whisper", voice.model, raising=False)
    voice.model.transcribe.return_value = ({"language": "es", "text": ""} if backend == "mlx"
                                           else ([], SimpleNamespace(language="es")))
    assert voice._transcribe_audio(None)[1] == "es"
    options = voice.model.transcribe.call_args.kwargs
    assert options["language"] == "es"
    assert "hotwords" not in options


def test_advanced_speech_settings():
    from desktop_app.settings_window import _build_field_metadata

    fields = {field.key: field for field in _build_field_metadata()}
    assert "large-v3-turbo" in dict(fields["whisper_model"].choices)
    for key, kind in (("whisper_language", "str"), ("whisper_hints_enabled", "bool"),
                      ("whisper_hint_words", "list")):
        assert fields[key].advanced and fields[key].field_type == kind


def test_complete_turbo_cache_needs_no_network(tmp_path, monkeypatch):
    def cached_files(*, local_files_only=False, allow_patterns, **kwargs):
        assert local_files_only
        for name in allow_patterns:
            (tmp_path / name).touch()
        return str(tmp_path)

    monkeypatch.setattr("huggingface_hub.snapshot_download", cached_files)
    assert listener._faster_whisper_source("large-v3-turbo") == str(tmp_path)


def test_hinted_errors_do_not_expose_words(monkeypatch, capsys):
    voice = listener.VoiceListener.__new__(listener.VoiceListener)
    voice.cfg = config(whisper_hints_enabled=True)
    voice._whisper_backend = "faster-whisper"
    voice.on_low_confidence = None
    voice.transcribe_lock = MagicMock()
    voice.model = MagicMock()
    logs = []
    monkeypatch.setattr(listener, "debug_log", lambda message, *args: logs.append(message))
    voice.model.transcribe.return_value = ([
        SimpleNamespace(text="Astra", no_speech_prob=0.99),
        SimpleNamespace(text="Astra", avg_logprob=-0.8),
    ], None)
    assert voice._transcribe_audio(None)[0] == ""
    voice.model.transcribe.side_effect = RuntimeError("Astra")
    assert voice._transcribe_audio(None)[0] == ""
    assert "Astra" not in capsys.readouterr().out
    assert not any("Astra" in message for message in logs)
