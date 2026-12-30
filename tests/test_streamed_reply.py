"""Local replies are spoken sentence by sentence while the model writes (reply/streaming.spec.md).

The listener, engine, stream contract and voice queue are real. Only the model's server and the loudspeaker
are replaced: the model sends scripted pieces and the speaker notes what it is given and when.
"""
from __future__ import annotations

import random
import threading
import time

import pytest
import requests

from jarvis import assistant_state, daemon
from jarvis.assistant_state import AssistantState
from jarvis.bridge import modes
from jarvis.llm import OllamaBackend
from jarvis.llm.backend import ChatEnd, TextDelta, ToolCall
from jarvis.llm.errors import RequestCancelled
from jarvis.memory.activity_log import mark_turn_private
from jarvis.memory.desktop_referents import get_desktop_referents
from jarvis.output.tts import _QueuedTTS
from jarvis.reply import engine, streaming
from jarvis.reply.streaming import BROKE_OFF, INTERRUPTED, NOT_LOOKED_UP, split_units
from jarvis.tools.builtin.stop import STOP_SIGNAL
from jarvis.tools.types import ToolExecutionResult
from jarvis.utils.redact import scrub_secrets
from tests.test_hot_window_input import _create_listener
from tests.test_listener_while_replying import _hear, _wait_until

QUERY = "explain why we have seasons"
KEY = "sk-" + "Ab3" * 12


def call(name, **arguments):
    return {"function": {"name": name, "arguments": arguments}}


class Model(OllamaBackend):
    """Plays one script per chat call: text, a pause in seconds, a tool call or a failure."""

    def __init__(self):
        super().__init__("http://127.0.0.1:1")
        self.scripts, self.calls, self.sent, self.cancelled_at = [], [], [], None

    def stream_chat(self, chat_model, messages, *, cancel=None, tools=None, **kwargs):
        script = self.scripts[min(len(self.calls), len(self.scripts) - 1)]
        self.calls.append({"model": chat_model, "tools": tools, "messages": [dict(m) for m in messages]})
        text, calls = [], []
        for step in script:
            if isinstance(step, (int, float)):
                if cancel.wait(step):
                    self.cancelled_at = time.monotonic()
                    raise RequestCancelled()
            elif isinstance(step, BaseException):
                raise step
            elif isinstance(step, dict) and "thinking" not in step:
                calls.append(step)
            elif isinstance(step, str):
                text.append(step)
                self.sent.append((time.monotonic(), step))
                yield TextDelta(step)
        for made in calls:
            yield ToolCall(made)
        thinking = "".join(step["thinking"] for step in script if isinstance(step, dict) and "thinking" in step)
        yield ChatEnd({"message": {"role": "assistant", "content": "".join(text), "tool_calls": calls,
                                   "thinking": thinking}})


class Speaker(_QueuedTTS):
    """Plays each sentence for ``seconds``."""

    def __init__(self, seconds=0.0):
        super().__init__(enabled=True)
        self.seconds, self.heard, self.replies, self.cancelled_at = seconds, [], 0, None

    def _prepare(self):
        pass

    def _speak_once(self, reply):
        self.replies += 1
        for sentence in reply._sentences_to_speak():
            if reply._cancelled.is_set():
                break
            reply._heard(sentence)
            reply._started()
            self.heard.append((time.monotonic(), sentence))
            if reply._cancelled.wait(self.seconds):
                self.cancelled_at = time.monotonic()
                break
        else:
            reply._played_out = True

    @property
    def text(self):
        return " ".join(sentence for _, sentence in self.heard)


class Turn:
    def __init__(self, listener, model, speaker, memory, tools):
        self.listener, self.model, self.tts, self.memory, self.tools = listener, model, speaker, memory, tools

    def ask(self, *scripts, query=QUERY, wait=True):
        self.model.scripts = list(scripts)
        self.listener._dispatch_query(query)
        if wait:
            self.settle()
        return self

    def settle(self):
        assert _wait_until(lambda: not self.listener._pending_replies and not self.tts.is_speaking()
                           and not self.tts._queue, 5)

    @property
    def history(self):
        return [(m["role"], m["content"]) for m in self.memory.all_messages()]


