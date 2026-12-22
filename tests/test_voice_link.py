"""The voice link: Home Assistant's way to use Jarvis as ears, brain and voice (``voice_link/voice_link.spec.md``).

Real sockets, the real daemon text path and the real reply policy; the speech model, the reply model and the
voices are stand-ins, so nothing touches a microphone, a speaker or a model."""
import http.client
import io
import json
import threading
import time
import wave
from types import SimpleNamespace

import numpy as np
import pytest

from jarvis import daemon
from jarvis.config import get_default_config
from jarvis.memory.conversation import DialogueMemory
from jarvis.tools.request_policy import SATELLITE_POLICY, current_policy
from jarvis.voice_link import runtime, voices
from jarvis.voice_link.backend import DaemonBackend
from jarvis.voice_link.server import MAX_TEXT_CHARS, LinkSettings, VoiceLinkServer
from jarvis.voice_link.store import link_store

SECOND = b"\x10\x00" * 16000


class PcVoice:
    """The PC's live voice engine. The link must never use it: it plays aloud, and may be a cloud voice."""

    def __init__(self):
        self.used = []

    def render(self, text):
        self.used.append(text)
        return np.ones(10, dtype=np.int16), 22050

    speak = render


class FakeLinkVoice:
    def __init__(self):
        self.asked = []

    def render(self, text, voice=""):
        self.asked.append((text, voice))
        return b"\x01\x00" * 2205, 22050

    def warm(self):
        pass

    def current(self):
        return "piper:en_GB-alan-medium"


@pytest.fixture
def booted(monkeypatch):
    """The daemon's globals, with a reply engine that records turns the way the real one does."""
    state = SimpleNamespace(memory=DialogueMemory(), pc=PcVoice(), release=threading.Event(), seen=[], reply="Hello.",
                            engine_started=threading.Event())
    state.release.set()
    monkeypatch.setattr(daemon, "_global_dialogue_memory", state.memory)
    monkeypatch.setattr(daemon, "_global_cfg", SimpleNamespace(dictation_enabled=True, dialogue_memory_timeout=300))
    monkeypatch.setattr(daemon, "_global_db", object())
    monkeypatch.setattr(daemon, "_global_stop_requested", False)
    monkeypatch.setattr(daemon, "_global_tts_engine", state.pc)

    def engine(db, cfg, tts, text, dialogue_memory, language=None, quiet=False, origin=None, **_):
        from jarvis.reply.cancellation import check_cancelled
        from jarvis.tools.request_scope import request_scope
        with request_scope(origin):
            state.seen.append(SimpleNamespace(tts=tts, quiet=quiet, origin=origin, policy=current_policy(), text=text,
                                              history=[m["content"] for m in dialogue_memory.get_recent_messages()]))
        state.engine_started.set()
        while not state.release.wait(0.02):
            check_cancelled()
        dialogue_memory.add_message("user", text)
        if state.reply:
            dialogue_memory.add_message("assistant", state.reply)
        return state.reply

    monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", engine)
    yield state
    state.release.set()


@pytest.fixture
def link(booted, tmp_path):
    voice = FakeLinkVoice()
    backend = DaemonBackend(voice=voice, busy_wait_sec=0.4, reply_timeout_sec=3.0)
    backend.voice_reason = lambda: None
    backend.transcribe = lambda samples: "turn the lamp on"
    store = link_store(tmp_path)
    server = VoiceLinkServer(store, backend, LinkSettings(host="127.0.0.1", port=0))
    server.start()
    ns = SimpleNamespace(server=server, store=store, backend=backend, voice=voice, port=server.port)
    status, paired = call(ns, "POST", "/api/pair", {"code": store.start_pairing(), "name": "Home Assistant"})
    assert status == 200
    ns.token = paired["token"]
    yield ns
    server.stop()


def call(link, method, path, body=None, raw=None, token="own", headers=None, timeout=10):
    conn = http.client.HTTPConnection("127.0.0.1", link.port, timeout=timeout)
    sent = {"Content-Type": "application/octet-stream" if raw is not None else "application/json", **(headers or {})}
    token = getattr(link, "token", None) if token == "own" else token
    if token:
        sent["Authorization"] = f"Bearer {token}"
    conn.request(method, path, body=raw if raw is not None else (json.dumps(body) if body is not None else None),
                 headers=sent)
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response.status, (json.loads(data) if response.getheader("Content-Type") == "application/json" else data)


def pair_another(link):
    return call(link, "POST", "/api/pair", {"code": link.store.start_pairing(), "name": "Other"})[1]["token"]


