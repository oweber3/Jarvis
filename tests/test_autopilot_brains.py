"""The model behind Autopilot: which one is used, what it is started with, and how an answer is taken and dropped."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

from jarvis.autopilot import brains
from jarvis.autopilot.brains import BrainError
from jarvis.llm.errors import RequestCancelled
from tests.claude_bridge_fakes import FakeSession
from tests.codex_bridge_fakes import FakeAppServer

ANSWER = '{"kind": "say", "say": "Hello."}'


def cfg(**more):
    return SimpleNamespace(**{
        "llm_provider": "ollama", "llm_base_url": "http://127.0.0.1:11434", "ollama_base_url": "http://127.0.0.1:11434",
        "llm_chat_model": "m", "ollama_chat_model": "m", "fast_model": "", "autopilot_brain": "follow",
        "autopilot_local_model": "", "autopilot_codex_model": "codex-model", "autopilot_codex_effort": "low",
        "autopilot_codex_fast": False, "autopilot_claude_model": "claude-model", "autopilot_claude_effort": "low",
        "autopilot_share_with_cloud": True, "codex_enabled": True, "claude_enabled": True, **more})


@pytest.fixture(autouse=True)
def _directory(tmp_path, monkeypatch):
    monkeypatch.setattr(brains, "_runtime_dir", lambda: tmp_path)


def wait(predicate):
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert predicate()


# -- choosing --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("which", ["codex", "claude"])
def test_a_cloud_model_needs_its_provider_and_the_consent_to_share_the_screen(which):
    assert brains.create(cfg(), which).name
    with pytest.raises(BrainError, match="Settings"):
        brains.create(cfg(**{f"{which}_enabled": False}), which)
    for consent in (False, "yes", None):
        with pytest.raises(BrainError, match="your screen"):
            brains.create(cfg(autopilot_share_with_cloud=consent), which)


@pytest.mark.parametrize("url,model,here", [
    ("http://localhost:11434", "qwen3.5:4b", True), ("http://127.0.0.1:11434", "m", True),
    ("https://models.example.com", "m", False), ("http://192.168.1.20:11434", "m", False),
    ("http://localhost:11434", "gpt-oss:20b-cloud", False), ("http://localhost:11434", "glm:cloud", False)])
@pytest.mark.parametrize("provider", ["ollama", "openai_compatible"])
def test_a_model_that_is_not_on_this_pc_counts_as_sharing(provider, url, model, here):
    settings = cfg(llm_provider=provider, llm_base_url=url, ollama_base_url=url, autopilot_local_model=model,
                   autopilot_share_with_cloud=False)
    if here:
        assert brains.create(settings, "local").name == ""
    else:
        with pytest.raises(BrainError, match="your screen"):
            brains.create(settings, "local")


def test_an_api_connection_needs_to_be_set_up_and_shared():
    with pytest.raises(BrainError, match="not set up"):
        brains.create(cfg(api_enabled=False, api_base_url="https://api.example.com/v1", api_model="m"), "api")


def test_a_removed_or_replaced_api_key_counts_from_the_next_request(monkeypatch):
    from contextlib import contextmanager

    import requests

    from jarvis import api_connection
    from jarvis.llm import backend as transport

    saved, sent = ["first"], []

    @contextmanager
    def post(_url, _payload, headers, *_):
        sent.append(headers.get("Authorization"))
        raise requests.ConnectionError()
        yield
    monkeypatch.setattr(api_connection, "read_key", lambda _address: saved[0])
    monkeypatch.setattr(transport, "_post", post)
    brain = brains.create(cfg(api_enabled=True, api_base_url="https://api.example.com/v1", api_model="m"), "api")
    for key, said in (("first", "connect"), ("second", "connect"), ("", "key")):
        saved[0] = key
        with pytest.raises(BrainError, match=said):
            brain.ask("s", "the screen", cancel=threading.Event())
    assert sent == ["Bearer first", "Bearer second"], "nothing goes out without a saved key"


# -- a chat server ---------------------------------------------------------------------------------------------

class Backend:
    def __init__(self, sees=True):
        self.sees, self.calls = sees, []

    def supports_images(self, _model):
        return self.sees

    def chat_cancellable(self, model, messages, cancel, **options):
        self.calls.append((messages, options))
        return {"message": {"content": ANSWER}}


def test_a_model_that_cannot_see_gets_no_picture():
    for sees in (True, False):
        backend = Backend(sees)
        assert brains.ChatBrain(backend, "m").ask("s", "t", image="abc") == ANSWER
        assert ("images" in backend.calls[0][0][-1]) is sees


def test_a_model_that_gives_nothing_under_a_schema_is_asked_without_one_from_then_on():
    class Picky(Backend):
        def chat_cancellable(self, model, messages, cancel, **options):
            answer = super().chat_cancellable(model, messages, cancel, **options)
            return {"message": {"content": ""}} if "format" in options["extra_options"] else answer
    backend = Picky()
    brain = brains.ChatBrain(backend, "m", structured=True)
    assert brain.ask("s", "t", schema={"type": "object"}) == ANSWER
    assert brain.ask("s", "t", schema={"type": "object"}) == ANSWER
    assert len(backend.calls) == 3


# -- Claude ----------------------------------------------------------------------------------------------------

class Claude:
    """Session factory; ``script(session, turn)`` runs for each message."""

    def __init__(self, script=None):
        self.sessions, self.started = [], []
        self.start_error, self.no_init, self.models = None, False, []
        self.script = lambda turn: (script or self.answer)(turn)

    @staticmethod
    def answer(turn):
        stream(turn.session, ANSWER)
        turn.result(text=ANSWER)

    def __call__(self, session_id, args):
        self.sessions.append(FakeSession(self, session_id, args))
        return self.sessions[-1]


def stream(session, text):
    session.message({"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": text}}})


def claude(factory, **more):
    return brains.ClaudeBrain(cfg(**more), factory, sign_in=lambda: None)


def test_claude_gets_the_chosen_model_and_effort_and_no_tool(tmp_path):
    factory = Claude()
    brain = claude(factory)
    assert brain.ask("Be brief.", "the screen", image="abc") == ANSWER
    session = factory.sessions[0]
    assert session.arg("--model") == "claude-model" and session.arg("--effort") == "low"
    assert session.arg("--tools") == "" and session.arg("--setting-sources") == ""
    assert "--no-session-persistence" in session.args
    assert session.user_texts == ["the screen"] and session.user_images == [[("image/jpeg", "abc")]]
    assert list(tmp_path.iterdir()) == [], "nothing is left on disk"
    brain.close()


def claude_turn_that_fails_late():
    def script(turn):
        stream(turn.session, ANSWER)
        turn.result(text="limit", subtype="error", is_error=True, api_status=429)
    return claude(Claude(script))


def codex_turn_that_fails_late():
    def script(model):
        model.server.notify("item/agentMessage/delta",
                            {"threadId": model.thread_id, "turnId": model.turn_id, "delta": ANSWER})
        model.say(ANSWER)
        model.finish("failed")
    return codex(script)[0]


@pytest.mark.parametrize("make", [claude_turn_that_fails_late, codex_turn_that_fails_late])
def test_an_answer_whose_turn_then_fails_is_not_used(make):
    brain = make()
    for _ in range(2):  # and what is left of the failed turn never answers the next message
        with pytest.raises(BrainError):
            brain.ask("s", "one")
    brain.close()


def test_a_cancelled_request_is_interrupted_and_the_next_one_is_answered():
    first = threading.Event()

    def script(turn):
        if turn.text != "one":
            Claude.answer(turn)
        else:
            first.set()
            turn.finished.wait(3)
    factory = Claude(script)
    brain, stop = claude(factory), threading.Event()
    threading.Thread(target=lambda: (first.wait(3), stop.set()), daemon=True).start()
    with pytest.raises(RequestCancelled):
        brain.ask("s", "one", cancel=stop)
    assert "interrupt" in factory.sessions[0].controls
    assert brain.ask("s", "two") == ANSWER
    brain.close()


def test_a_session_is_replaced_before_old_screens_pile_up_and_the_next_is_already_open():
    factory = Claude()
    brain = claude(factory)
    for number in range(brains.MAX_TURNS):
        brain.ask("s", f"screen {number}")
    wait(lambda: len(factory.started) == 2)
    assert len(factory.sessions[0].user_texts) == brains.MAX_TURNS
    brain.ask("s", "the next")
    assert factory.sessions[1].user_texts == ["the next"]
    wait(lambda: not factory.sessions[0].alive)
    brain.close()


def test_a_session_that_died_is_opened_again_for_the_next_message():
    factory = Claude()
    brain = claude(factory)
    brain.ask("s", "one")
    factory.sessions[0].die()
    assert brain.ask("s", "two") == ANSWER and len(factory.sessions) == 2
    brain.close()


def test_a_failed_turn_is_said_and_no_other_model_stands_in():
    factory = Claude(lambda turn: turn.result(text="limit", subtype="error", is_error=True, api_status=429))
    brain = claude(factory)
    with pytest.raises(BrainError):
        brain.ask("s", "one")
    assert len(factory.sessions[0].user_texts) == 1
    brain.close()


def test_a_claude_that_is_not_signed_in_is_not_ready():
    with pytest.raises(BrainError):
        brains.ClaudeBrain(cfg(), Claude(), sign_in=lambda: "not_signed_in").check()


def test_closing_ends_every_session_even_one_still_opening():
    factory = Claude()
    brain = claude(factory)
    brain.prepare("s")
    brain.close()
    wait(lambda: factory.sessions and all(s.closes for s in factory.sessions))
    with pytest.raises(RequestCancelled):
        brain.ask("s", "late")


# -- Codex -----------------------------------------------------------------------------------------------------

def codex(script=None, **more):
    server = FakeAppServer(script or (lambda model: (model.say(ANSWER), model.finish())))
    return brains.CodexBrain(cfg(**more), lambda _cfg, _dir: server), server


@pytest.mark.parametrize("fast,tier", [(False, "default"), (True, "priority")])
def test_codex_gets_the_chosen_model_effort_and_speed(fast, tier):
    brain, server = codex(autopilot_codex_fast=fast)
    assert brain.ask("Be brief.", "the screen", image="abc") == ANSWER
    thread, turn = server.params_of("thread/start")[0], server.params_of("turn/start")[0]
    assert (thread["model"], thread["serviceTier"], thread["ephemeral"]) == ("codex-model", tier, True)
    assert thread["allowProviderModelFallback"] is False and thread["approvalPolicy"] == "never"
    assert turn["effort"] == "low"
    assert turn["input"][1] == {"type": "image", "url": "data:image/jpeg;base64,abc"}
    brain.close()


def test_codex_answers_are_never_mixed_up():
    def script(model):
        reply = json.dumps({"kind": "say", "say": model.text})
        model.server.notify("item/agentMessage/delta",
                            {"threadId": model.thread_id, "turnId": model.turn_id, "delta": reply})
        time.sleep(0.02)
        model.say(reply)
        model.finish()
    brain, _server = codex(script)
    for text in ("one", "two", "three"):
        assert json.loads(brain.ask("s", text))["say"] == text
    brain.close()


def test_a_tool_call_from_codex_is_refused():
    refused = []

    def script(model):
        refused.append(model.call("shell", {"command": "dir"}))
        model.say(ANSWER)
        model.finish()
    brain, _server = codex(script)
    assert brain.ask("s", "one") == ANSWER
    assert "error" in refused[0]
    brain.close()


def test_a_cancelled_codex_turn_is_interrupted_and_a_new_thread_serves_the_next():
    started, stop = threading.Event(), threading.Event()

    def script(model):
        if model.text == "one":
            started.set()
            model.finished.wait(3)
        else:
            model.say(ANSWER), model.finish()
    brain, server = codex(script)
    threading.Thread(target=lambda: (started.wait(3), stop.set()), daemon=True).start()
    with pytest.raises(RequestCancelled):
        brain.ask("s", "one", cancel=stop)
    assert "turn/interrupt" in server.methods()
    assert brain.ask("s", "two") == ANSWER
    assert len(server.params_of("thread/start")) == 2
    brain.close()


def test_a_codex_that_is_signed_out_or_cannot_run_the_model_says_so():
    signed_out = FakeAppServer(account=None)
    with pytest.raises(BrainError):
        brains.CodexBrain(cfg(), lambda *_: signed_out).check()
    brain, _server = codex()
    _server.fail["thread/start"] = "unknown model"
    with pytest.raises(BrainError, match="model"):
        brain.ask("s", "one")


def test_closing_stops_the_codex_child():
    brain, server = codex()
    brain.ask("s", "one")
    brain.close()
    wait(lambda: server.closes)


@pytest.mark.parametrize("make", [lambda: claude(Claude()), lambda: codex()[0]], ids=["claude", "codex"])
def test_nothing_is_sent_when_the_request_is_cancelled_just_as_the_session_is_ready(make, monkeypatch):
    brain, stop = make(), threading.Event()
    ready = brains._Opening.get

    def get(self, *args, **kwargs):
        session = ready(self, *args, **kwargs)
        stop.set()
        sent.append(session)
        return session
    sent = []
    monkeypatch.setattr(brains._Opening, "get", get)
    with pytest.raises(RequestCancelled):
        brain.ask("s", "my screen", cancel=stop)
    assert sent[0].turns == 0
    brain.close()