@pytest.fixture
def turn(mock_config, db, dialogue_memory, monkeypatch):
    listener, _ = _create_listener(echo_tolerance=0.02)
    mock_config.fast_commands_enabled = mock_config.location_enabled = False
    mock_config.memory_digest_enabled = False
    mock_config.hot_window_enabled = True
    mock_config.llm_chat_model = "qwen3.5:9b"
    mock_config.tool_model = ""
    listener.cfg, listener.db, listener.dialogue_memory = mock_config, db, dialogue_memory
    model, speaker, ran = Model(), Speaker(), []
    listener.tts = speaker
    speaker.start()
    offered = ["stop"]

    def run_tool(**kwargs):
        ran.append(kwargs["tool_name"])
        return ToolExecutionResult(True, STOP_SIGNAL if kwargs["tool_name"] == "stop" else "18 degrees", None)

    monkeypatch.setattr(engine, "get_llm_backend", lambda cfg: model)
    monkeypatch.setattr(engine, "select_tools", lambda **_: list(offered))
    monkeypatch.setattr(engine, "plan_query", lambda **_: ["Reply to the user."])
    monkeypatch.setattr(engine, "run_tool_with_retries", run_tool)
    monkeypatch.setattr(engine, "_foreground_window", lambda *_: None)
    monkeypatch.setattr(modes, "active_mode", lambda: modes.LOCAL)
    assistant_state.reset()
    get_desktop_referents().clear()  # a live one adds its tools to the request
    result = Turn(listener, model, speaker, dialogue_memory, ran)
    result.offered = offered
    yield result
    listener.stop()
    speaker.stop()
    assistant_state.reset()
    assert _wait_until(lambda: not daemon.is_query_running(), 5)


# ── Early speech ────────────────────────────────────────────────────────────

def test_the_first_sentence_is_with_speech_before_the_second_arrives(turn):
    turn.ask(["The Earth is tilted. ", 1.0, "That changes the light. ", 1.0, "Hence the seasons."], wait=False)
    assert _wait_until(lambda: turn.tts.heard, 0.8)
    assert len(turn.model.sent) == 1
    turn.settle()
    assert [s for _, s in turn.tts.heard] == ["The Earth is tilted.", "That changes the light.", "Hence the seasons."]
    assert turn.tts.heard[1][0] < turn.model.sent[2][0]
    assert turn.tts.replies == 1


@pytest.mark.parametrize("model", ["qwen3.5:9b", "gemma4:e2b"])
def test_a_reply_is_shown_and_stored_once(turn, capsys, model):
    turn.listener.cfg.llm_chat_model = model
    turn.ask(["The Earth is", " tilted. That", " changes the light."])
    whole = "The Earth is tilted. That changes the light."
    assert turn.tts.text == whole
    assert turn.history == [("user", QUERY), ("assistant", whole)]
    assert capsys.readouterr().out.count("That changes the light.") == 1


def test_a_plan_that_needs_a_tool_nobody_offered_holds_the_reply(turn, monkeypatch):
    monkeypatch.setattr(engine, "plan_query", lambda **_: ["look up the forecast", "Reply to the user."])
    turn.offered[:] = ["stop"]
    turn.ask(["Let me find a tool for that. ", call("toolSearchTool", query="weather")], ["It is mild."],
             query="tell me what I should wear when I go out this evening")
    assert turn.tools == ["toolSearchTool"] and turn.tts.text == "It is mild."


def test_the_reply_phase_of_tool_model_mode_is_spoken_early(turn):
    turn.listener.cfg.tool_model = "gpt-oss:20b"
    turn.ask([call("systemVolume", action="mute")], ["Done with the volume."],
             ["All quiet now. ", 0.6, "Do focus."], wait=False)
    assert _wait_until(lambda: turn.tts.heard, 3)
    assert [s for _, s in turn.model.sent][-1] == "All quiet now. "
    turn.settle()
    assert turn.tools == ["systemVolume"]
    assert turn.tts.text == "All quiet now. Do focus."


def test_a_voice_that_is_still_loading_does_not_hold_up_the_model(turn):
    loading, load = threading.Event(), threading.Event()

    class Slow(Speaker):
        def _prepare(self):
            loading.set()
            load.wait(5)

    turn.listener.tts = turn.tts = Slow()
    turn.ask(["One thing. ", "Another thing."], wait=False)
    try:
        assert loading.wait(3)
        assert len(turn.model.sent) == 2  # the model was read to the end first
    finally:
        load.set()
    turn.settle()
    assert turn.tts.text == "One thing. Another thing."
    turn.tts.stop()


# ── What is never spoken ────────────────────────────────────────────────────