@pytest.mark.unit
class TestOnlyPairedPrivateClients:
    @pytest.mark.parametrize("method,path", [("GET", "/api/status"), ("POST", "/api/converse"),
                                             ("POST", "/api/speak"), ("POST", "/api/unpair")])
    def test_every_route_needs_the_token(self, link, method, path):
        for token in (None, "wrong"):
            assert call(link, method, path, {} if method == "POST" else None, token=token)[0] == 401

    def test_audio_needs_the_token(self, link):
        assert call(link, "POST", "/api/transcribe", raw=SECOND, token=None)[0] == 401

    def test_a_client_outside_private_networks_is_refused(self, booted, tmp_path):
        server = VoiceLinkServer(link_store(tmp_path), DaemonBackend(voice=FakeLinkVoice()),
                                 LinkSettings(host="127.0.0.1", port=0), client_filter=lambda _ip: False)
        server.start()
        try:
            assert call(SimpleNamespace(port=server.port), "GET", "/api/status")[0] == 403
        finally:
            server.stop()

    def test_a_request_for_another_host_name_is_refused(self, link):
        assert call(link, "GET", "/api/status", headers={"Host": "evil.example"})[0] == 403

    def test_a_removed_device_is_refused_at_once(self, link):
        link.store.revoke(link.store.devices()[0].id)
        assert call(link, "GET", "/api/status")[0] == 401

    def test_unpairing_ends_the_token(self, link):
        assert call(link, "POST", "/api/unpair", {})[0] == 200
        assert call(link, "GET", "/api/status")[0] == 401

    def test_the_token_is_stored_only_as_a_hash(self, link, tmp_path):
        assert all(link.token not in p.read_text() for p in tmp_path.iterdir() if p.is_file())

    def test_a_phones_token_does_not_work_here_nor_this_one_on_the_phone_server(self, link, tmp_path):
        from jarvis.remote.pairing import DeviceStore
        phones = DeviceStore(tmp_path)
        phone = phones.complete_pairing(phones.start_pairing(), "Phone")
        assert call(link, "GET", "/api/status", token=phone.token)[0] == 401
        assert phones.authenticate(link.token) is None

    def test_nothing_of_the_phone_app_is_served(self, link):
        for method, path in (("GET", "/"), ("GET", "/api/state"), ("POST", "/api/confirm"), ("GET", "/api/chats")):
            assert call(link, method, path, {} if method == "POST" else None)[0] == 404


@pytest.mark.unit
class TestEars:
    def test_speech_becomes_text(self, link):
        assert call(link, "POST", "/api/transcribe", raw=SECOND) == (200, {"text": "turn the lamp on"})

    def test_silence_is_an_empty_text(self, link):
        link.backend.transcribe = lambda samples: ""
        assert call(link, "POST", "/api/transcribe", raw=SECOND) == (200, {"text": ""})

    def test_a_model_that_is_not_ready_says_why(self, link):
        link.backend.voice_reason = lambda: "not_ready"
        assert call(link, "POST", "/api/transcribe", raw=SECOND) == (503, {"error": "stt_not_ready"})

    def test_a_failing_model_is_a_clear_error(self, link):
        def fail(_samples):
            raise RuntimeError("cuda")
        link.backend.transcribe = fail
        assert call(link, "POST", "/api/transcribe", raw=SECOND) == (500, {"error": "stt_failed"})

    def test_too_short_and_odd_audio(self, link):
        assert call(link, "POST", "/api/transcribe", raw=b"\x00\x00" * 10) == (200, {"text": ""})
        assert call(link, "POST", "/api/transcribe", raw=SECOND + b"\x00")[0] == 400


