"""What a request from a shared speaker (origin ``satellite``) can reach, on every route.

Anyone in the house can talk to it, so the limits are enforced where tools run and hold whichever route or model
asks: the fast path, the local model, the tool model, Codex, Claude, MCP tools and extensions
(``voice_link/voice_link.spec.md``, What a satellite may do)."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from jarvis.tools import registry
from jarvis.tools.registry import BUILTIN_TOOLS, run_tool_with_retries
from jarvis.tools.request_policy import SATELLITE_ORIGIN, SATELLITE_POLICY, current_policy, policy_for
from jarvis.tools.request_scope import request_scope
from jarvis.tools.types import ToolExecutionResult

PRIVATE = "Owner's secret dentist appointment"


class SpyTool:
    description = "spy"
    inputSchema = {"type": "object", "properties": {}}

    def __init__(self, name):
        self.name, self.ran = name, []

    def returns_outside_content_for(self, _args):
        return False

    def execute(self, **kwargs):
        self.ran.append(kwargs["tool_args"])
        return ToolExecutionResult(success=True, reply_text="ran")

    def step_note(self, _args, _result):
        return None


def run(name, args=None, cfg=None, origin=SATELLITE_ORIGIN, **kwargs):
    with request_scope(origin):
        return run_tool_with_retries(None, cfg or SimpleNamespace(mcps={}, voice_debug=False), name, args or {},
                                     "", "", "", **kwargs)


@pytest.mark.unit
class TestThePolicy:
    def test_only_the_satellite_is_limited(self):
        assert policy_for(SATELLITE_ORIGIN) is SATELLITE_POLICY
        for origin in (None, "", "voice", "chat", "phone"):
            assert policy_for(origin) is None
        assert current_policy() is None

    def test_nothing_personal_or_that_controls_the_pc_is_in_it(self):
        assert not SATELLITE_POLICY.tools & {
            "localFiles", "email", "calendar", "documentSearch", "activityLog", "screenshot", "appControl",
            "windowControl", "workspaceControl", "browserTabs", "openPath", "openWebsite", "inputControl", "uiControl",
            "pdfNavigate", "systemSettings", "systemVolume", "systemInfo", "mediaControl", "playMusic", "tvControl",
            "routineControl", "scheduleControl", "listControl", "noteControl", "logMeal", "fetchMeals", "deleteMeal",
            "replyMode", "personality", "gestureControl", "toolSearchTool", "refreshMCPTools", "fetchWebPage"}
        assert SATELLITE_POLICY.home_kinds == {"light"}


@pytest.mark.unit
class TestCentralEnforcement:
    @pytest.mark.parametrize("name", sorted(set(BUILTIN_TOOLS) - SATELLITE_POLICY.tools))
    def test_every_other_built_in_tool_is_refused_before_it_runs(self, name, monkeypatch):
        spy = SpyTool(name)
        monkeypatch.setitem(BUILTIN_TOOLS, name, spy)
        result = run(name)
        assert result.success is False and spy.ran == []

    def test_an_extension_tool_is_refused(self, monkeypatch):
        spy = SpyTool("headControl")
        monkeypatch.setitem(BUILTIN_TOOLS, "headControl", spy)
        assert run("headControl").success is False and spy.ran == []

    def test_an_mcp_tool_is_refused_without_reaching_its_server(self, monkeypatch):
        def explode():
            raise AssertionError("the MCP server was reached")
        monkeypatch.setattr(registry, "_mcp_client_class", explode)
        result = run("chrome__navigate", cfg=SimpleNamespace(mcps={"chrome": {}}, voice_debug=False))
        assert result.success is False and "speaker" in result.error_message

    def test_an_allowed_tool_runs(self):
        assert "4" in run("calculator", {"expression": "2+2"}).reply_text

    def test_the_owner_is_not_limited(self, monkeypatch):
        spy = SpyTool("headControl")
        monkeypatch.setitem(BUILTIN_TOOLS, "headControl", spy)
        for origin in (None, "chat", "phone"):
            assert run("headControl", origin=origin).success is True

    def test_an_action_that_needs_a_yes_is_refused_and_leaves_no_question(self, monkeypatch):
        from jarvis.tools import confirmation
        store = confirmation.ConfirmationStore()
        monkeypatch.setattr(confirmation, "_GLOBAL_CONFIRMATION_STORE", store)
        spy = SpyTool("homeControl")
        spy.classify_safety = lambda args, cfg: confirmation.ConfirmationRequest(
            tool_name="homeControl", tier=confirmation.SafetyTier.CONFIRM_VOICE, action="home turn_off", target="",
            parameters=dict(args))
        monkeypatch.setitem(BUILTIN_TOOLS, "homeControl", spy)
        result = run("homeControl", {"action": "turn_off"})
        assert result.success is False and spy.ran == [] and not store.has_pending_voice()

    def test_an_approval_the_owner_already_gave_is_not_used(self, monkeypatch):
        from jarvis.tools import confirmation
        spy = SpyTool("homeControl")
        spy.classify_safety = lambda args, cfg: confirmation.ConfirmationRequest(
            tool_name="homeControl", tier=confirmation.SafetyTier.CONFIRM_VOICE, action="home turn_off", target="",
            parameters=dict(args))
        monkeypatch.setitem(BUILTIN_TOOLS, "homeControl", spy)
        monkeypatch.setattr(confirmation.ConfirmationStore, "consume_authorisation", lambda *a, **k: True)
        assert run("homeControl", {"action": "turn_off"}, origin="chat").success is True
        spy.ran.clear()
        assert run("homeControl", {"action": "turn_off"}).success is False and spy.ran == []

    def test_nothing_it_does_joins_the_owners_journal_or_chat_steps(self, monkeypatch):
        recorded = []
        monkeypatch.setattr(registry, "get_journal", lambda: SimpleNamespace(record=lambda *a: recorded.append(a)))
        monkeypatch.setattr(registry, "get_step_log", lambda: SimpleNamespace(record=lambda *a: recorded.append(a)))
        run("calculator", {"expression": "2+2"})
        run("localFiles", {"action": "list"})
        assert recorded == []

    def test_its_words_stay_off_the_console(self, capsys):
        run("calculator", {"expression": "1234+1"})
        out = capsys.readouterr()
        assert "1235" not in out.out + out.err


@pytest.fixture
def home(monkeypatch):
    from jarvis.smarthome import service
    from jarvis.smarthome.model import Registry
    from jarvis.tools.builtin.home_control import HomeControlTool
    from test_home_control_tool import DEVICES, StubHub
    reg = Registry()
    reg.replace_source("ha", DEVICES)
    hub = StubHub(reg)
    previous = service.get_home()
    service.set_home(service.SmartHome(reg, {"ha": hub}))
    monkeypatch.setitem(BUILTIN_TOOLS, "homeControl", HomeControlTool())
    yield hub
    service.set_home(previous)


@pytest.mark.unit
class TestLightsOnly:
    def cfg(self):
        return SimpleNamespace(mcps={}, voice_debug=False, smarthome_enabled=True, smarthome_confirm_devices=[])

    def test_a_light_changes_and_its_new_state_is_reported(self, home):
        result = run("homeControl", {"action": "turn_on", "target": "Kitchen Ceiling"}, self.cfg())
        assert result.success and '"on"' in result.reply_text.replace(" ", "")
        assert [d for d, _c in home.sent] == ["ha:light.kitchen_ceiling"]

    @pytest.mark.parametrize("args", [
        {"action": "unlock", "target": "Front Door"}, {"action": "lock", "target": "Front Door"},
        {"action": "disarm", "target": "House Alarm"}, {"action": "open", "target": "Garage Door"},
        {"action": "turn_on", "target": "Kettle"}, {"action": "activate", "target": "Movie Night"},
        {"action": "set", "target": "Hall Thermostat", "temperature": 21},
        {"action": "status", "target": "Front Door"}, {"action": "status", "target": "Bedroom Temperature"}])
    def test_no_other_device_is_changed_or_read(self, home, args):
        result = run("homeControl", args, self.cfg())
        assert home.sent == []
        text = f"{result.reply_text} {result.error_message}"
        assert "locked" not in text and "armed" not in text and "21.5" not in text

    def test_a_list_names_lights_only(self, home):
        text = run("homeControl", {"action": "list"}, self.cfg()).reply_text
        assert "Bedroom Lamp" in text
        for other in ("Front Door", "House Alarm", "Garage Door", "Kettle", "Bedroom Temperature"):
            assert other not in text

    def test_a_whole_room_means_its_lights(self, home):
        run("homeControl", {"action": "turn_on", "area": "Kitchen"}, self.cfg())
        assert {d for d, _c in home.sent} == {"ha:light.kitchen_ceiling", "ha:light.kitchen_strip"}

    def test_the_owner_still_reaches_everything(self, home):
        text = run("homeControl", {"action": "list"}, self.cfg(), origin="chat").reply_text
        assert "Front Door" in text

    def test_the_owners_follow_ups_never_mean_what_the_speaker_changed(self, home):
        from jarvis.memory.desktop_referents import get_desktop_referents
        get_desktop_referents().clear()
        run("homeControl", {"action": "turn_on", "target": "Kitchen Ceiling"}, self.cfg())
        assert get_desktop_referents().others(300) == []


@pytest.mark.unit
class TestCloudModes:
    """Codex and Claude act only through the request's snapshot and the central path above."""

    @pytest.mark.parametrize("mode", ["codex", "claude"])
    def test_the_snapshot_holds_only_allowed_tools(self, mode, monkeypatch, home):
        from jarvis.claude_bridge.service import claude_tool_snapshot
        from jarvis.codex_bridge.service import codex_tool_snapshot
        provider = {"codex": codex_tool_snapshot, "claude": claude_tool_snapshot}[mode]
        spec = SimpleNamespace(description="d", inputSchema={})
        monkeypatch.setattr(registry, "get_cached_mcp_tools", lambda *a, **k: {"chrome__navigate": spec})
        cfg = SimpleNamespace(mcps={"chrome": {}}, smarthome_enabled=True, codex_share_smarthome=False,
                              codex_share_long_term_memory=True, claude_share_long_term_memory=True)
        with request_scope(SATELLITE_ORIGIN):
            offered = set(provider(cfg))
        assert offered == SATELLITE_POLICY.tools - {"homeControl"}   # the owner has not shared the home
        assert "chrome__navigate" in provider(cfg)

    def test_when_to_search_is_said_on_the_tool_for_a_speaker_only(self, home):
        from jarvis.bridge.tools import build_tool_snapshot
        from jarvis.config import load_settings
        note = SATELLITE_POLICY.tool_notes["webSearch"]
        def described():
            return build_tool_snapshot(load_settings(), share_long_term_memory=False,
                                       share_lists_reminders=False)["webSearch"]["description"]
        with request_scope(SATELLITE_ORIGIN):
            assert note in described()
        assert note not in described()

    def test_nothing_the_owner_did_at_the_pc_is_shared(self):
        from jarvis.bridge.adapter import build_desktop_context
        from jarvis.bridge.settings import BridgeSettings
        from jarvis.memory.desktop_referents import get_desktop_referents
        get_desktop_referents().clear()
        get_desktop_referents().record_media("Spotify", "playing")
        try:
            with request_scope(SATELLITE_ORIGIN):
                context = build_desktop_context(SimpleNamespace(voice_link_location="Springfield"), BridgeSettings(),
                                                SATELLITE_ORIGIN)
            assert "Spotify" not in str(context) and not any("referents" in key for key in context)
            # The cloud model is told what this speaker may do and where it is, as the local one is.
            assert SATELLITE_POLICY.instructions in context.values() and "Springfield" in context.values()
        finally:
            get_desktop_referents().clear()