def test_prose_before_a_tool_call_is_not_spoken_while_tools_are_offered(turn):
    turn.offered[:] = ["webSearch", "stop"]
    turn.ask(["Let me look that up. ", 0.2, "One moment. ", call("webSearch", query="seasons")],
             ["It is 18 degrees. ", "Lovely."])
    assert turn.tools == ["webSearch"]
    assert turn.tts.text == "It is 18 degrees. Lovely."
    assert "look that up" not in str(turn.history)


@pytest.mark.parametrize("written", [
    'tool_calls: [{"id": "c1", "function": {"name": "stop", "arguments": "{}"}}]\nGoodbye. Then.',
    '```tool_call\n{"name": "stop", "arguments": {}}\n```\nGoodbye. Then.',
    'stop: now. And then.',
])
def test_a_tool_call_written_as_text_first_still_runs_and_is_silent(turn, written):
    turn.listener.cfg.llm_chat_model = "gemma4:e2b"
    turn.ask([written[:7], written[7:19], written[19:]])
    assert turn.tools == ["stop"] and turn.tts.heard == []


def test_a_call_after_the_answer_began_is_dropped_and_admitted(turn, capsys):
    turn.ask(["Let me check that for you. ", 0.1, call("toolSearchTool", query="weather")])
    assert turn.tools == []
    assert turn.tts.text == f"Let me check that for you. {NOT_LOOKED_UP}"
    assert turn.history[-1] == ("assistant", turn.tts.text)


def test_stop_after_the_answer_began_leaves_the_answer(turn):
    turn.ask(["Good night, sir. ", call("stop")])
    assert turn.tools == [] and turn.tts.text == "Good night, sir."


def test_tool_text_inside_an_answer_is_neither_spoken_shown_nor_stored(turn, capsys):
    turn.listener.cfg.llm_chat_model = "gemma4:e2b"
    turn.ask(["The Earth is tilted. ", 'More: tool_', 'calls: [{"function": {"na', 'me": "stop"}}]. ', "And so on."])
    assert turn.tts.text == "The Earth is tilted."
    assert "tool_calls" not in capsys.readouterr().out + str(turn.history)


@pytest.mark.parametrize("pieces", [
    [{"thinking": "The user is a secret agent. "}, "The Earth ", "is tilted. ", "Quite."],
    ["<thi", "nk>The user is a secret agent. They", " ask.</think>", "The Earth is tilted. ", "Quite."],
])
def test_reasoning_is_never_spoken_shown_or_stored(turn, capsys, pieces):
    turn.ask(pieces)
    assert turn.tts.text == "The Earth is tilted. Quite."
    assert "agent" not in capsys.readouterr().out + str(turn.history)


@pytest.mark.parametrize("written", [
    '{"forecast": 14, "note": "Hackney. y', "tool_output\n[1. 2]\nx", "tool_calls: []",
    '"specVersion": "1. 0", "openapi": "3. 0"'])
def test_malformed_output_is_replaced_by_the_usual_apology(turn, written):
    turn.ask([written[:9], written[9:]])
    assert "trouble understanding" in turn.tts.text
    assert "Hackney" not in turn.tts.text and "tool_" not in turn.tts.text


def test_control_text_inside_an_answer_ends_it_clearly(turn):
    turn.ask(["The Earth is tilted. ", "Okay <unused", "88> then. ", "More."])
    assert turn.tts.text == f"The Earth is tilted. {BROKE_OFF}"
    assert turn.history[-1] == ("assistant", turn.tts.text)


@pytest.mark.parametrize("private", [False, True])
def test_the_plan_is_shown_without_private_arguments(turn, capsys, monkeypatch, private):
    logged = []
    monkeypatch.setattr(engine, "debug_log", lambda message, *a, **k: logged.append(message))
    turn.listener.cfg.llm_chat_model = "gemma4:e2b"  # runs the steps of a plan itself
    turn.listener.cfg.voice_debug = False
    turn.offered[:] = ["webSearch", "stop"]
    monkeypatch.setattr(engine.BUILTIN_TOOLS["webSearch"], "log_arguments", not private, raising=False)
    monkeypatch.setattr(engine, "plan_query", lambda **_: ["webSearch search_query='oncologist me@example.com'",
                                                          "Reply about the oncologist."])
    monkeypatch.setattr(engine, "run_tool_with_retries",
                        lambda **_: ToolExecutionResult(False, None, "no oncologist found"))
    turn.ask(["Nothing was found."])
    shown = capsys.readouterr().out + "\n".join(logged)
    assert "direct-exec webSearch" in shown and "me@example.com" not in shown
    assert ("oncologist" in shown) is not private


