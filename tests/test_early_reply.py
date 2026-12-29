"""Early voice replies use the ordinary engine, broker and request cancellation."""

import io
import json
import sys
import threading
import time

import pytest

from jarvis import daemon
from jarvis.bridge import modes, runtime
from jarvis.config import load_settings
from jarvis.listening.speaker_verification import Verdict
from jarvis.memory.desktop_referents import get_desktop_referents, live_others, live_referents
from jarvis.reply import engine
from jarvis.routines.journal import get_journal
from jarvis.tools.confirmation import get_confirmation_store
from test_bridge_service_contract import bridge  # noqa: F401
from tests.test_hot_window_input import _create_listener, _install_intent_judge, _make_judgment
from tests.test_judge_worker import hear, until

QUERY = "explain the silver hummingbird"
ANSWER = "A synthetic answer"


@pytest.fixture
def voice(monkeypatch, mock_config, db, dialogue_memory):
    get_desktop_referents().clear()
    get_journal().clear()
    listener, _ = _create_listener()
    listener.cfg, listener.db, listener.dialogue_memory = mock_config, db, dialogue_memory
    mock_config.fast_commands_enabled = False
    mock_config.speaker_verification = "off"
    mock_config.early_cloud_requests = False
    mock_config.wake_word = "jarvis"
    mock_config.wake_aliases = ["jervis"]
    mock_config.wake_fuzzy_ratio = .78
    mock_config.stop_commands = ["stop"]
    listener.state_manager.voice_collect_seconds = 0
    listener.started = threading.Event()
    listener.release = threading.Event()
    listener.verdict = _make_judgment(query=QUERY)

    def judge(**kwargs):
        listener.started.set()
        listener.release.wait(4)
        if isinstance(listener.verdict, Exception):
            raise listener.verdict
        return listener.verdict

    _install_intent_judge(listener, None).judge.side_effect = judge
    monkeypatch.setattr(engine, "_foreground_window", lambda *_: None)
    monkeypatch.setattr(modes, "active_mode", lambda: modes.LOCAL)
    try:
        yield listener
    finally:
        listener.release.set()
        listener.stop()
        until(listener, lambda: not daemon.is_query_running())


@pytest.fixture
def cloud(bridge, voice, monkeypatch):
    monkeypatch.setattr(modes, "active_mode", lambda: bridge.service.mode)
    monkeypatch.setattr(runtime, "get_service", lambda: bridge.service)
    if bridge.service.mode == "api":
        voice.cfg.api_base_url = bridge.server.url
    bridge.script = lambda model: model.answer("completed", ANSWER)
    return bridge


def ask(voice, text="Jarvis, " + QUERY, **kwargs):
    hear(voice, text, **kwargs)
    assert voice.started.wait(1)


def unchanged(voice):
    assert not voice.tts.speak.called
    assert voice.dialogue_memory.all_messages() == []
    assert not get_confirmation_store().has_pending_voice()
    assert not get_journal().recent(60)
    assert not live_referents(voice.cfg) and not live_others(voice.cfg)


@pytest.mark.parametrize("mode", [modes.LOCAL, *modes.CLOUD_MODES])
@pytest.mark.parametrize("origin", ["chat", "phone"])
def test_default_judgement_leaves_typed_requests_free(voice, monkeypatch, mode, origin):
    monkeypatch.setattr(daemon, "_global_cfg", voice.cfg)
    monkeypatch.setattr(daemon, "_global_db", voice.db)
    monkeypatch.setattr(daemon, "_global_dialogue_memory", voice.dialogue_memory)
    monkeypatch.setattr(daemon, "is_stop_requested", lambda: False)
    monkeypatch.setattr(modes, "active_mode", lambda: mode)
    original = engine.run_reply_engine

    def reply(*args, **kwargs):
        if kwargs.get("quiet"):
            return ANSWER
        return original(*args, **kwargs)

    monkeypatch.setattr(engine, "run_reply_engine", reply)
    ask(voice)
    time.sleep(.04)
    outcomes = []
    daemon.submit_text_query("typed question", origin=origin, on_complete=outcomes.append,
                             on_busy=lambda: outcomes.append("busy"))
    until(voice, lambda: bool(outcomes), .5)
    assert outcomes == [ANSWER]


