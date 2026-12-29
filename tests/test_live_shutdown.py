"""Shutdown, restart and installed speech paths, without a real device or desktop."""
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jarvis import daemon
from jarvis.listening import listener, rolling, speech_detector
from jarvis.tools import confirmation
from tests.audio_harness.listener_harness import ListenerHarness

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("missing", ["desktop_app.autopilot_status", "silero_vad.onnx"])
def test_bundle_check_rejects_missing_live_dependencies(missing, tmp_path, monkeypatch):
    from desktop_app import bundle_check
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    (tmp_path / "bundle-check.json").write_text('{"modules":[],"resources":{}}')
    bindings = "mediapipe.tasks.python.core.mediapipe_c_bindings"
    monkeypatch.setitem(sys.modules, bindings, SimpleNamespace(load_raw_library=lambda: None))

    def require(name):
        if name == missing:
            raise ImportError(name)

    monkeypatch.setattr(bundle_check, "importlib", SimpleNamespace(import_module=require))
    with pytest.raises((ImportError, FileNotFoundError), match=missing):
        bundle_check._check_runtime()


def test_stopping_during_whisper_load_never_opens_capture_or_unhooks_a_successor(monkeypatch):
    from jarvis.config import load_settings
    mock_config = SimpleNamespace(**vars(load_settings()))
    started, release = threading.Event(), threading.Event()
    attempted, delivered = [], []

    class Model:
        def __init__(self, *args, **kwargs):
            started.set()
            release.wait(3)

        def transcribe(self, *args, **kwargs):
            return (), None

    mock_config.whisper_device = "cpu"
    mock_config.whisper_model = "base.en"
    mock_config.wake_sound_enabled = False
    device = {"name": "simulated", "max_input_channels": 2}
    monkeypatch.setattr(listener, "sd", SimpleNamespace(query_devices=lambda *args: device if args else [device],
                                                       default=SimpleNamespace(device=[0, 0])))
    monkeypatch.setattr(listener, "open_input_stream", lambda *a, **kw: (Mock(), 48000, 2))
    monkeypatch.setattr(listener, "_faster_whisper_model_class", lambda: Model)
    monkeypatch.setattr(listener, "create_intent_judge", lambda *_: None)
    monkeypatch.setattr(confirmation, "_result_handlers", {})
    old = listener.VoiceListener(None, mock_config, None, None)
    old._start_llm_warmup = lambda: []
    old._start_speech_detector = lambda: None

    def capture(*args):
        attempted.append(True)
        raise OSError("simulated")

    old._start_capture = capture
    old.start()
    try:
        assert started.wait(2)
        old.stop()
        confirmation.set_result_handler(lambda text, *args: delivered.append(text))
    finally:
        release.set()
        old.join(2)
    confirmation.deliver_result("finished", True)
    assert not old.is_alive()
    assert (attempted, delivered) == ([], ["finished"])


def test_daemon_never_starts_a_second_listener_while_one_is_exiting():
    release = threading.Event()
    old = threading.Thread(target=lambda: release.wait(3))
    new = threading.Thread(target=lambda: None)
    try:
        daemon._start_listener_then_tts(old, None, .1, .1)
        with pytest.raises(RuntimeError, match="listener"):
            daemon._start_listener_then_tts(new, None, .1, .1)
        assert new.ident is None
    finally:
        release.set()
        old.join(1)
    daemon._start_listener_then_tts(new, None, .1, .1)
    new.join(1)


def test_rapid_level_changes_cannot_start_simultaneous_rolling_loads(monkeypatch):
    started, release = threading.Event(), threading.Event()

    def load(*args, **kwargs):
        started.set()
        release.wait(2)

    monkeypatch.setattr(listener, "_faster_whisper_model_class", lambda: load)
    monkeypatch.setattr(listener, "_faster_whisper_source", lambda *a, **k: "offline")
    with ListenerHarness({"whisper_model": "base.en"}) as h:
        first = rolling.Decoder().start(h.listener, ())
        try:
            assert started.wait(1)
            assert rolling.Decoder().start(h.listener, ()) is None
        finally:
            release.set()
            first.result(timeout=1)
            h.listener.stop()


@pytest.mark.parametrize("worker", ["decoder", "loader", "detector"])
def test_native_workers_finish_with_listener_even_after_decoder_is_detached(worker, monkeypatch):
    started, release = threading.Event(), threading.Event()
    workers = []

    def load(*args, **kwargs):
        workers.append(threading.current_thread())
        started.set()
        release.wait(2)
        return None

    with ListenerHarness({"speech_detector": "auto", "whisper_model": "base.en"}) as h:
        voice = h.listener
        voice._vad = Mock()
        detector = None
        if worker == "decoder":
            monkeypatch.setattr(listener, "_faster_whisper_model_class", lambda: load)
            monkeypatch.setattr(listener, "_faster_whisper_source", lambda *a, **k: "offline")
            rolling.Decoder().start(voice, ())
        elif worker == "loader":
            monkeypatch.setattr(speech_detector, "bundled_detector", load)
            voice._start_speech_detector()
        else:
            before = set(threading.enumerate())
            detector = voice._silero = speech_detector.Silero(Mock())
            workers = [t for t in threading.enumerate() if t not in before and t.name == "silero-vad"]
            started.set()
        assert started.wait(1)
        timer = threading.Timer(.05, release.set)
        timer.start()
        try:
            voice.stop()
            assert workers and not any(t.is_alive() for t in workers)
        finally:
            release.set()
            timer.join()
            if detector:
                detector._stop()
            for thread in workers:
                thread.join(1)