def test_a_reply_that_quotes_a_setting_is_spoken(turn):
    written = 'Set it like this: "host": "localhost". Then restart it.'
    assert not engine._is_malformed_model_output(written)
    turn.ask([written])
    assert turn.tts.text == written


@pytest.mark.parametrize("data", ['{"host": "x", "message": 1}', '"specVersion": 1, "host": "x"', '[{"host": 1}]',
                                  '```json\n{"location": "x", "forecast": "y"}\n```'])
def test_a_reply_that_is_data_is_still_malformed(data):
    assert engine._is_malformed_model_output(data)


# ── Private text ────────────────────────────────────────────────────────────

def test_a_key_split_over_three_pieces_never_leaves_the_engine(turn, capsys, monkeypatch):
    logged = []
    for module in ("jarvis.reply.engine", "jarvis.reply.streaming", "jarvis.listening.listener", "jarvis.output.tts"):
        monkeypatch.setattr(f"{module}.debug_log", lambda message, *a, **k: logged.append(message))
    turn.listener.cfg.voice_debug = True
    turn.ask(["Your key is ", KEY[:9], KEY[9:20], KEY[20:] + ". ", 0.1, "Keep it safe. password:\n", "hunter2 ok"])
    everything = "\n".join([turn.tts.text, capsys.readouterr().out, str(turn.history), *logged,
                            turn.listener.echo_detector._last_tts_text])
    assert "[REDACTED_OPENAI_KEY]" in turn.tts.text and "[REDACTED_OPENAI_KEY]" in turn.history[-1][1]
    for secret in (KEY, KEY[:9], KEY[9:20], KEY[20:], "hunter2"):
        assert secret.lower() not in everything.lower()


def test_an_unfinished_key_at_the_end_is_redacted_too(turn):
    turn.ask(["Here it is: ", KEY[:9], KEY[9:]])
    assert KEY[:9] not in turn.tts.text + str(turn.history)


SECRETS = [KEY, "me.too@example.com", "4111 1111 1111 1111", "password: hunter2", "token =\nabc", "code is 482913",
           "code: \n482913", "482913", "the code", "Authorization: Bearer\nabc.def", "eyJhbGci.abc.def", "secret:",
           "OTP", "sid = 。x9。y8", "AKIAABCDEFGHIJKLMNOP", "0" * 40]
WORDS = ["Yes.", "It is 3.14 today.", "Dr. Smith", "e.g. this!", "これは。", "نعم؟", "- item", "1. first", "\n", "\n\n",
         "why?", "**bold. text**", "...", "word", "is", ":", "="]


def test_redacting_piece_by_piece_equals_redacting_the_whole():
    rng = random.Random(7)
    for _ in range(4000):
        text = "".join(rng.choice(SECRETS + WORDS) + rng.choice([" ", " ", "\n", "", ". "])
                       for _ in range(rng.randint(1, 9)))
        start, parts, raw = 0, [], ""
        for index, char in enumerate(text):  # one character at a time is the hardest split
            raw += char
            while (end := streaming.next_unit(raw, start)) is not None:
                parts.append(scrub_secrets(raw[start:end]))
                start = end
        parts.append(scrub_secrets(text[start:]))
        assert "".join(parts) == scrub_secrets(text), text


def test_a_private_turn_is_spoken_but_kept_from_console_and_diary(turn, capsys, monkeypatch):
    real = engine._live_time_location_string
    monkeypatch.setattr(engine, "_live_time_location_string", lambda cfg: mark_turn_private("email") or real(cfg))
    turn.ask(["Anna wrote to you. ", "She says hello."])
    assert turn.tts.text == "Anna wrote to you. She says hello."
    assert "Anna" not in capsys.readouterr().out
    assert turn.memory.get_pending_chunks() == []
    assert turn.memory.private_context_sources() == {"email"}