@pytest.mark.parametrize("enabled", [False, True])
def test_local_waits_for_judgement_even_when_cloud_opted_in(voice, monkeypatch, enabled):
    voice.cfg.early_cloud_requests = enabled
    calls = []
    monkeypatch.setattr(engine, "select_tools", lambda **kwargs: calls.append(kwargs["query"]) or [])
    monkeypatch.setattr(engine, "plan_query", lambda **kw: ["Reply to the user."])
    monkeypatch.setattr(engine, "chat_with_messages", lambda *a, **kw: {"message": {"content": ANSWER}})
    ask(voice, "Jervis, " + QUERY)
    time.sleep(.04)
    assert not daemon.is_query_running()
    assert not calls
    unchanged(voice)
    voice.release.set()
    until(voice, lambda: voice.tts.speak.called)
    assert calls == [QUERY]
    assert voice.tts.speak.call_args.args[0] == ANSWER


def test_default_cloud_waits_and_sends_only_final_text(voice, cloud):
    ask(voice)
    time.sleep(.04)
    assert not daemon.is_query_running()
    assert not cloud.models
    unchanged(voice)
    voice.release.set()
    until(voice, lambda: voice.tts.speak.called)
    assert [m.request["utterance"] for m in cloud.models] == [QUERY]


@pytest.mark.parametrize("approve", [True, False])
def test_cloud_tool_waits_for_approval_and_rejection_discards_the_first_turn(voice, cloud, approve, monkeypatch):
    voice.cfg.early_cloud_requests = True
    output = io.StringIO()
    output.isatty = lambda: True
    monkeypatch.setattr(sys, "stdout", output)
    voice.verdict = _make_judgment(directed=approve, query=QUERY if approve else "")
    if not approve:
        voice.state_manager.voice_collect_seconds = 30

    def answer(model):
        model.execute("one", {})
        model.answer("completed", ANSWER)

    cloud.script = answer
    ask(voice)
    until(voice, lambda: bool(cloud.models), 1)
    time.sleep(.06)
    assert not cloud.executor.calls
    unchanged(voice)
    assert output.getvalue().count(f'📝 Heard: "Jarvis, {QUERY}"') == 1
    assert "Working on it" not in output.getvalue() and ANSWER not in output.getvalue()
    voice.release.set()
    if approve:
        until(voice, lambda: voice.tts.speak.called)
        assert [call[0] for call in cloud.executor.calls] == ["one"]
        assert voice.tts.speak.call_args.args[0] == ANSWER
    else:
        until(voice, lambda: not daemon.is_query_running() and not cloud.service.is_busy(), .3)
        assert not cloud.executor.calls
        assert voice.state_manager.get_pending_query() == QUERY
        assert cloud.service.broker.request_of(cloud.models[0].request_id) is None
        unchanged(voice)
        voice.state_manager.voice_collect_seconds = 0
        until(voice, lambda: voice.tts.speak.called)
        assert [m.request["utterance"] for m in cloud.models] == [QUERY, QUERY]
        assert [call[0] for call in cloud.executor.calls] == ["one"]


def test_fast_cloud_answer_cannot_escape_before_collection_finishes(voice, cloud, capsys):
    voice.cfg.early_cloud_requests = True
    voice.state_manager.voice_collect_seconds = 30
    ask(voice)
    until(voice, lambda: bool(cloud.models), 1)
    voice.release.set()
    until(voice, voice.state_manager.is_collecting)
    time.sleep(.04)
    unchanged(voice)
    assert ANSWER not in capsys.readouterr().out
    voice.state_manager.voice_collect_seconds = 0
    until(voice, lambda: voice.tts.speak.called)
    assert voice.tts.speak.call_args.args[0] == ANSWER
    assert len(cloud.models) == 1


