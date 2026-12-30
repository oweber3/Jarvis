"""The head start: sound heard before the listener exists reaches it, in order and only once.

A fake sounddevice stands in for the microphone. See ``listening/listening.spec.md``, Head start.
"""
import queue
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from jarvis import head_start
from jarvis.config import update_config_values
from jarvis.listening import listener as listener_module, whisper_setup
from jarvis.listening.listener import VoiceListener
from jarvis.utils import audio_capture, audio_lock


class Stream:
    def __init__(self, sd, callback, **kwargs):
        self.sd, self.callback, self.kwargs = sd, callback, kwargs
        self.open = False

    def start(self):
        self.sd.gate.wait(10)
        self.sd.made.append(self)
        if self.sd.start_error:
            raise self.sd.start_error
        self.open = True
        self.sd.started.append(self)

    def abort(self): pass

    def close(self):
        self.open = False
        self.closed = True

    def hear(self, value):
        """One block of sound in which every sample is ``value``."""
        block = np.full((self.kwargs["blocksize"], self.kwargs["channels"]), value, dtype=np.float32)
        self.callback(block.tobytes(), len(block), None, None)
        for thread in threading.enumerate():
            if thread.name == "early-microphone":
                thread.join(5)  # it says that Jarvis hears; let it finish inside the test


@pytest.fixture
def sd(monkeypatch):
    fake = SimpleNamespace(started=[], made=[], gate=threading.Event(), error=None, start_error=None)
    fake.gate.set()

    def open_stream(callback=None, **kwargs):
        if fake.error:
            raise fake.error
        return Stream(fake, callback, **kwargs)

    fake.RawInputStream = open_stream
    fake.query_devices = lambda *a, **k: [{"name": "Desk mic", "max_input_channels": 1, "hostapi": 0}]
    monkeypatch.setattr(audio_capture, "import_sounddevice", lambda: fake)
    monkeypatch.setattr(whisper_setup, "local_whisper_files", lambda _name: None)
    monkeypatch.setattr(head_start, "_started", None)
    monkeypatch.setattr(audio_lock, "_open_streams", {})
    monkeypatch.setattr(head_start.sys, "platform", "win32")
    yield fake
    for stream in fake.started:  # lets the thread that waits for the first sound end with the test
        stream.hear(0.0)


def levels(blocks):
    return [round(float(np.asarray(b).flat[0]), 3) for b in blocks]


def begun(sd):
    head_start.begin()
    early = head_start.claim()
    return early, early.take_microphone()


def test_sound_from_before_the_hand_over_arrives_first_and_once(sd):
    _, microphone = begun(sd)
    for level in (0.1, 0.2, 0.3):
        sd.started[0].hear(level)
    got = []
    assert microphone.hand_over(lambda data, *_: got.append(data)) == 3
    sd.started[0].hear(0.4)
    assert levels(got) == [0.1, 0.2, 0.3, 0.4]


def test_sound_captured_during_the_hand_over_stays_in_order(sd):
    _, microphone = begun(sd)
    for level in (0.1, 0.2):
        sd.started[0].hear(level)
    got, late = [], []

    def sink(data, *_):
        if not late:  # the audio thread delivers a block while the kept ones are still being passed on
            late.append(threading.Thread(target=sd.started[0].hear, args=(0.3,)))
            late[0].start()
            time.sleep(0.05)
        got.append(data)

    microphone.hand_over(sink)
    late[0].join(5)
    assert levels(got) == [0.1, 0.2, 0.3]


def test_only_recent_sound_is_kept(sd):
    _, microphone = begun(sd)
    limit = int(head_start.KEEP_SEC * 1000 / microphone.frame_ms)
    for index in range(limit + 10):
        sd.started[0].hear(index / 1000)
    assert microphone.waiting_blocks == limit
    got = []
    microphone.hand_over(lambda data, *_: got.append(data))
    assert levels(got)[0] == 0.01


def test_the_chosen_microphone_and_rate_are_used(sd):
    update_config_values({"voice_device": "Desk mic", "vad_frame_ms": 30})
    _, microphone = begun(sd)
    assert sd.started[0].kwargs["device"] == 0
    assert sd.started[0].kwargs["blocksize"] == microphone.rate * 30 // 1000