def test_an_interrupted_private_turn_stays_private(turn, capsys, monkeypatch):
    real = engine._live_time_location_string
    monkeypatch.setattr(engine, "_live_time_location_string", lambda cfg: mark_turn_private("email") or real(cfg))
    turn.ask(["Anna wrote to you. ", 5.0, "She says hello."], wait=False)
    assert _wait_until(lambda: turn.tts.heard)
    turn.listener._stop_reply_in_progress()
    turn.settle()
    assert "Anna" not in capsys.readouterr().out
    assert turn.history[-1][1] == f"Anna wrote to you. {INTERRUPTED}"
    assert turn.memory.get_pending_chunks() == []


# ── Stopping ────────────────────────────────────────────────────────────────

def test_stop_while_writing_ends_model_and_voice_and_keeps_what_was_said(turn):
    turn.tts.seconds = 5
    turn.ask(["The Earth is tilted. ", "That changes the light. ", 5.0, "Hence the seasons."], wait=False)
    assert _wait_until(lambda: turn.tts.heard and len(turn.model.sent) == 2)
    began = time.monotonic()
    _hear(turn.listener, "jarvis stop")
    turn.settle()
    print(f"⏱️ stop: model {(turn.model.cancelled_at - began) * 1000:.0f} ms, "
          f"voice {(turn.tts.cancelled_at - began) * 1000:.0f} ms")
    assert max(turn.model.cancelled_at, turn.tts.cancelled_at) - began < 0.3
    said = f"The Earth is tilted. {INTERRUPTED}"
    assert turn.history == [("user", QUERY), ("assistant", said)]
    assert "light" not in "".join(turn.memory.get_pending_chunks())
    assert turn.listener._voice_replies == ()


def test_stop_after_the_model_finished_corrects_the_history(turn):
    turn.tts.seconds = 5
    turn.ask(["The Earth is tilted. ", "That changes the light. Hence the seasons."], wait=False)
    assert _wait_until(lambda: len(turn.history) == 2 and turn.tts.heard)
    whole = turn.history[-1][1]
    assert whole.endswith("Hence the seasons.")
    turn.listener._stop_reply_in_progress()
    turn.settle()
    assert turn.history[-1] == ("assistant", f"The Earth is tilted. {INTERRUPTED}")
    assert "light" not in "".join(turn.memory.get_pending_chunks())
    # The web chat mirrored the whole reply, and can still take the turn back.
    assert turn.memory.take_back([("user", (QUERY,)), ("assistant", (whole,))], 0, []) is not None


def test_a_held_reply_that_is_stopped_also_keeps_only_what_was_said(turn):
    turn.offered[:] = ["webSearch", "stop"]
    turn.tts.seconds = 5
    turn.ask(["It is mild. ", "Rain comes later."], wait=False)
    assert _wait_until(lambda: turn.tts.heard)
    turn.listener._stop_reply_in_progress()
    turn.settle()
    assert turn.history[-1] == ("assistant", f"It is mild. {INTERRUPTED}")


def test_stop_before_anything_was_said_records_nothing(turn):
    turn.ask(["The Earth", 5.0], wait=False)
    assert _wait_until(lambda: turn.model.sent)
    turn.listener._stop_reply_in_progress()
    turn.settle()
    assert turn.history == [] and turn.tts.heard == []


def test_stop_while_a_finished_reply_waits_for_the_voice_leaves_no_claim(turn, monkeypatch):
    turn.offered[:] = ["webSearch", "stop"]
    record = turn.memory.add_message

    def stored(role, *args, **kwargs):
        stamp = record(role, *args, **kwargs)
        if role == "assistant":
            turn.listener._stop_reply_in_progress()
        return stamp

    monkeypatch.setattr(turn.memory, "add_message", stored)
    turn.ask(["It is mild. ", "Rain comes later."])
    assert turn.tts.heard == []
    assert "mild" not in str(turn.history)


def test_a_request_over_a_reply_does_not_silence_the_one_queued_behind_it(turn):
    turn.tts.seconds = 5
    turn.ask(["The Earth is tilted. Hence", " the seasons."], wait=False)
    assert _wait_until(lambda: turn.tts.heard and not turn.listener._pending_replies)
    turn.model.calls.clear()
    turn.ask([0.4, "Spring follows winter. ", "Always."], query="what about the spring", wait=False)
    turn.listener._barge_in_fired = True
    turn.listener._resolve_barge_in()
    turn.tts.seconds = 0
    turn.settle()
    assert turn.tts.text == "The Earth is tilted. Spring follows winter. Always."
    assert turn.history[1][1] == f"The Earth is tilted. {INTERRUPTED}"
    assert turn.history[-1][1] == "Spring follows winter. Always."


