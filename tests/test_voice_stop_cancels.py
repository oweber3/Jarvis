"""A recognised stop releases the real shared query lock, including during a blocked model read."""
import threading
import time

import pytest

from jarvis import daemon
from jarvis.bridge import modes, runtime
from jarvis.reply import engine
from tests.test_hot_window_input import _create_listener
from tests.test_listener_while_replying import _hear, _wait_until
from test_bridge_service_contract import bridge  # noqa: F401
from test_llm_streaming_contract import LocalModel


QUERY = "tell me about the weather on the day we discussed"


@pytest.fixture
def listener(mock_config, db, dialogue_memory, monkeypatch):
    obj, _ = _create_listener()
    obj.cfg = mock_config
    obj.db, obj.dialogue_memory = db, dialogue_memory
    mock_config.fast_commands_enabled = False
    mock_config.location_enabled = False
    mock_config.tool_selection_strategy = "llm"
    mock_config.llm_chat_model = "gemma4:e2b"
    mock_config.memory_digest_enabled = True
    monkeypatch.setattr(engine, "_foreground_window", lambda *_: None)
    monkeypatch.setattr(modes, "active_mode", lambda: modes.LOCAL)
    monkeypatch.setattr(daemon, "_global_cfg", mock_config)
    monkeypatch.setattr(daemon, "_global_db", db)
    monkeypatch.setattr(daemon, "_global_dialogue_memory", dialogue_memory)
    monkeypatch.setattr(daemon, "_global_stop_requested", False)
    yield obj
    obj.stop()
    assert _wait_until(lambda: not daemon.is_query_running(), 5)


def stop_and_check(listener, stage, origin="voice"):
    assert daemon.is_query_running()
    start = time.monotonic()
    if origin == "voice":
        _hear(listener, "jarvis stop")
    else:
        daemon.cancel_active_chat_query()
    assert _wait_until(lambda: not daemon.is_query_running(), 1)
    elapsed = time.monotonic() - start
    print(f"⏱️ {origin} {stage} {elapsed * 1000:.1f} ms")
    assert elapsed < 1
    assert _wait_until(lambda: not listener._pending_replies)
    assert listener.dialogue_memory.all_messages() == []
    assert not listener.tts.speak.called


@pytest.fixture(params=["ollama", "openai_compatible"])
def blocked_model(listener, request):
    model = LocalModel(ollama=request.param == "ollama")
    model.stall = "headers" if model.ollama else "body"
    listener.cfg.llm_provider = request.param
    listener.cfg.ollama_base_url = f"http://127.0.0.1:{model.httpd.server_port}"
    listener.cfg.llm_base_url = listener.cfg.ollama_base_url + "/v1"
    thread = threading.Thread(target=model.httpd.serve_forever, args=(0.01,))
    thread.start()
    try:
        yield model
    finally:
        model.httpd.shutdown()
        model.httpd.server_close()
        thread.join()


@pytest.mark.parametrize("stage", ["router", "planner", "resolver", "extraction", "digest", "embedding",
                                   "chat", "tool-model"])
def test_stop_during_model_read(listener, blocked_model, monkeypatch, stage):
    # Only the stage under test reaches the loopback server.
    if stage != "router":
        monkeypatch.setattr(engine, "select_tools", lambda **_: ["getWeather", "stop"])
    if stage != "planner":
        plan = ["Reply to the user."]
        if stage == "resolver":
            plan.insert(0, "getWeather location='<place>'")
        if stage in ("extraction", "embedding", "digest"):
            plan.insert(0, "searchMemory topic='weather'")
        monkeypatch.setattr(engine, "plan_query", lambda **_: plan)
    if stage in ("digest", "embedding"):
        monkeypatch.setattr(engine, "extract_search_params_for_memory",
                            lambda *a, **kw: {"keywords": ["weather"]})
        listener.cfg.embedding_model = "test"
    if stage == "digest":
        monkeypatch.setattr(engine, "_recall_memory", lambda *a: (["forecast " * 100], []))
    if stage == "tool-model":
        listener.cfg.tool_model = "tool-model"
    listener._dispatch_query(QUERY)
    assert blocked_model.waiting.wait(3)
    path, body = blocked_model.requests[0]
    assert ("embeddings" in path) == (stage == "embedding")
    assert bool(body.get("stream")) == (stage in ("chat", "tool-model"))
    if stage == "tool-model":
        assert body["model"] == listener.cfg.tool_model
    stop_and_check(listener, stage)
    assert blocked_model.disconnected.wait(0.5)
    assert len(blocked_model.requests) == 1


@pytest.mark.parametrize("origin", ["chat", "phone"])
def test_text_stop_during_router(listener, blocked_model, origin):
    replies = []
    daemon.submit_text_query(QUERY, origin=origin, on_complete=replies.append)
    assert blocked_model.waiting.wait(3)
    stop_and_check(listener, "router", origin)
    assert blocked_model.disconnected.wait(0.5)
    assert _wait_until(lambda: replies == [None])