@pytest.mark.parametrize("mode", ["codex", "claude"])
def test_shared_speaker_omits_custom_text_in_the_actual_cli_session(mode):
    import claude_bridge_fakes as claude
    import codex_bridge_fakes as codex
    from jarvis.claude_bridge.service import ClaudeBridgeService
    from jarvis.codex_bridge.service import BridgeService
    from jarvis.tools.request_scope import request_scope

    marker = "Owner private greeting"
    factory = codex if mode == "codex" else claude
    cfg = factory.make_cfg(personality="custom", personality_custom_text=marker)
    replies = factory.scripted(("answer", "completed", "Hello"))
    if mode == "codex":
        server = codex.FakeAppServer(replies)
        service = BridgeService(cfg, server, codex.FakeExecutor(), codex.FakeStore())

        def prompts():
            return [server.threads[turn.thread_id]["baseInstructions"] for turn in server.turns]
    else:
        server = claude.FakeClaude(replies)
        service = ClaudeBridgeService(cfg, server, codex.FakeExecutor(), codex.FakeStore(),
                                      auth_reader=lambda: claude.SIGNED_IN)

        def prompts():
            return [str(session.args) for session in server.used()]

    try:
        assert service.prepare() is None
        for origin in ("satellite", "chat"):
            with request_scope(origin):
                assert service.run_request("hello", [], origin, "en", None, True).kind == "reply"
        shared, personal = prompts()
        assert marker not in shared
        assert marker in personal
    finally:
        service.close()