def test_the_next_reply_is_unaffected_by_a_stopped_one(turn):
    turn.tts.seconds = 5
    turn.ask(["One. Two. ", 5.0], wait=False)
    turn.ask(["The Earth is tilted. ", 5.0], wait=False)
    assert _wait_until(lambda: turn.tts.heard)
    turn.listener._stop_reply_in_progress()
    turn.settle()
    turn.tts.seconds, turn.tts.heard, turn.model.calls = 0, [], []
    turn.ask(["A new answer. ", "In full."])
    assert turn.tts.text == "A new answer. In full."
    assert turn.history[-1] == ("assistant", "A new answer. In full.")


# ── Failures ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("failure", [requests.ConnectionError("gone"), requests.Timeout("slow"),
                                     streaming.StreamError("cut")])
def test_a_failure_after_speech_began_ends_clearly_and_repeats_nothing(turn, capsys, failure):
    turn.ask(["The Earth is tilted. ", "That chan", failure], ["The Earth is tilted. All fine."])
    said = f"The Earth is tilted. {BROKE_OFF}"
    assert turn.tts.text == said
    assert turn.history == [("user", QUERY), ("assistant", said)]
    assert len(turn.model.calls) == 1
    assert "⚠️ Jarvis" in capsys.readouterr().out


def test_a_failure_before_speech_is_reported_as_before(turn):
    turn.ask([requests.ConnectionError("gone")])
    assert turn.tts.text == "Sorry, I encountered an error processing your request."


def test_a_broken_voice_still_delivers_the_text(turn, monkeypatch):
    monkeypatch.setattr(turn.tts, "open_utterance", lambda *a, **k: (_ for _ in ()).throw(OSError("no device")))
    turn.ask(["The Earth is tilted. ", "That changes the light."])
    assert turn.history[-1] == ("assistant", "The Earth is tilted. That changes the light.")


# ── The listener around it ──────────────────────────────────────────────────

def test_echo_is_checked_against_everything_handed_to_speech(turn):
    turn.ask(["The Earth is tilted quite far. ", 0.5, "That changes the light we get. ", 0.5, "Done."], wait=False)
    detector = turn.listener.echo_detector
    assert _wait_until(lambda: turn.tts.heard)
    started = detector._tts_start_time
    assert detector._last_tts_text == "the earth is tilted quite far."
    assert _wait_until(lambda: len(turn.tts.heard) == 2)
    # The long pause between them does not lose the place.
    assert detector.should_reject_as_echo("changes the light", 0.01, True, 200, time.time())
    turn.settle()
    assert detector._tts_start_time == started
    assert detector._last_tts_text == "the earth is tilted quite far. that changes the light we get. done."


def test_the_follow_up_window_and_face_wait_for_the_last_sentence(turn):
    states = []
    assistant_state.subscribe(states.append)
    turn.ask(["The Earth is tilted. ", 0.5, "Hence the seasons."], wait=False)
    assert _wait_until(lambda: turn.tts.heard)
    time.sleep(0.2)  # the first sentence has long been said
    assert not turn.listener.state_manager.is_hot_window_active()
    assert states[-1] == AssistantState.SPEAKING
    turn.settle()
    assert _wait_until(turn.listener.state_manager.is_hot_window_active)
    assert states.count(AssistantState.SPEAKING) == 1


def test_chatter_during_a_reply_resumes_it_and_a_request_ends_it(turn):
    listener = turn.listener
    turn.tts.seconds = 0.4
    turn.ask(["The Earth is tilted. ", 0.4, "That changes the light. ", 5.0, "Hence the seasons."], wait=False)
    assert _wait_until(lambda: turn.tts.heard)
    listener._barge_in_fired = True
    listener._resolve_barge_in()  # nothing was asked
    assert _wait_until(lambda: len(turn.tts.heard) == 2)
    listener._barge_in_fired = True
    listener.state_manager.start_collection("what about spring")
    listener._resolve_barge_in()
    listener.state_manager.clear_collection()
    turn.settle()
    assert turn.model.cancelled_at is not None
    assert turn.history[-1] == ("assistant", f"The Earth is tilted. That changes the light. {INTERRUPTED}")


def test_an_announcement_waits_for_the_reply_and_opens_the_window_itself(turn):
    turn.ask(["The Earth is tilted. ", 0.4, "Hence the seasons."], wait=False)
    assert _wait_until(lambda: turn.tts.heard)
    turn.listener.speak_announcement("Your tea is ready.")
    turn.settle()
    assert turn.tts.text == "The Earth is tilted. Hence the seasons. Your tea is ready."
    assert _wait_until(turn.listener.state_manager.is_hot_window_active)