@pytest.mark.parametrize("stage", ["preflight", "active"])
@pytest.mark.parametrize("origin", ["voice", "chat", "phone"])
def test_stop_during_bridge_request(listener, monkeypatch, bridge, stage, origin):
    mode = bridge.service.mode
    bridge.gate.stage = stage
    bridge.script = lambda model: bridge.gate.pause("active")
    monkeypatch.setattr(modes, "active_mode", lambda: mode)
    monkeypatch.setattr(runtime, "get_service", lambda: bridge.service)
    replies = []
    if origin == "voice":
        listener._dispatch_query(QUERY)
    else:
        daemon.submit_text_query(QUERY, origin=origin, on_complete=replies.append)
    assert bridge.gate.entered.wait(3)
    stop_and_check(listener, f"{mode}-{stage}", origin)
    assert not bridge.service.is_busy()
    if stage == "active":
        assert bridge.interrupted.wait(2)
    if origin != "voice":
        assert _wait_until(lambda: replies == [None])


def test_dispatch_after_shutdown_cannot_restart_the_worker(listener, monkeypatch):
    started = threading.Event()
    monkeypatch.setattr(engine, "run_reply_engine", lambda *a, **kw: started.set())
    listener.stop()
    listener._dispatch_query(QUERY)
    assert not started.wait(0.05)


def test_stop_before_bridge_submission_never_starts_a_turn(listener, monkeypatch, bridge):
    from jarvis.bridge import adapter

    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(modes, "active_mode", lambda: bridge.service.mode)
    monkeypatch.setattr(runtime, "get_service", lambda: bridge.service)

    def desktop(*args):
        entered.set()
        release.wait(3)
        return {}

    monkeypatch.setattr(adapter, "build_desktop_context", desktop)
    try:
        listener._dispatch_query(QUERY)
        assert entered.wait(2)
        _hear(listener, "jarvis stop")
        release.set()
        assert _wait_until(lambda: not daemon.is_query_running(), 1)
        assert not bridge.models
        assert not listener.dialogue_memory.all_messages()
    finally:
        release.set()


def test_stop_of_old_text_request_cannot_cancel_a_new_bridge_turn(listener, monkeypatch):
    # Hold the Stop caller immediately after it wakes the old request.
    signalled, resume = threading.Event(), threading.Event()

    class PausedStop(threading.Event):
        def set(self):
            super().set()
            signalled.set()
            resume.wait(4)

    first, second = threading.Event(), threading.Event()
    gate = threading.Event()
    replies = []
    from jarvis.reply.cancellation import current_cancel

    def ask(**kwargs):
        if kwargs["text"] == "old":
            first.set()
            current_cancel().wait(4)
            return None
        second.set()
        gate.wait(4)
        return "new answer"

    def cancel(_):
        if second.is_set():
            replies.append("new turn cancelled")

    monkeypatch.setattr(engine, "run_reply_engine", ask)
    monkeypatch.setattr(runtime, "cancel_active_request", cancel)
    daemon.submit_text_query("old", cancel_event=PausedStop())
    assert first.wait(2)
    worker = threading.Thread(target=daemon.cancel_active_chat_query)
    worker.start()
    try:
        assert signalled.wait(2)
        assert _wait_until(lambda: not daemon.is_query_running(), 1)
        daemon.submit_text_query("new", on_complete=replies.append)
        assert second.wait(2)
    finally:
        resume.set()
        worker.join(2)
        gate.set()
    assert _wait_until(lambda: "new answer" in replies)
    assert replies == ["new answer"]


def test_stop_during_an_action_keeps_its_outcome_and_silences_the_reply(listener, monkeypatch):
    from jarvis.fastpath.matcher import FastMatch
    from jarvis.memory.desktop_referents import get_desktop_referents
    from jarvis.routines.journal import get_journal
    from jarvis.tools.registry import BUILTIN_TOOLS
    from routine_fakes import FakeTool, Gate

    finish = Gate()
    records = get_desktop_referents()

    def action(args):
        result = finish(args)
        records.record_device("test device", "example", "changed")
        return result

    tool = FakeTool("example", behaviour=action)
    monkeypatch.setitem(BUILTIN_TOOLS, tool.name, tool)
    match = FastMatch("example", "example", "example", {})
    monkeypatch.setattr("jarvis.fastpath.dispatcher.match_command", lambda *a, **kw: match)
    try:
        listener._dispatch_query(QUERY)
        assert finish.entered.wait(2)
        _hear(listener, "jarvis stop")
        assert _wait_until(lambda: not daemon.is_query_running(), 1)
        monkeypatch.setattr(engine, "run_reply_engine", lambda *a, **kw: "next answer")
        replies = []
        daemon.submit_text_query("next", on_complete=replies.append)
        assert _wait_until(lambda: replies == ["next answer"], 1)
        finish.release.set()
        assert _wait_until(lambda: get_journal().recent(60))
        assert _wait_until(lambda: not listener._pending_replies)
        assert not listener.tts.speak.called
        assert not listener.dialogue_memory.all_messages()
        assert tool.calls == [{}]
        assert [entry.tool for entry in get_journal().recent(60)] == ["example"]
        assert any(record.tool == "example" for record in records.others(60))
    finally:
        finish.release.set()
        records.clear()