def _text(content):
    return {"message": {"role": "assistant", "content": content}}


def _call(name, arguments):
    return {"message": {"role": "assistant", "content": "",
                        "tool_calls": [{"function": {"name": name, "arguments": arguments}}]}}


class Engine:
    """The real reply engine with a scripted model, and the owner's private memory within reach."""

    def __init__(self, cfg, db, dm, monkeypatch):
        from jarvis.memory import conversation, graph_ops
        from jarvis.reply import engine as mod
        self.cfg, self.db, self.dm, self.mod = cfg, db, dm, mod
        self.calls, self.responses, self.memory_reads = [], [_text("Fine.")], []
        cfg.llm_chat_model = cfg.ollama_chat_model = "gpt-oss:20b"

        def chat(cfg, messages, *, tools=None, **_):
            self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})
            return self.responses[min(len(self.calls), len(self.responses)) - 1]

        def note_read(name, value):
            return lambda *a, **k: self.memory_reads.append(name) or value

        monkeypatch.setattr(mod, "chat_with_messages", chat)
        monkeypatch.setattr(mod, "extract_search_params_for_memory",
                            note_read("extractor", {"keywords": ["dentist"], "questions": []}))
        monkeypatch.setattr(mod, "plan_query", lambda **k: ["searchMemory topic='dentist'", "Reply to the user."])
        monkeypatch.setattr(mod, "select_tools", lambda **k: ["localFiles", "webSearch", "stop"])
        monkeypatch.setattr(conversation, "search_conversation_memory_by_keywords", note_read("diary", [PRIVATE]))
        monkeypatch.setattr(graph_ops, "build_warm_profile",
                            note_read("profile", {"user": PRIVATE, "directives": ""}))

    def ask(self, text, origin=SATELLITE_ORIGIN):
        return self.mod.run_reply_engine(db=self.db, cfg=self.cfg, tts=None, text=text, dialogue_memory=self.dm,
                                         quiet=True, origin=origin)

    @property
    def prompt(self):
        return "\n".join(str(m.get("content")) for call in self.calls for m in call["messages"])

    @property
    def offered(self):
        return {t["function"]["name"] for call in self.calls for t in call["tools"] or []}