def test_a_microphone_that_cannot_open_is_left_to_the_listener(sd):
    sd.error = OSError("in use")
    early, microphone = begun(sd)
    assert microphone is None and not early.microphone_blocked


def test_a_blocked_microphone_is_reported_and_never_kept_open_later(sd, monkeypatch):
    monkeypatch.setattr(head_start, "OPEN_TIMEOUT_SEC", 0.05)
    sd.gate.clear()
    early, microphone = begun(sd)
    assert microphone is None and early.microphone_blocked
    sd.gate.set()
    early.open_thread.join(5)
    assert not sd.started[0].open


def test_a_microphone_that_opens_but_cannot_start_is_let_go(sd):
    sd.start_error = OSError("in use")
    _, microphone = begun(sd)
    assert microphone is None and sd.made[0].closed
    assert audio_lock.open_stream_count() == 0


def test_the_audio_devices_are_never_refreshed_under_an_early_microphone(sd):
    _, microphone = begun(sd)
    sd._terminate = lambda: pytest.fail("PortAudio was restarted with the microphone open")
    assert audio_lock.refresh_audio_devices(sd) is False
    microphone.close()
    assert audio_lock.open_stream_count() == 0


def test_the_audio_devices_are_never_refreshed_while_windows_blocks_the_open(sd, monkeypatch):
    monkeypatch.setattr(head_start, "OPEN_TIMEOUT_SEC", 0.05)
    sd.gate.clear()
    early, _ = begun(sd)
    sd._terminate = lambda: pytest.fail("PortAudio was restarted during an open")
    assert audio_lock.refresh_audio_devices(sd) is False
    sd.gate.set()
    early.open_thread.join(5)
    assert audio_lock.open_stream_count() == 0


def test_a_microphone_already_closed_is_not_said_to_hear(sd, capsys):
    _, microphone = begun(sd)
    microphone.close()
    sd.started[0].hear(0.1)
    assert "listener_hearing" not in capsys.readouterr().out


def test_a_head_start_nobody_uses_lets_go_of_the_microphone(sd):
    head_start.begin()
    assert sd.started[0].open
    head_start.claim().close()
    assert not sd.started[0].open


def test_others_can_tell_whether_a_microphone_is_waiting(sd):
    assert not head_start.microphone_open()
    head_start.begin()
    assert head_start.microphone_open()
    head_start.claim()
    assert not head_start.microphone_open()


def test_one_head_start_per_process(sd):
    head_start.begin()
    head_start.begin()
    assert len(sd.started) == 1
    assert head_start.claim() is not None
    assert head_start.claim() is None
    head_start.begin()  # a daemon started again in the same process
    assert head_start.claim() is None and len(sd.started) == 1


def test_other_platforms_start_the_ordinary_way(sd, monkeypatch):
    monkeypatch.setattr(head_start.sys, "platform", "linux")
    head_start.begin()
    assert head_start.claim() is None and sd.started == []


def test_hearing_is_said_only_once_sound_arrives(sd, monkeypatch, capsys):
    monkeypatch.setenv("JARVIS_STDIN_IPC", "1")
    head_start.begin()
    assert "listener_hearing" not in capsys.readouterr().out
    sd.started[0].hear(0.1)
    head_start.claim().open_thread.join(5)
    assert "__DESKTOP_EVENT__:listener_hearing" in capsys.readouterr().out