def test_a_late_judge_stop_does_not_interrupt_new_speech():
    from tests.test_hot_window_input import _install_intent_judge, _make_judgment
    from tests.test_spoken_stop import _hear_captured_during_tts, _speaking_listener

    listener, tts = _speaking_listener("first answer")
    judge = _install_intent_judge(listener, _make_judgment())

    def late_stop(**kwargs):
        listener._speak_reply("second answer")
        return _make_judgment(directed=True, stop=True)

    judge.judge.side_effect = late_stop
    try:
        _hear_captured_during_tts(listener, "please stop", started_ago=0.8, ended_ago=0.1)
        assert judge.judge.called
        assert not tts.interrupt.called
    finally:
        listener.stop()


def test_chat_stop_leaves_a_local_voice_request_alone(listener, blocked_model):
    listener._dispatch_query(QUERY)
    assert blocked_model.waiting.wait(3)
    daemon.cancel_active_chat_query()
    assert not blocked_model.disconnected.wait(0.1)
    stop_and_check(listener, "isolated voice")


def test_stop_does_not_wait_for_the_voice_to_load(listener, monkeypatch):
    from jarvis.output.tts import PiperTTS

    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
    spoken = []
    tts = PiperTTS(enabled=True)
    listener.tts = tts

    def load():
        entered.set()
        release.wait(3)

    monkeypatch.setattr(tts, "_prepare", load)
    monkeypatch.setattr(tts, "_speak_once", spoken.append)
    monkeypatch.setattr(engine, "run_reply_engine", lambda *a, **kw: "reply")
    listener._dispatch_query(QUERY)
    assert entered.wait(2)

    def stop():
        listener.toggle_manual_wake()
        stopped.set()

    worker = threading.Thread(target=stop)
    worker.start()
    try:
        assert stopped.wait(0.5)
    finally:
        release.set()
        worker.join(2)
        assert _wait_until(lambda: not listener._pending_replies)
        tts.stop()
    assert not spoken


def test_spoken_stop_preserves_an_unrelated_confirmation(listener, blocked_model):
    from jarvis.tools.confirmation import ConfirmationRequest, SafetyTier, get_confirmation_store

    listener._dispatch_query(QUERY)
    assert blocked_model.waiting.wait(3)
    store = get_confirmation_store()
    unrelated = ConfirmationRequest("example", SafetyTier.CONFIRM_VOICE, "change", "setting", {})
    store.set_pending(unrelated, {"request_ref": "another request"})
    try:
        stop_and_check(listener, "unrelated confirmation")
        assert store.pending_for_ref("another request") is not None
    finally:
        store.discard_pending(unrelated.id)


def test_stop_while_the_question_is_spoken_leaves_nothing_to_approve(listener, monkeypatch):
    from jarvis.fastpath.matcher import FastMatch
    from jarvis.tools.confirmation import SafetyTier, get_confirmation_store
    from jarvis.tools.registry import BUILTIN_TOOLS
    from routine_fakes import FakeTool

    tool = FakeTool("example", tier=SafetyTier.CONFIRM_VOICE)
    monkeypatch.setitem(BUILTIN_TOOLS, tool.name, tool)
    match = FastMatch("example", "example", "example", {})
    monkeypatch.setattr("jarvis.fastpath.dispatcher.match_command", lambda *a, **kw: match)
    store = get_confirmation_store()
    try:
        listener._dispatch_query(QUERY)
        assert _wait_until(lambda: listener.tts.speak.called)
        assert store.has_pending_voice()
        listener.tts.is_speaking.return_value = True
        listener.toggle_manual_wake()
        assert not store.has_pending_voice()
        assert not tool.calls
    finally:
        store.clear_pending()


def test_completion_during_stop_detection_cannot_cancel_the_next_voice_request(listener, monkeypatch):
    entered, finish = threading.Event(), threading.Event()
    next_entered, next_finish = threading.Event(), threading.Event()

    def generate(db, cfg, tts, query, *args, **kw):
        if query == "first":
            entered.set()
            finish.wait(3)
            return None
        next_entered.set()
        next_finish.wait(3)
        return "next answer"

    recognise = listener._is_bare_stop

    def delayed(text):
        finish.set()
        assert _wait_until(lambda: not listener._pending_replies)
        listener._dispatch_query("next")
        assert next_entered.wait(2)
        return recognise(text)

    monkeypatch.setattr(engine, "run_reply_engine", generate)
    monkeypatch.setattr(listener, "_is_bare_stop", delayed)
    listener._dispatch_query("first")
    assert entered.wait(2)
    try:
        _hear(listener, "jarvis stop")
    finally:
        finish.set()
        next_finish.set()
    assert _wait_until(lambda: not listener._pending_replies)
    assert [call.args[0] for call in listener.tts.speak.call_args_list] == ["next answer"]