@pytest.mark.parametrize("outcome", ["edit", "timeout", "continued"])
def test_stale_preparation_is_dropped(voice, cloud, outcome):
    voice.cfg.early_cloud_requests = True
    ask(voice)
    until(voice, lambda: bool(cloud.models), 1)
    expected = QUERY
    if outcome == "edit":
        expected = QUERY.capitalize() + "?"
        voice.verdict = _make_judgment(query=expected)
    elif outcome == "timeout":
        voice.verdict = TimeoutError()
    else:
        hear(voice, "in winter")
        expected += " in winter"
        until(voice, lambda: not daemon.is_query_running(), .3)
    voice.release.set()
    until(voice, lambda: voice.tts.speak.called)
    assert [m.request["utterance"] for m in cloud.models] == [QUERY, expected]
    assert [m["content"] for m in voice.dialogue_memory.all_messages()] == [expected, ANSWER]


def test_expired_tool_cannot_run_on_late_approval(voice, cloud):
    voice.cfg.early_cloud_requests = True
    cloud.script = lambda model: model.execute("one", {})
    ask(voice)
    until(voice, lambda: bool(cloud.models), 1)
    cloud.now += 1000
    voice.release.set()
    until(voice, lambda: voice.tts.speak.called)
    assert not cloud.executor.calls


@pytest.mark.parametrize("case", ["hot", "speaking", "collection", "stop", "unknown", "rejected",
                                  "middle", "fast", "bare", "fuzzy", "backlog"])
def test_ineligible_speech_cannot_start_an_early_reply(voice, cloud, monkeypatch, case):
    voice.cfg.early_cloud_requests = True
    text = "jarvis " + QUERY
    verdict = Verdict.UNKNOWN
    if case == "hot":
        voice.state_manager.schedule_hot_window_activation()
        text = QUERY
    elif case == "speaking":
        voice.tts.is_speaking.return_value = True
    elif case == "collection":
        voice.state_manager.start_collection("start")
    elif case == "stop":
        text = "jarvis stop"
    elif case in ("unknown", "rejected"):
        voice.cfg.speaker_verification = "strict"
        verdict = Verdict.OTHER if case == "rejected" else Verdict.UNKNOWN
    elif case == "middle":
        text = "earlier jarvis " + QUERY
    elif case == "fast":
        voice.cfg.fast_commands_enabled = True
        text = "jarvis what time is it"
    elif case == "backlog":
        voice._transcription_jobs_q.put(object())
    elif case == "bare":
        text = "jarvis"
    elif case == "fuzzy":
        text = "jarvas " + QUERY
    dispatched = []
    monkeypatch.setattr(voice, "_dispatch_query", dispatched.append)
    hear(voice, text, verdict=verdict)
    time.sleep(.04)
    assert not daemon.is_query_running()
    assert not cloud.models
    assert bool(dispatched) == (case == "fast")


def test_only_explicit_boolean_opts_in(tmp_path, monkeypatch):
    from desktop_app.settings_window import FIELD_METADATA

    path = tmp_path / "config.json"
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
    for value in (None, "true", 1, False, True):
        path.write_text(json.dumps({} if value is None else {"early_cloud_requests": value}))
        assert load_settings().early_cloud_requests is (value is True)
    field = next(f for f in FIELD_METADATA if f.key == "early_cloud_requests")
    assert field.field_type == "bool" and field.category == "assistant"
    warning = field.description.lower()
    assert all(word in warning for word in ("stop", "provider", "allowance", "money"))


@pytest.mark.parametrize("reason", ["manual", "dictation", "voice", "stop"])
def test_preparation_during_collection_is_cancelled(voice, cloud, reason):
    voice.cfg.early_cloud_requests = True
    voice.state_manager.voice_collect_seconds = 30
    ask(voice)
    until(voice, lambda: bool(cloud.models))
    voice.release.set()
    until(voice, voice.state_manager.is_collecting)
    if reason == "manual":
        voice.toggle_manual_wake()
    elif reason == "dictation":
        voice._dictation_active = True
        voice._dictation_active = False
    elif reason == "voice":
        voice.is_speech_active = True
    else:
        hear(voice, "jarvis stop")
    until(voice, lambda: not daemon.is_query_running(), .3)
    unchanged(voice)


def test_verified_owner_can_prepare(voice, cloud):
    voice.cfg.early_cloud_requests = True
    voice.cfg.speaker_verification = "strict"
    ask(voice, verdict=Verdict.OWNER)
    until(voice, lambda: bool(cloud.models))
    unchanged(voice)