# ── Paths that do not stream ────────────────────────────────────────────────

@pytest.mark.parametrize("origin", ["chat", "phone"])
def test_typed_replies_are_not_spoken_and_are_delivered_as_written(turn, origin):
    from jarvis.reply.cancellation import cancel_scope

    written = f"Your key is {KEY}. 1. First. 2. Second."
    turn.model.scripts = [[written]]
    with cancel_scope(threading.Event()):
        reply = engine.run_reply_engine(turn.listener.db, turn.listener.cfg, None, QUERY, turn.memory,
                                        quiet=True, origin=origin)
    assert reply == written and turn.history[-1] == ("assistant", written)
    assert turn.tts.replies == 0


def test_a_voice_that_takes_whole_replies_gets_one(turn):
    class Whole:
        enabled, said = True, []

        def speak(self, text, completion_callback=None, **_):
            self.said.append(text)
            completion_callback()

        def is_speaking(self):
            return False

    turn.listener.tts = Whole()
    turn.model.scripts = [["One thing. ", "Another thing."]]
    turn.listener._dispatch_query(QUERY)
    assert _wait_until(lambda: not turn.listener._pending_replies)
    assert Whole.said == ["One thing. Another thing."]


def test_a_held_reply_is_spoken_as_written(turn):
    turn.offered[:] = ["webSearch", "stop"]
    turn.ask(["Write to info@example.com. ", "They answer."])
    assert turn.tts.text == "Write to info@example.com. They answer."


# ── Cutting text ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, units", [
    ("Dr. Smith met Mr. Jones. They spoke.", ["Dr. Smith met Mr. Jones.", "They spoke."]),
    ("Fruit, e.g. apples, is fine. So is veg.", ["Fruit, e.g. apples, is fine.", "So is veg."]),
    ("It opens at 9 a.m. on Mondays. Be early.", ["It opens at 9 a.m. on Mondays.", "Be early."]),
    ("Das gilt z.B. für Prof. Müller. Gut so.", ["Das gilt z.B. für Prof. Müller.", "Gut so."]),
    ("Pi is 3.14159. It never ends!", ["Pi is 3.14159.", "It never ends!"]),
    ("Version 2.0.1 is out? Yes, it is.", ["Version 2.0.1 is out?", "Yes, it is."]),
    ("See https://example.com/a.b?c=d. Then rest.", ["See https://example.com/a.b?c=d.", "Then rest."]),
    ("Wait... what was that? Nothing.", ["Wait... what was that?", "Nothing."]),
    ("He said \"Stop it!\" Then he left.", ["He said \"Stop it!\"", "Then he left."]),
    ("**This is bold. All of it.** This is not.", ["**This is bold. All of it.**", "This is not."]),
    ("Read [the guide. Part 2](https://x.org/a). It helps.",
     ["Read [the guide. Part 2](https://x.org/a).", "It helps."]),
    ("Steps:\n1. Mix it.\n2. Bake it.\n- Rest", ["Steps:", "1. Mix it.", "2. Bake it.", "- Rest"]),
    ("Run this:\n```python\nx = 1. \ny = 2\n```\nThat is all.",
     ["Run this:", "```python\nx = 1. \ny = 2\n```", "That is all."]),
    ("今日は晴れです。気温は20.5度です！「行こう。」そうですね？", ["今日は晴れです。", "気温は20.5度です！", "「行こう。」", "そうですね？"]),
    ("هل أنت بخير؟ نعم، أنا بخير. شكرا.", ["هل أنت بخير؟", "نعم، أنا بخير.", "شكرا."]),
    ("यह ठीक है। धन्यवाद।", ["यह ठीक है।", "धन्यवाद।"]),
])
def test_text_is_cut_where_a_speaker_would_pause(text, units):
    pieces = list(split_units(text))
    assert "".join(pieces) == text
    assert [piece.strip() for piece in pieces] == units


def test_list_numbers_and_markup_lines_are_not_read_out(turn):
    turn.ask(["Steps\n=====\n1. Mix", " it.\n2. Bake it.\n\n---\nIn 20", "24. The end."])
    assert turn.tts.text == "Steps Mix it. Bake it. In 2024. The end."