@pytest.mark.unit
class TestBrain:
    def test_a_question_gets_its_reply_and_nothing_sounds_at_the_pc(self, link, booted):
        assert call(link, "POST", "/api/converse", {"text": "hello"}) == (200, {"reply": "Hello."})
        seen = booted.seen[0]
        assert seen.tts is None and seen.quiet is True and booted.pc.used == []

    def test_every_request_runs_under_the_satellite_policy(self, link, booted):
        call(link, "POST", "/api/converse", {"text": "hello"})
        assert booted.seen[0].policy is SATELLITE_POLICY

    def test_a_client_cannot_ask_for_another_origin(self, link, booted):
        call(link, "POST", "/api/converse", {"text": "hello", "origin": "chat"})
        assert booted.seen[0].policy is SATELLITE_POLICY

    def test_it_never_sees_or_joins_the_owners_conversation(self, link, booted):
        booted.memory.add_message("user", "my dentist is on Tuesday")
        call(link, "POST", "/api/converse", {"text": "hello", "conversation_id": "a"})
        assert booted.seen[0].history == []
        assert [m["content"] for m in booted.memory.get_recent_messages()] == ["my dentist is on Tuesday"]

    def test_a_conversation_remembers_itself_and_no_other(self, link, booted):
        for text, conversation in (("one", "a"), ("two", "a"), ("three", "b"), ("four", None)):
            call(link, "POST", "/api/converse", {"text": text, "conversation_id": conversation})
        histories = [s.history for s in booted.seen]
        assert "one" in histories[1] and histories[2] == [] and histories[3] == []

    def test_two_devices_with_the_same_conversation_id_stay_apart(self, link, booted):
        call(link, "POST", "/api/converse", {"text": "one", "conversation_id": "a"})
        call(link, "POST", "/api/converse", {"text": "two", "conversation_id": "a"}, token=pair_another(link))
        assert booted.seen[1].history == []

    def test_conversations_are_bounded(self, link):
        from jarvis.voice_link.backend import MAX_CONVERSATIONS
        first = link.backend._memory("d", "0")
        for n in range(1, MAX_CONVERSATIONS + 1):
            link.backend._memory("d", str(n))
        assert link.backend._memory("d", "0") is not first

    def test_a_busy_jarvis_is_waited_for_briefly(self, link):
        daemon._chat_query_lock.acquire()
        threading.Timer(0.15, daemon._chat_query_lock.release).start()
        assert call(link, "POST", "/api/converse", {"text": "hello"})[0] == 200

    def test_and_then_reported(self, link):
        daemon._chat_query_lock.acquire()
        try:
            assert call(link, "POST", "/api/converse", {"text": "hello"}) == (503, {"error": "busy"})
        finally:
            daemon._chat_query_lock.release()

    def test_a_reply_that_takes_too_long_is_given_up_and_frees_jarvis(self, link, booted):
        link.backend.reply_timeout_sec = 0.2
        booted.release.clear()
        assert call(link, "POST", "/api/converse", {"text": "hello"}) == (504, {"error": "timeout"})
        assert free_soon()

    def test_a_client_that_hangs_up_ends_its_request(self, link, booted):
        booted.release.clear()
        conn = http.client.HTTPConnection("127.0.0.1", link.port, timeout=5)
        conn.request("POST", "/api/converse", json.dumps({"text": "hello"}),
                     {"Authorization": f"Bearer {link.token}", "Content-Type": "application/json"})
        assert booted.engine_started.wait(3)
        conn.close()
        assert free_soon()

    def test_giving_up_never_stops_what_the_owner_is_running(self, link, booted, monkeypatch):
        from jarvis.routines import runner
        monkeypatch.setattr(runner, "stop_running", lambda *a, **k: pytest.fail("the owner's routine was stopped"))
        link.backend.reply_timeout_sec = 0.2
        booted.release.clear()
        assert call(link, "POST", "/api/converse", {"text": "hello"})[0] == 504

    def test_no_reply_is_an_error_not_silence(self, link, booted):
        booted.reply = None
        assert call(link, "POST", "/api/converse", {"text": "hello"}) == (502, {"error": "no_reply"})

    @pytest.mark.parametrize("body", [{}, {"text": "  "}, {"text": 5}, {"text": "hi", "conversation_id": 5},
                                      {"text": "hi", "conversation_id": "x" * 500}])
    def test_a_bad_request_is_refused(self, link, body):
        assert call(link, "POST", "/api/converse", body)[0] == 400

    def test_a_very_long_text_is_refused(self, link):
        assert call(link, "POST", "/api/converse", {"text": "a" * (MAX_TEXT_CHARS + 1)})[0] == 413


def free_soon():
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if not daemon._chat_query_lock.locked():
            return True
        time.sleep(0.02)
    return False


@pytest.mark.unit
class TestVoice:
    def test_text_becomes_a_wav_without_the_pcs_voice(self, link, booted):
        status, body = call(link, "POST", "/api/speak", {"text": "Hello."})
        clip = wave.open(io.BytesIO(body))
        assert status == 200 and clip.getframerate() == 22050 and clip.getnchannels() == 1 and clip.getnframes() > 0
        assert booted.pc.used == []

    def test_a_voice_can_be_chosen(self, link):
        call(link, "POST", "/api/speak", {"text": "Hello.", "voice": "kokoro:af_heart"})
        assert link.voice.asked == [("Hello.", "kokoro:af_heart")]

    def test_an_unknown_voice_is_refused(self, link):
        for voice in ("elevenlabs:x", "kokoro:nobody", "../secret", 5):
            assert call(link, "POST", "/api/speak", {"text": "Hello.", "voice": voice})[0] == 400

    def test_no_voice_is_a_clear_error(self, link):
        link.voice.render = lambda text, voice="": None
        assert call(link, "POST", "/api/speak", {"text": "Hello."}) == (503, {"error": "tts_unavailable"})

    def test_the_status_lists_voices_and_readiness(self, link):
        link.backend.voice_reason = lambda: "not_ready"
        status, body = call(link, "GET", "/api/status")
        assert status == 200 and body["speech_to_text"] == "stt_not_ready"
        assert body["voice"] == "piper:en_GB-alan-medium"
        assert all(set(v) == {"id", "name"} for v in body["voices"])


