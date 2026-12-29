"""The Home Assistant integration (``integrations/home_assistant``).

Its client runs against the real voice link server. Home Assistant is not installed here, so the entities and the
config flow run against small stand-ins for the parts of its API they use: that proves their own logic, not that
Home Assistant accepts them."""
import asyncio
import enum
import importlib
import json
import socket
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest

from jarvis.config import get_default_config
from jarvis.voice_link.backend import REPLY_TIMEOUT_SEC, BUSY_WAIT_SEC, LinkError
from jarvis.voice_link.server import LinkSettings, VoiceLinkServer
from jarvis.voice_link.store import link_store

if sys.version_info < (3, 12):
    pytest.skip("The integration runs inside Home Assistant, which needs a newer Python", allow_module_level=True)

COMPONENTS = Path(__file__).resolve().parents[1] / "integrations" / "home_assistant" / "custom_components"
SECOND = b"\x10\x00" * 16000


class Backend:
    def __init__(self):
        self.asked, self.heard, self.spoken, self.error, self.reason = [], [], [], None, None
        self.voice = SimpleNamespace(current=lambda: "piper:en_GB-alan-medium")

    def voice_reason(self):
        return self.reason

    def transcribe(self, samples):
        self.heard.append(len(samples))
        return "turn the lamp on"

    def converse(self, device_id, text, conversation_id="", alive=None):
        if self.error:
            raise LinkError(self.error)
        self.asked.append((text, conversation_id))
        return "The lamp is on."

    def speak(self, text, voice=""):
        self.spoken.append((text, voice))
        return b"\x01\x00" * 100, 22050

    def voices(self):
        return [{"id": "kokoro:af_heart", "name": "Heart"}]


def _module(name, **values):
    module = types.ModuleType(name)
    module.__dict__.update(values)
    return module


class _Generic:
    def __class_getitem__(cls, _item):
        return cls


class FakeFlow:
    def __init_subclass__(cls, **_):
        pass

    def _async_abort_entries_match(self, match):
        self.matched = match

    def async_show_form(self, **form):
        return {"type": "form", **form}

    def async_create_entry(self, **entry):
        return {"type": "entry", **entry}

    def _get_reauth_entry(self):
        return self.entry

    def async_update_reload_and_abort(self, entry, data_updates):
        entry.data = {**entry.data, **data_updates}
        return {"type": "abort"}


class ChatLog:
    conversation_id = "conv"

    def __init__(self):
        self.content = []

    def async_add_assistant_content_without_tools(self, content):
        self.content.append(content.content)