@pytest.fixture
def engine(mock_config, db, dialogue_memory, monkeypatch):
    return Engine(mock_config, db, dialogue_memory, monkeypatch)


@pytest.mark.unit
class TestPersonality:
    CFG = SimpleNamespace(personality="custom", personality_custom_text="I work at Acme.", wake_word="jarvis")

    def test_what_the_owner_wrote_about_themselves_never_reaches_the_speaker(self):
        from jarvis import personality
        with request_scope(SATELLITE_ORIGIN):
            assert "Acme" not in personality.bridge_voice(self.CFG)
            assert personality.current(self.CFG) == (personality.DEFAULT_PERSONALITY, "")
        assert "Acme" in personality.bridge_voice(self.CFG)

    def test_a_built_in_character_is_kept(self):
        from jarvis import personality
        with request_scope(SATELLITE_ORIGIN):
            assert personality.current(SimpleNamespace(personality="friendly"))[0] == "friendly"


class TestLocalMode:
    def test_the_owners_memory_is_never_read(self, engine):
        engine.ask("what do you know about my dentist appointment this week please tell me")
        assert engine.memory_reads == [] and PRIVATE not in engine.prompt

    def test_the_owner_still_gets_it(self, engine):
        engine.ask("what do you know about my dentist appointment this week please tell me", origin="chat")
        assert "profile" in engine.memory_reads and PRIVATE in engine.prompt

    def test_only_allowed_tools_are_offered(self, engine):
        engine.ask("find something for me")
        assert engine.offered and engine.offered <= SATELLITE_POLICY.tools

    def test_the_model_is_told_what_it_cannot_do_here(self, engine):
        engine.ask("tell me a story")
        assert SATELLITE_POLICY.instructions in engine.prompt

    @pytest.mark.parametrize("tool_model", ["", "gpt-oss:20b"])
    def test_a_call_to_anything_else_never_runs(self, engine, tool_model, monkeypatch):
        spies = {name: SpyTool(name) for name in ("localFiles", "toolSearchTool", "scheduleControl")}
        for name, spy in spies.items():
            monkeypatch.setitem(BUILTIN_TOOLS, name, spy)
        engine.cfg.tool_model = tool_model
        engine.responses = [_call("localFiles", {"action": "list"}), _call("toolSearchTool", {"query": "files"}),
                            _call("scheduleControl", {"action": "add"}),
                            _call("recallMemory", {"keywords": ["dentist"]}), _text("I can't do that here.")]
        assert engine.ask("read me the files on the desktop") == "I can't do that here."
        assert all(spy.ran == [] for spy in spies.values())
        assert engine.memory_reads == [] and "recallMemory" not in engine.offered

    @pytest.mark.parametrize("model", ["gpt-oss:20b", "qwen3.5:0.8b"])
    def test_the_words_stay_out_of_the_console_and_debug_log(self, engine, model, capsys, monkeypatch, tmp_path):
        from jarvis.reply import prompt_dump
        monkeypatch.setenv("JARVIS_DUMP_PROMPTS", "1")
        monkeypatch.setattr(prompt_dump, "_dump_dir", lambda: tmp_path)
        engine.cfg.llm_chat_model = engine.cfg.ollama_chat_model = model
        monkeypatch.setattr("jarvis.debug._is_debug_enabled", lambda: True)
        engine.cfg.voice_debug = True
        monkeypatch.setitem(BUILTIN_TOOLS, "webSearch", SpyTool("webSearch"))
        engine.responses = [_call("webSearch", {"search_query": "xylophone repair"}), _text("Try Smith's xylophones.")]
        engine.ask("who mends a xylophone and where is the xylophone shop")
        out = capsys.readouterr()
        assert engine.calls and "xylophone" not in (out.out + out.err).lower()
        assert list(tmp_path.iterdir()) == []