def test_default_cloud_waits_for_wake_fallback_and_collection(voice, cloud):
    voice.state_manager.voice_collect_seconds = 30
    voice.verdict = _make_judgment(directed=False)
    ask(voice)
    voice.release.set()
    until(voice, voice.state_manager.is_collecting)
    assert not cloud.models
    unchanged(voice)
    assert voice.state_manager.get_pending_query() == QUERY
    voice.state_manager.voice_collect_seconds = 0
    until(voice, lambda: voice.tts.speak.called)
    assert [m.request["utterance"] for m in cloud.models] == [QUERY]


def test_shared_local_server_keeps_the_judge_first(voice, monkeypatch):
    from jarvis.bridge.tools import BridgeOutcome
    from types import SimpleNamespace

    sent = threading.Event()

    def send(*args, **kwargs):
        sent.set()
        return BridgeOutcome("reply", ANSWER)

    service = SimpleNamespace(mode="api", run_request=send, is_busy=lambda: False)
    monkeypatch.setattr(modes, "active_mode", lambda: "api")
    monkeypatch.setattr(runtime, "get_service", lambda: service)
    voice.cfg.api_base_url = "http://127.0.0.1:11434/v1"
    voice.cfg.ollama_base_url = "http://localhost:11434"
    voice.cfg.early_cloud_requests = True
    ask(voice)
    assert not sent.wait(.05)
    assert not daemon.is_query_running()
    voice.release.set()
    until(voice, sent.is_set)


def test_satellite_uses_ordinary_approved_path(voice, cloud):
    voice.cfg.early_cloud_requests = True
    reply = engine.run_reply_engine(voice.db, voice.cfg, None, QUERY, voice.dialogue_memory,
                                    origin="satellite", quiet=True)
    assert reply == ANSWER
    assert len(cloud.models) == 1
    assert not voice.started.is_set()
    assert not voice.tts.speak.called


def test_provider_cancellation_during_judgement_does_not_leave_a_busy_reply(voice, cloud):
    from jarvis.bridge import runtime

    voice.cfg.early_cloud_requests = True
    ask(voice)
    until(voice, lambda: bool(cloud.models))
    runtime.cancel_active_request("stop")
    until(voice, lambda: not cloud.service.is_busy())
    time.sleep(.04)
    voice.release.set()
    until(voice, lambda: not voice._speech_pending() and not voice._reply_active(), .5)
    unchanged(voice)


def test_bridge_deadline_during_judgement_refuses_tools(voice, cloud, monkeypatch):
    voice.cfg.early_cloud_requests = True
    cloud.script = lambda model: model.execute("one", {})
    ask(voice)
    until(voice, lambda: bool(cloud.models))
    monkeypatch.setattr(cloud.service.broker, "_clock", lambda: float("inf"))
    until(voice, lambda: not cloud.service.is_busy(), .5)
    unchanged(voice)
    voice.release.set()
    until(voice, lambda: voice.tts.speak.called)
    assert not cloud.executor.calls


@pytest.mark.parametrize("window", ["collection", "hot"])
def test_manual_toggle_closes_the_window_even_during_judgement(voice, window, monkeypatch):
    dispatched = []
    monkeypatch.setattr(voice, "_dispatch_query", dispatched.append)
    if window == "collection":
        voice.state_manager.start_collection("first half")
        ask(voice)
    else:
        voice.state_manager.schedule_hot_window_activation()
        until(voice, voice.state_manager.is_hot_window_active)
        ask(voice, QUERY)
    voice.toggle_manual_wake()
    voice._check_query_timeout()
    voice.release.set()
    until(voice, lambda: not voice._speech_pending())
    assert not voice.state_manager.is_hot_window_active()
    assert not voice.state_manager.is_collecting()
    assert not dispatched


@pytest.mark.parametrize("query", [QUERY, QUERY.title()])
def test_listener_deadline_reuses_an_identical_opted_in_request(voice, cloud, query):
    voice.cfg.early_cloud_requests = True
    ask(voice, "Jarvis, " + query)
    until(voice, lambda: voice.tts.speak.called, 2)
    assert [model.request["utterance"] for model in cloud.models] == [query]
    assert voice.tts.speak.call_args.args[0] == ANSWER