class TestSpeechModel:
    @pytest.fixture
    def models(self, sd, monkeypatch):
        import faster_whisper
        made = []

        class Model:
            def __init__(self, source, **settings):
                made.append((source, settings))
                self.model = SimpleNamespace(device="cpu")

        monkeypatch.setattr(faster_whisper, "WhisperModel", Model)
        monkeypatch.setattr(whisper_setup, "warm_up", lambda model, cpu_mode: setattr(model, "warm", True))
        monkeypatch.setattr(whisper_setup, "_probe_windows_cuda_libraries", lambda device: (device, []))
        monkeypatch.setattr(whisper_setup, "local_whisper_files", lambda name: f"/models/{name}")
        update_config_values({"whisper_model": "tiny", "whisper_device": "cpu", "whisper_compute_type": "int8"})
        return made

    def test_the_configured_model_is_ready_and_warm(self, models):
        head_start.begin()
        loaded = head_start.claim().take_whisper("tiny", "cpu", "int8")
        assert loaded.model.warm and models[0][0] == "/models/tiny"

    def test_a_model_the_listener_did_not_ask_for_is_not_used(self, models):
        head_start.begin()
        assert head_start.claim().take_whisper("small", "cpu", "int8") is None

    def test_an_incomplete_copy_is_left_to_the_listener(self, models, monkeypatch):
        monkeypatch.setattr(whisper_setup, "local_whisper_files", lambda _name: None)
        head_start.begin()
        assert head_start.claim().take_whisper("tiny", "cpu", "int8") is None
        assert models == []


def test_a_partly_downloaded_model_does_not_count_as_a_local_copy(tmp_path, monkeypatch):
    import faster_whisper.utils
    asked = []
    monkeypatch.setattr(faster_whisper.utils, "download_model",
                        lambda name, **options: asked.append(options) or str(tmp_path))
    (tmp_path / "config.json").touch()
    assert whisper_setup.local_whisper_files("small.en") is None
    for name in ("model.bin", "tokenizer.json"):
        (tmp_path / name).touch()
    assert whisper_setup.local_whisper_files("small.en") == str(tmp_path)
    assert all(options["local_files_only"] for options in asked)


class TestListener:
    @pytest.fixture
    def listener(self, sd, monkeypatch, mock_config):
        monkeypatch.setattr(listener_module, "sd", sd)
        listener = VoiceListener(None, mock_config, None, None)
        listener._configure_audio(20)
        return listener

    def test_a_request_spoken_while_loading_is_all_there(self, sd, listener):
        _, listener._early_microphone = begun(sd)
        spoken = [index / 1000 for index in range(1, 301)]  # six seconds
        for level in spoken:
            sd.started[0].hear(level)
        assert listener._take_early_microphone() == 1
        heard = []
        while True:
            try:
                heard.append(listener._audio_q.get_nowait().samples)
            except queue.Empty:
                break
        assert levels(heard) == spoken
        assert listener._capture_stream is sd.started[0]

    def test_ending_before_the_take_over_closes_the_microphone(self, sd, listener):
        early, listener._early_microphone = begun(sd)
        listener._head_start = early
        listener._release_head_start()
        assert not sd.started[0].open


class TestModelServer:
    @pytest.fixture
    def listener(self, mock_config):
        listener = VoiceListener(None, mock_config, None, None)
        listener.cfg.llm_provider = "ollama"
        return listener

    def test_warm_up_waits_for_an_ollama_that_is_still_starting(self, listener, monkeypatch):
        import socket
        answers = [OSError(), OSError(), SimpleNamespace(close=lambda: None)]
        asked = []

        def connect(address, timeout):
            asked.append(address)
            answer = answers.pop(0)
            if isinstance(answer, OSError):
                raise answer
            return answer

        monkeypatch.setattr(socket, "create_connection", connect)
        monkeypatch.setattr(listener_module.time, "sleep", lambda _s: None)
        listener.cfg.llm_base_url = "http://127.0.0.1:11434"
        listener._await_model_server()
        assert asked == [("127.0.0.1", 11434)] * 3

    def test_a_server_that_never_answers_does_not_hold_the_warm_up_for_good(self, listener, monkeypatch):
        import socket
        monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(OSError()))
        monkeypatch.setattr(listener, "_MODEL_SERVER_WAIT_SEC", 0.0)
        listener.cfg.llm_base_url = "http://127.0.0.1:11434"
        listener._await_model_server()

    def test_other_providers_are_not_waited_for(self, listener, monkeypatch):
        import socket
        monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("asked"))
        listener.cfg.llm_provider = "openai_compatible"
        listener._await_model_server()