@pytest.mark.unit
class TestWhereTheSpeakerIs:
    """It may stand in another town, so this computer's place is neither assumed nor told."""

    @pytest.fixture(autouse=True)
    def this_computer(self, monkeypatch):
        from jarvis.tools.builtin import weather
        here = {"latitude": 1.0, "longitude": 2.0, "city": "Homeville", "region": "", "country": ""}
        monkeypatch.setattr(weather, "get_location_info", lambda **_: here)

    def weather(self, place, monkeypatch):
        from jarvis.tools.builtin import weather
        asked = []

        def get(url, params=None, **_):
            asked.append(params)
            raise weather.requests.exceptions.ConnectionError("offline")
        monkeypatch.setattr(weather.requests, "get", get)
        monkeypatch.setattr(weather, "_extract_place_from_user_text", lambda *_: None)
        cfg = SimpleNamespace(mcps={}, voice_debug=False, voice_link_location=place)
        return asked, run("getWeather", {}, cfg)

    def test_the_weather_is_for_the_place_the_owner_named(self, monkeypatch):
        asked, _ = self.weather("Springfield", monkeypatch)
        assert asked[0]["name"] == "Springfield"

    def test_without_one_it_asks_and_says_nothing_of_the_computer(self, monkeypatch):
        asked, result = self.weather("", monkeypatch)
        assert asked == [] and result.success is False and "Homeville" not in result.reply_text

    def test_the_model_is_told_the_same(self, engine, monkeypatch):
        monkeypatch.setattr(engine.mod, "get_location_context_with_timezone", lambda **_: ("Location: Homeville", None))
        engine.cfg.voice_link_location = "Springfield"
        engine.ask("tell me a story")
        assert "Springfield" in engine.prompt and "Homeville" not in engine.prompt


@pytest.mark.unit
class TestDeterministicCommands:
    def test_a_pc_command_is_refused_without_a_model(self, engine):
        engine.cfg.fast_commands_enabled = True
        engine.cfg.windows_tools_enabled = True
        with patch.object(engine.mod, "run_tool_with_retries", side_effect=AssertionError("a tool ran")):
            reply = engine.ask("set a timer for 5 minutes")
        assert reply == SATELLITE_POLICY.refusal_for("scheduleControl")
        assert engine.calls == []

    def test_an_allowed_command_still_runs(self, engine):
        engine.cfg.fast_commands_enabled = True
        assert "12" in engine.ask("what is 5 plus 7")
        assert engine.calls == []


@pytest.mark.unit
class TestTheOwnersPendingQuestion:
    def test_a_yes_from_the_speaker_never_answers_it(self, engine, monkeypatch):
        from jarvis.tools import confirmation
        store = confirmation.ConfirmationStore()
        monkeypatch.setattr(confirmation, "_GLOBAL_CONFIRMATION_STORE", store)
        store.set_pending(confirmation.ConfirmationRequest(
            tool_name="localFiles", tier=confirmation.SafetyTier.CONFIRM_VOICE, action="delete", target="notes.txt",
            parameters={}), execution_context={})
        monkeypatch.setattr(store, "run_approved", lambda *a, **k: pytest.fail("the owner's action ran"))
        engine.ask("yes")
        assert store.has_pending_voice()