@pytest.fixture
def ha(monkeypatch):
    """The integration, imported over the stand-ins."""
    def names(name, *values):
        return enum.Enum(name, values)

    entity = type("Entity", (), {})
    conversation = _module("homeassistant.components.conversation", ConversationEntity=type("C", (), {}),
                           ConversationInput=object, ConversationResult=object, ChatLog=object,
                           AssistantContent=lambda agent_id, content: SimpleNamespace(content=content),
                           async_get_result_from_chat_log=lambda _user, log: log.content[-1])
    stt = _module("homeassistant.components.stt", SpeechToTextEntity=type("S", (), {}), SpeechMetadata=object,
                  AudioFormats=names("F", "WAV"), AudioCodecs=names("Co", "PCM"), AudioBitRates=names("B", "BITRATE_16"),
                  AudioSampleRates=names("R", "SAMPLERATE_16000"), AudioChannels=names("Ch", "CHANNEL_MONO"),
                  SpeechResultState=names("St", "SUCCESS", "ERROR"),
                  SpeechResult=lambda text, result: SimpleNamespace(text=text, result=result))
    tts = _module("homeassistant.components.tts", TextToSpeechEntity=type("T", (), {}), ATTR_VOICE="voice",
                  Voice=lambda voice_id, name: SimpleNamespace(voice_id=voice_id, name=name), TtsAudioType=tuple)
    not_ready, auth = type("ConfigEntryNotReady", (Exception,), {}), type("ConfigEntryAuthFailed", (Exception,), {})
    schema = SimpleNamespace(Schema=lambda x: x, Required=lambda key, default=None: key, All=lambda *a: a,
                             Coerce=lambda x: x, Range=lambda **_: None)
    modules = [
        _module("homeassistant"),
        _module("homeassistant.components", conversation=conversation, stt=stt, tts=tts), conversation, stt, tts,
        _module("homeassistant.config_entries", ConfigEntry=_Generic, ConfigFlow=FakeFlow, ConfigFlowResult=dict),
        _module("homeassistant.const", CONF_HOST="host", CONF_PORT="port", CONF_TOKEN="token", MATCH_ALL="*",
                Platform=names("P", "CONVERSATION", "STT", "TTS")),
        _module("homeassistant.core", HomeAssistant=object, callback=lambda f: f),
        _module("homeassistant.exceptions", ConfigEntryAuthFailed=auth, ConfigEntryNotReady=not_ready),
        _module("homeassistant.helpers"),
        _module("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda hass: hass.session),
        _module("homeassistant.helpers.device_registry", DeviceEntryType=SimpleNamespace(SERVICE="service"),
                DeviceInfo=dict),
        _module("homeassistant.helpers.entity", Entity=entity),
        _module("homeassistant.helpers.entity_platform", AddConfigEntryEntitiesCallback=object),
        _module("voluptuous", **vars(schema)),
    ]
    for module in modules:
        monkeypatch.setitem(sys.modules, module.__name__, module)
    package = _module("ha_jarvis_test")
    package.__path__ = [str(COMPONENTS)]
    monkeypatch.setitem(sys.modules, "ha_jarvis_test", package)
    names_ = ("", ".client", ".const", ".entity", ".conversation", ".stt", ".tts", ".config_flow")
    loaded = {n.lstrip(".") or "init": importlib.import_module("ha_jarvis_test.jarvis" + n) for n in names_}
    yield SimpleNamespace(NotReady=not_ready, AuthFailed=auth, SttState=stt.SpeechResultState, **loaded)
    for name in [n for n in sys.modules if n.startswith("ha_jarvis_test.")]:
        del sys.modules[name]


@pytest.fixture
def link(tmp_path):
    backend, store = Backend(), link_store(tmp_path)
    server = VoiceLinkServer(store, backend, LinkSettings(host="127.0.0.1", port=0))
    server.start()
    yield SimpleNamespace(backend=backend, store=store, port=server.port, server=server)
    server.stop()


def run(test):
    """Run ``await test(session)`` with a client session."""
    async def main():
        async with aiohttp.ClientSession() as session:
            return await test(session)
    return asyncio.run(main())


async def paired_client(ha, link, session):
    first = ha.client.JarvisClient(session, "127.0.0.1", link.port)
    token = (await first.pair(link.store.start_pairing(), "HA"))["token"]
    return ha.client.JarvisClient(session, "127.0.0.1", link.port, token)


def unused_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.unit
class TestClient:
    def test_a_whole_turn(self, ha, link):
        async def turn(session):
            client = await paired_client(ha, link, session)
            text = await client.transcribe(SECOND)
            reply = await client.converse(text, "conv")
            return reply, await client.speak(reply, "kokoro:af_heart"), await client.status()
        reply, wav, status = run(turn)
        assert reply == "The lamp is on." and wav[:4] == b"RIFF" and status["voices"]
        assert link.backend.heard == [16000] and link.backend.asked == [("turn the lamp on", "conv")]
        assert link.backend.spoken == [("The lamp is on.", "kokoro:af_heart")]

    @pytest.mark.parametrize("reason", ["busy", "timeout", "no_reply"])
    def test_each_failure_has_its_own_words(self, ha, link, reason):
        link.backend.error = reason

        async def ask(session):
            await (await paired_client(ha, link, session)).converse("hello", None)
        with pytest.raises(ha.client.JarvisError) as caught:
            run(ask)
        assert caught.value.reason == reason
        assert str(caught.value) != str(ha.client.JarvisError("something else"))

    def test_a_computer_that_is_off(self, ha):
        async def ask(session):
            await ha.client.JarvisClient(session, "127.0.0.1", unused_port(), "t").status()
        with pytest.raises(ha.client.JarvisUnreachable):
            run(ask)

    def test_another_program_on_the_port(self, ha):
        """Something that is not Jarvis never looks like a working Jarvis."""
        async def ask(session):
            from aiohttp import web
            app = web.Application()
            app.router.add_get("/api/status", lambda _r: web.Response(text="<html>hello</html>", content_type="text/html"))
            runner = web.AppRunner(app)
            await runner.setup()
            port = unused_port()
            await web.TCPSite(runner, "127.0.0.1", port).start()
            try:
                await ha.client.JarvisClient(session, "127.0.0.1", port, "t").status()
            finally:
                await runner.cleanup()
        with pytest.raises(ha.client.JarvisError):
            run(ask)

    def test_a_removed_pairing_and_a_wrong_code(self, ha, link):
        async def removed(session):
            client = await paired_client(ha, link, session)
            await client.unpair()
            await client.status()
        with pytest.raises(ha.client.JarvisUnpaired):
            run(removed)
        with pytest.raises(ha.client.JarvisBadCode):
            run(lambda session: ha.client.JarvisClient(session, "127.0.0.1", link.port).pair("000000", "HA"))

    def test_it_waits_longer_than_jarvis_does(self, ha):
        assert ha.client.CONVERSE_TIMEOUT > REPLY_TIMEOUT_SEC + BUSY_WAIT_SEC

    @pytest.mark.parametrize("typed,host", [("100.64.0.7", "100.64.0.7"), (" http://100.64.0.7:8771/ ", "100.64.0.7"),
                                            ("pc.tail1.ts.net", "pc.tail1.ts.net"), ("fd7a::1", "fd7a::1"),
                                            ("[fd7a::1]:8771", "fd7a::1")])
    def test_a_pasted_address_is_understood(self, ha, typed, host):
        assert ha.client.clean_host(typed) == host

    def test_a_wav_header_is_dropped_and_length_bounded(self, ha):
        from jarvis.remote.voice import wav_bytes

        async def chunks(data):
            for i in range(0, len(data), 1000):
                yield data[i:i + 1000]
        assert asyncio.run(ha.client.read_pcm(chunks(wav_bytes(SECOND, 16000)))) == SECOND
        assert asyncio.run(ha.client.read_pcm(chunks(SECOND + b"\x01"))) == SECOND
        assert len(asyncio.run(ha.client.read_pcm(chunks(SECOND * 130)))) == ha.client.MAX_AUDIO_BYTES


@pytest.mark.unit
class TestEntities:
    async def entry(self, ha, link, session):
        async def forward(_entry, platforms):
            pass
        client = await paired_client(ha, link, session)
        self.reauths = []
        entry = SimpleNamespace(entry_id="e", data={"host": "127.0.0.1", "port": link.port, "token": client._token},
                                async_start_reauth=self.reauths.append)
        hass = SimpleNamespace(session=session, config_entries=SimpleNamespace(async_forward_entry_setups=forward))
        assert await ha.init.async_setup_entry(hass, entry)
        return hass, entry

    def test_the_three_entities_do_their_part(self, ha, link):
        async def use(session):
            hass, entry = await self.entry(ha, link, session)
            added = []
            for platform in (ha.stt, ha.conversation, ha.tts):
                await platform.async_setup_entry(hass, entry, added.extend)
            ears, brain, voice = added

            async def stream():
                yield SECOND
            heard = await ears.async_process_audio_stream(None, stream())
            log = ChatLog()
            reply = await brain._async_handle_message(SimpleNamespace(text=heard.text, agent_id="a"), log)
            kind, audio = await voice.async_get_tts_audio(reply, "en-GB", {})
            assert len({e._attr_unique_id for e in added}) == 3
            return heard, reply, kind, audio, voice.async_get_supported_voices("en")
        heard, reply, kind, audio, voices = run(use)
        assert heard.result is ha.SttState.SUCCESS and reply == "The lamp is on."
        assert kind == "wav" and audio[:4] == b"RIFF" and voices[0].voice_id == "kokoro:af_heart"
        assert link.backend.asked == [("turn the lamp on", "conv")]

    def test_a_failure_is_spoken_and_a_lost_pairing_asks_again(self, ha, link):
        async def use(session):
            hass, entry = await self.entry(ha, link, session)
            brain, ears, voice = ha.conversation.JarvisConversation(entry), ha.stt.JarvisSpeechToText(entry), \
                ha.tts.JarvisTextToSpeech(entry)
            for part in (brain, ears, voice):
                part.hass = hass
            link.backend.error = "busy"
            busy = await brain._async_handle_message(SimpleNamespace(text="hi", agent_id="a"), ChatLog())
            assert "busy" in busy and self.reauths == []
            link.store.revoke(link.store.devices()[0].id)

            async def stream():
                yield SECOND
            assert (await ears.async_process_audio_stream(None, stream())).result is ha.SttState.ERROR
            assert await voice.async_get_tts_audio("hi", "en", {}) == (None, None)
            assert self.reauths
        run(use)

    def test_setup_waits_for_a_computer_that_is_off_and_asks_for_a_lost_pairing(self, ha, link):
        def setup(port):
            entry = SimpleNamespace(data={"host": "127.0.0.1", "port": port, "token": "wrong"})
            return run(lambda s: ha.init.async_setup_entry(SimpleNamespace(session=s), entry))
        with pytest.raises(ha.NotReady):
            setup(unused_port())
        with pytest.raises(ha.AuthFailed):
            setup(link.port)


@pytest.mark.unit
class TestPairingPage:
    def flow(self, ha, session):
        flow = ha.config_flow.JarvisConfigFlow()
        flow.hass = SimpleNamespace(session=session, config=SimpleNamespace(location_name="Home"))
        return flow

    def test_an_address_and_code_make_an_entry(self, ha, link):
        given = {"host": f"http://127.0.0.1:{link.port}", "port": link.port, "code": link.store.start_pairing()}
        result = run(lambda s: self.flow(ha, s).async_step_user(given))
        assert result["type"] == "entry" and result["data"]["host"] == "127.0.0.1"
        assert link.store.authenticate(result["data"]["token"]) is not None and "code" not in result["data"]

    def test_each_problem_has_a_message(self, ha, link):
        known = json.loads((COMPONENTS / "jarvis" / "strings.json").read_text())["config"]["error"]
        wrong = run(lambda s: self.flow(ha, s).async_step_user({"host": "127.0.0.1", "port": link.port, "code": "1"}))
        off = run(lambda s: self.flow(ha, s).async_step_user({"host": "127.0.0.1", "port": unused_port(), "code": "1"}))
        assert wrong["errors"] == {"code": "bad_code"} and off["errors"] == {"base": "cannot_connect"}
        assert {"bad_code", "cannot_connect", "forbidden", "unknown"} <= set(known)

    def test_pairing_again_keeps_the_entry(self, ha, link):
        async def again(session):
            flow = self.flow(ha, session)
            flow.entry = SimpleNamespace(data={"host": "127.0.0.1", "port": link.port, "token": "old"})
            assert (await flow.async_step_reauth({}))["type"] == "form"
            given = {"host": "127.0.0.1", "port": link.port, "code": link.store.start_pairing()}
            assert (await flow.async_step_reauth_confirm(given))["type"] == "abort"
            return flow.entry.data["token"]
        assert link.store.authenticate(run(again)) is not None


@pytest.mark.unit
def test_the_files_home_assistant_reads_agree_with_jarvis(ha):
    folder = COMPONENTS / "jarvis"
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["domain"] == folder.name == ha.const.DOMAIN and manifest["version"] and manifest["config_flow"]
    assert (folder / "strings.json").read_text() == (folder / "translations" / "en.json").read_text()
    assert ha.const.DEFAULT_PORT == get_default_config()["voice_link_port"]