@pytest.mark.unit
def test_nothing_said_reaches_the_console_or_the_disk(link, booted, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("jarvis.debug._is_debug_enabled", lambda: True)
    link.backend.transcribe = lambda samples: "xylophone"
    booted.reply = "A xylophone."
    call(link, "POST", "/api/transcribe", raw=SECOND)
    call(link, "POST", "/api/converse", {"text": "xylophone", "conversation_id": "a"})
    call(link, "POST", "/api/speak", {"text": "A xylophone."})
    out = capsys.readouterr()
    assert "xylophone" not in (out.out + out.err).lower() and link.token not in out.out + out.err
    assert all(b"xylophone" not in p.read_bytes().lower() for p in tmp_path.iterdir() if p.is_file())


def voice_cfg(**values):
    defaults = get_default_config()
    return SimpleNamespace(**{**{k: v for k, v in defaults.items() if k.startswith(("tts_", "voice_link_"))}, **values})


@pytest.mark.unit
class TestWhichVoice:
    @pytest.fixture(autouse=True)
    def everything_downloaded(self, monkeypatch):
        self.piper, self.kokoro = {"en_GB-alan-medium", get_default_config()["tts_piper_voice"]}, True
        monkeypatch.setattr(voices, "piper_voice_downloaded", lambda key: key in self.piper)
        monkeypatch.setattr(voices, "kokoro_files_present", lambda: self.kokoro)

    def test_it_follows_the_pcs_local_voice_by_default(self):
        assert voices.wanted_voice(voice_cfg(tts_engine="kokoro", tts_kokoro_voice="bm_george")) == "kokoro:bm_george"
        assert voices.wanted_voice(voice_cfg(tts_engine="piper", tts_piper_voice="en_GB-alan-medium")) == \
            "piper:en_GB-alan-medium"

    @pytest.mark.parametrize("engine", ["elevenlabs", "chatterbox", "something-new"])
    def test_any_other_engine_means_piper(self, engine):
        assert voices.wanted_voice(voice_cfg(tts_engine=engine)).startswith("piper:")

    @pytest.mark.parametrize("voice", ["kokoro:af_heart", "kokoro:bm_george", "piper:en_GB-alan-medium"])
    def test_each_candidate_can_be_chosen(self, voice):
        assert voices.is_voice(voice)
        assert voices.wanted_voice(voice_cfg(voice_link_voice=voice)) == voice
        assert voice in [v["id"] for v in voices.available_voices(voice_cfg())]

    def test_only_voices_on_disk_are_offered(self):
        self.kokoro = False
        ids = [v["id"] for v in voices.available_voices(voice_cfg())]
        assert ids and not any(i.startswith("kokoro:") for i in ids) and "piper:en_GB-alan-medium" in ids

    def test_a_voice_that_is_not_on_disk_is_never_downloaded(self, monkeypatch):
        self.kokoro, self.piper = False, set()
        monkeypatch.setattr(voices, "create_tts_engine", lambda **k: pytest.fail("a voice was built"))
        assert voices.LinkVoice(lambda: voice_cfg(voice_link_voice="kokoro:af_heart")).render("hi") is None

    def test_a_missing_choice_falls_back_to_a_piper_voice_on_disk(self, monkeypatch):
        self.kokoro = False
        built = []
        monkeypatch.setattr(voices, "create_tts_engine", lambda **k: built.append(k) or PcVoice())
        assert voices.LinkVoice(lambda: voice_cfg(voice_link_voice="kokoro:af_heart")).render("hi") is not None
        assert built[0]["engine"] == "piper"

    def test_kokoros_stand_in_is_a_piper_voice_on_disk(self, monkeypatch):
        self.piper = {"en_GB-alan-medium"}
        built = []
        monkeypatch.setattr(voices, "create_tts_engine", lambda **k: built.append(k) or PcVoice())
        missing = next(key for key in voices.piper_voices() if key not in self.piper)
        voices.LinkVoice(lambda: voice_cfg(voice_link_voice="kokoro:bm_george", tts_piper_voice=missing)).render("hi")
        assert built[0]["kokoro_voice"] == "bm_george" and built[0]["piper_voice"] == "en_GB-alan-medium"

    @pytest.mark.parametrize("engine", ["elevenlabs", "kokoro", "piper"])
    def test_no_extension_voice_output_is_ever_attached(self, engine, monkeypatch):
        built = []
        monkeypatch.setattr(voices, "create_tts_engine", lambda **k: built.append(k) or PcVoice())
        voices.LinkVoice(lambda: voice_cfg(tts_engine=engine)).render("hi")
        assert built[0]["engine"] in ("piper", "kokoro") and built[0]["voice_outputs"] == ()


@pytest.mark.unit
class TestRuntime:
    def cfg(self, tmp_path, **values):
        return SimpleNamespace(db_path=str(tmp_path / "jarvis.db"), voice_link_host="127.0.0.1", voice_link_port=0,
                               voice_link_enabled=True, **values)

    def test_off_means_no_server(self, tmp_path):
        cfg = self.cfg(tmp_path)
        for value in (False, "yes", None):
            cfg.voice_link_enabled = value
            assert runtime.start(cfg) is None

    def test_it_starts_and_stops(self, booted, tmp_path, capsys):
        server = runtime.start(self.cfg(tmp_path))
        try:
            assert call(SimpleNamespace(port=server.port), "GET", "/api/status")[0] == 401
        finally:
            runtime.stop()
        with pytest.raises(OSError):
            call(SimpleNamespace(port=server.port), "GET", "/api/status", timeout=1)

    def test_a_port_in_use_is_said_and_jarvis_goes_on(self, booted, tmp_path, capsys):
        first = VoiceLinkServer(link_store(tmp_path), DaemonBackend(voice=FakeLinkVoice()),
                                LinkSettings(host="127.0.0.1", port=0))
        first.start()
        try:
            cfg = self.cfg(tmp_path)
            cfg.voice_link_port = first.port
            assert runtime.start(cfg) is None
            assert str(first.port) in capsys.readouterr().out
        finally:
            first.stop()


@pytest.mark.unit
def test_the_real_reply_path_answers_and_refuses(mock_config, db, tmp_path, monkeypatch):
    """HTTP to the real daemon path, reply engine and fast path: an allowed command runs, a timer is refused."""
    mock_config.fast_commands_enabled = True
    monkeypatch.setattr(daemon, "_global_dialogue_memory", DialogueMemory())
    monkeypatch.setattr(daemon, "_global_cfg", mock_config)
    monkeypatch.setattr(daemon, "_global_db", db)
    monkeypatch.setattr(daemon, "_global_stop_requested", False)
    server = VoiceLinkServer(link_store(tmp_path), DaemonBackend(voice=FakeLinkVoice()),
                             LinkSettings(host="127.0.0.1", port=0))
    server.start()
    try:
        ns = SimpleNamespace(port=server.port, store=server.store)
        ns.token = pair_another(ns)
        assert "12" in call(ns, "POST", "/api/converse", {"text": "what is 5 plus 7"})[1]["reply"]
        refused = call(ns, "POST", "/api/converse", {"text": "set a timer for 5 minutes"})[1]["reply"]
        assert refused == SATELLITE_POLICY.refusal_for("scheduleControl")
    finally:
        server.stop()


@pytest.mark.unit
class TestCommand:
    def run(self, monkeypatch, tmp_path, *args):
        from jarvis.voice_link import __main__ as cli
        cfg = SimpleNamespace(db_path=str(tmp_path / "jarvis.db"), voice_link_enabled=False, voice_link_port=8771)
        monkeypatch.setattr("jarvis.config.load_settings", lambda: cfg)
        return cli.main(list(args))

    def test_pairing_shows_a_code_that_works(self, monkeypatch, tmp_path, capsys):
        import re
        assert self.run(monkeypatch, tmp_path, "pair") == 0
        out = capsys.readouterr().out
        code = re.search(r"code: (\d{6})", out).group(1)
        assert link_store(tmp_path).complete_pairing(code, "HA") is not None and "off" in out

    def test_devices_and_revoke(self, monkeypatch, tmp_path, capsys):
        store = link_store(tmp_path)
        paired = store.complete_pairing(store.start_pairing(), "HA")
        assert self.run(monkeypatch, tmp_path, "devices") == 0 and "HA" in capsys.readouterr().out
        assert self.run(monkeypatch, tmp_path, "revoke", paired.device_id) == 0
        assert link_store(tmp_path).authenticate(paired.token) is None
        assert self.run(monkeypatch, tmp_path, "revoke", "nope") == 1
