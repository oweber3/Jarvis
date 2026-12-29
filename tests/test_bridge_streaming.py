"""PC voice delivery through the real listener, query worker and both scripted CLI bridges."""
import json

import pytest

from jarvis.bridge import modes, runtime
from jarvis.bridge.tools import parse_answer
from jarvis.config import load_settings, update_config_values
from jarvis.reply import engine
from jarvis.reply.cancellation import EarlyReply
from jarvis.reply.streaming import BROKE_OFF, INTERRUPTED
from jarvis.tools.types import ToolExecutionResult
from jarvis.utils.redact import scrub_secrets
from tests.test_bridge_service_contract import Bridge
from tests.test_listener_while_replying import _wait_until
from tests.test_streamed_reply import QUERY, turn

FIRST = "The Earth is tilted."
ANSWER = FIRST + " That changes the light."


@pytest.mark.parametrize("ascii_only", [True, False])
def test_every_split_gives_the_same_reply(ascii_only):
    from jarvis.bridge.answer_stream import AnswerReader

    reply = 'Something "quoted". \n\t\\ / \b\f\r 🪐 日本語 {"reply":"nested"}'
    wire = json.dumps({"status": "completed", "reply": reply}, ensure_ascii=ascii_only).replace("/", r"\/")
    for i in range(len(wire) + 1):
        reader = AnswerReader()
        assert reader.feed(wire[:i]) + reader.feed(wire[i:]) == reply
    reader = AnswerReader()
    assert "".join(map(reader.feed, wire)) == reply


@pytest.mark.parametrize("wire", [
    '{"reply":"Wait. Here.", "status":"completed"}',
    '{"status":"needs_user_input","reply":"Which one? Tell me."}',
    '{"status":"failed","reply":"Wait. Here."}',
    '{"other":{"status":"completed","reply":"Wait. Here."}}',
    '{"status":"completed","status":"completed","reply":"Wait. Here."}',
    '{"status":"completed","reply":"Wait. Here.","reply":"Other."}',
    'Preface {"status":"completed","reply":"Wait. Here."}',
    '{"status":"completed","reply":"Wait. Here."} tail',
])
def test_uncertain_input_cannot_open_speech(wire):
    from jarvis.bridge.answer_stream import AnswerReader

    assert not AnswerReader().feed(wire)


def test_duplicate_keys_are_not_a_valid_final_answer():
    assert parse_answer('{"status":"completed","reply":"One.","repl\\u0079":"Two."}') is None


@pytest.mark.parametrize("mode", ["api", "codex", "claude"])
def test_only_answer_fields_matter_to_delivery(mode):
    answer = {"status": "completed", "reply": ANSWER, "confidence": 1, "extra": {"reply": "ignore"}}
    for value in (answer, json.dumps(answer)):
        assert parse_answer(value, mode) == ("completed", ANSWER)


def test_unrelated_duplicate_field_does_not_close_a_claude_session():
    from jarvis.claude_bridge.cli import ClaudeSession

    session = ClaudeSession("fake", [], session_id="session")
    session._dispatch(b'{"type":"system","extra":1,"extra":2}')
    session._dispatch(b'{"type":"result","structured_output":{"status":"completed","reply":"Done."}}')
    assert session.poll_event(0)["type"] == "system"
    assert session.poll_event(0)["type"] == "result"


def test_setting_defaults_on_and_can_be_disabled():
    from desktop_app.settings_window import FIELD_METADATA

    field = next(f for f in FIELD_METADATA if f.key == "speak_replies_early")
    assert field.category == "voice" and field.field_type == "bool"
    assert load_settings().speak_replies_early
    update_config_values({"speak_replies_early": False})
    assert not load_settings().speak_replies_early


def codex(model, method, **params):
    model.server.notify(method, {"threadId": model.thread_id, "turnId": model.turn_id, **params})


def claude(model, kind, **data):
    model.session.message({"type": "stream_event", "session_id": model.session.session_id,
                           "parent_tool_use_id": None, "event": {"type": kind, **data}})


def start(model, phase="final_answer"):
    if hasattr(model, "server"):
        codex(model, "item/started", item={"type": "agentMessage", "phase": phase, "id": "out", "text": ""})
    else:
        claude(model, "message_start", message={"id": "msg"})
        claude(model, "content_block_start", index=1,
               content_block={"type": "tool_use", "id": "out", "name": "StructuredOutput", "input": {}})


def delta(model, text):
    if hasattr(model, "server"):
        codex(model, "item/agentMessage/delta", itemId="out", delta=text)
    else:
        claude(model, "content_block_delta", index=1, delta={"type": "input_json_delta", "partial_json": text})


def finish(model, reply=ANSWER, status="completed"):
    answer = {"status": status, "reply": reply}
    if hasattr(model, "server"):
        codex(model, "item/completed", item={"type": "agentMessage", "id": "out",
                                             "phase": "final_answer", "text": json.dumps(answer)})
        model.finish()
    else:
        claude(model, "content_block_stop", index=1)
        model.session.message({"type": "assistant", "message": {"id": "msg", "content": [
            {"type": "tool_use", "name": "StructuredOutput", "id": "out", "input": answer}]}})
        claude(model, "message_stop")
        model.answer(status, reply)


@pytest.fixture(params=["codex", "claude"])
def cloud(turn, monkeypatch, request):
    bridge = Bridge(request.param)
    monkeypatch.setattr(modes, "active_mode", lambda: request.param)
    monkeypatch.setattr(runtime, "get_service", lambda: bridge.service)
    bridge.gate.stage = "writing"
    yield bridge
    bridge.gate.release.set()
    bridge.service.close()


def begin(turn, cloud, *, text=FIRST + " That", before=None, after=finish):
    def script(model):
        if before:
            before(model)
        start(model)
        delta(model, '{"status":"completed","reply":"' + text)
        cloud.gate.pause("writing")
        after(model)

    cloud.script = script
    turn.ask(wait=False)
    assert cloud.gate.entered.wait(3)


def test_first_sentence_precedes_completion_and_final_tail_wins(turn, cloud):
    begin(turn, cloud, text=FIRST + " An unfinished draft")
    assert _wait_until(lambda: turn.tts.text == FIRST)
    assert not turn.history
    cloud.gate.release.set()
    turn.settle()
    assert turn.tts.text == ANSWER and turn.tts.replies == 1
    assert turn.history == [("user", QUERY), ("assistant", ANSWER)]
    assert not turn.model.calls


@pytest.mark.parametrize("change", ["failure", "different", "tool", "question", "timeout"])
def test_after_speech_a_failed_or_replaced_answer_breaks_off_once(turn, cloud, change):
    def after(model):
        if change == "failure":
            (model.server if hasattr(model, "server") else model.session).die()
        elif change == "tool":
            model.execute("one", {}, timeout=1)
        elif change == "timeout":
            cloud.now += 100
            finish(model)
        elif change == "question":
            finish(model, status="needs_user_input")
        else:
            finish(model, "A different answer.")

    begin(turn, cloud, after=after)
    assert _wait_until(lambda: turn.tts.heard)
    cloud.gate.release.set()
    turn.settle()
    expected = f"{FIRST} {BROKE_OFF}"
    assert turn.tts.text == expected
    assert turn.history == [("user", QUERY), ("assistant", expected)]
    assert not cloud.executor.calls and len(cloud.models) == 1 and not turn.model.calls


@pytest.mark.parametrize("event", ["message", "prose", "repeat", "gap", "extras", "conflict"])
def test_later_output_waits_for_the_validated_final_answer(turn, cloud, event):
    draft = json.dumps({"status": "completed", "reply": ANSWER})
    final = {"status": "completed", "reply": ANSWER if event != "conflict" else "Changed."}
    if event == "extras":
        final["confidence"] = 1

    def script(model):
        start(model)
        delta(model, draft[:-2])
        if event == "extras":
            delta(model, '","confidence":1}')
        elif event == "gap":
            if hasattr(model, "server"):
                model.server.events.put({"generation": model.server.generation, "kind": "stream_gap"})
            else:
                model.session.events.put({"kind": "stream_gap"})
        elif hasattr(model, "server"):
            codex(model, "item/completed", item={"type": "agentMessage", "id": "out", "text": draft})
            phase = "commentary" if event == "prose" else "final_answer"
            codex(model, "item/started", item={"type": "agentMessage", "phase": phase, "id": "next"})
            codex(model, "item/agentMessage/delta", itemId="next",
                  delta=draft if event == "repeat" else "Checking the result. More text.")
        elif event == "prose":
            claude(model, "content_block_start", index=2, content_block={"type": "text"})
            claude(model, "content_block_delta", index=2, delta={"type": "text_delta", "text": "Checking."})
        elif event == "repeat":
            start(model)
            delta(model, draft)
        else:
            claude(model, "message_start", message={"id": "other"})
            model.session.message({"type": "assistant", "message": {"content": [{"type": "text", "text": "Echo."}]}})
        delta(model, " Do not speak this. More")
        cloud.gate.pause("writing")
        if hasattr(model, "server"):
            model.say(json.dumps(final))
        else:
            model.result(structured=final)

    cloud.script = script
    turn.ask(wait=False)
    assert cloud.gate.entered.wait(3)
    assert _wait_until(lambda: turn.tts.heard)
    assert not _wait_until(lambda: turn.tts.text != FIRST, .08)
    cloud.gate.release.set()
    turn.settle()
    expected = ANSWER if event != "conflict" else f"{FIRST} {BROKE_OFF}"
    assert turn.tts.text == expected and turn.tts.replies == 1
    assert turn.history == [("user", QUERY), ("assistant", expected)]


@pytest.mark.parametrize("stop", ["stop", "barge", "shutdown"])
def test_interruption_cancels_the_provider_and_records_only_heard_speech(turn, cloud, stop):
    turn.tts.seconds = 5
    begin(turn, cloud)
    assert _wait_until(lambda: turn.tts.heard)
    if stop == "barge":
        turn.listener._barge_in_fired = True
        turn.listener.state_manager.is_collecting = lambda: True
        turn.listener._resolve_barge_in()
    elif stop == "shutdown":
        turn.listener.stop()
    else:
        turn.listener._stop_reply_in_progress()
    assert cloud.interrupted.wait(1)
    cloud.gate.release.set()
    assert _wait_until(lambda: turn.tts.cancelled_at and turn.history)
    turn.settle()
    assert turn.history == [("user", QUERY), ("assistant", f"{FIRST} {INTERRUPTED}")]
    assert turn.tts.text == FIRST


def test_no_progress_or_unowned_text_and_secrets_scrub_across_deltas(turn, cloud):
    wrong = '{"status":"completed","reply":"This is private. Do not say it."}'
    reply = "The password:\nexample. " + ANSWER

    def script(model):
        if hasattr(model, "server"):
            for n, phase in enumerate((None, "commentary", "partial_answer")):
                item = {"type": "agentMessage", "phase": phase, "id": f"draft-{n}"}
                codex(model, "item/started", item=item)
                codex(model, "item/agentMessage/delta", itemId=item["id"], delta=wrong)
                codex(model, "item/completed", item={**item, "text": wrong})
            start(model)
            for foreign in ({"turnId": "other"}, {"threadId": "other"}, {"itemId": "other"}):
                codex(model, "item/agentMessage/delta", **{"itemId": "out", "delta": wrong, **foreign})
        else:
            claude(model, "content_block_start", index=0, content_block={"type": "tool_use", "name": "other"})
            delta(model, wrong)
            start(model)
            claude(model, "content_block_delta", index=1, delta={"type": "text_delta", "text": wrong})
            claude(model, "content_block_delta", index=2, delta={"type": "input_json_delta", "partial_json": wrong})
        for char in json.dumps({"status": "completed", "reply": reply}):
            delta(model, char)
        cloud.gate.pause("writing")
        finish(model, reply)

    cloud.script = script
    turn.ask(wait=False)
    assert cloud.gate.entered.wait(3)
    assert _wait_until(lambda: FIRST in turn.tts.text)
    cloud.gate.release.set()
    turn.settle()
    assert turn.tts.text == scrub_secrets(reply)
    assert turn.history[-1] == ("assistant", scrub_secrets(reply))


def test_disabled_waits_for_the_whole_reply(turn, cloud):
    turn.listener.cfg.speak_replies_early = False
    begin(turn, cloud)
    assert not _wait_until(lambda: turn.tts.heard, .15)
    cloud.gate.release.set()
    turn.settle()
    assert turn.tts.text == ANSWER


def test_disabled_local_also_waits(turn):
    turn.listener.cfg.speak_replies_early = False
    turn.ask([FIRST + " ", .25, "That changes the light."])
    assert turn.tts.heard[0][0] >= turn.model.sent[-1][0]
    assert turn.tts.text == ANSWER


@pytest.mark.parametrize("origin", ["chat", "phone", "satellite"])
def test_other_origins_get_only_the_final_answer(turn, cloud, origin):
    def script(model):
        start(model)
        delta(model, '{"status":"completed","reply":"A provisional answer. More')
        finish(model)

    cloud.script = script
    listener = turn.listener
    assert engine.run_reply_engine(listener.db, listener.cfg, None, QUERY, turn.memory,
                                   quiet=True, origin=origin) == ANSWER
    assert not turn.tts.heard
    assert turn.history == [("user", QUERY), ("assistant", ANSWER)]


@pytest.mark.parametrize("approve", [True, False])
def test_prepared_reply_waits_for_dispatch(turn, cloud, approve):
    signal = EarlyReply(cloud.service.mode)
    turn.listener.cfg.early_cloud_requests = True

    def script(model):
        start(model)
        delta(model, json.dumps({"status": "completed", "reply": ANSWER}))
        cloud.gate.pause("writing")
        finish(model)

    cloud.script = script
    turn.listener._pending_replies = (signal,)
    turn.listener._submit_reply(QUERY, signal, True)
    try:
        assert cloud.gate.entered.wait(3)
        assert not _wait_until(lambda: turn.tts.heard, .1) and not turn.history
        if approve:
            signal.approved.set()
            assert _wait_until(lambda: turn.tts.text == FIRST)
        else:
            signal.set()
            assert cloud.interrupted.wait(1)
    finally:
        cloud.gate.release.set()
    turn.settle()
    assert turn.tts.text == (ANSWER if approve else "")
    assert len(turn.history) == (2 if approve else 0)


def test_interrupted_reply_inherits_shared_private_sources(turn, cloud, capsys):
    turn.listener.cfg.email_enabled = True
    setattr(turn.listener.cfg, f"{modes.active_mode()}_share_email", True)
    turn.memory.add_message("user", "Earlier question", diary=False, private_sources={"email"})
    begin(turn, cloud)
    assert _wait_until(lambda: turn.tts.heard)
    turn.listener._stop_reply_in_progress()
    turn.settle()
    assert FIRST not in capsys.readouterr().out
    assert turn.history[-1] == ("assistant", f"{FIRST} {INTERRUPTED}")
    assert not turn.memory.get_pending_chunks()


def test_unknown_tool_outcome_holds_even_a_marked_answer(turn, cloud):
    report = "Please check the window."
    cloud.executor.next = ToolExecutionResult(False, report, outcome_unknown=True)
    begin(turn, cloud, before=lambda model: model.execute("one", {}))
    cloud.gate.release.set()
    turn.settle()
    assert turn.tts.text == report
    assert turn.history[-1] == ("assistant", report)


def test_first_chunk_with_leading_space_does_not_break_off(turn, cloud):
    begin(turn, cloud, text="  " + FIRST + " That", after=lambda model: finish(model, "  " + ANSWER))
    assert _wait_until(lambda: turn.tts.heard)
    cloud.gate.release.set()
    turn.settle()
    assert turn.tts.text == ANSWER


def test_no_deltas_and_questions_still_work(turn, cloud):
    cloud.script = lambda model: finish(model, "Which one?", "needs_user_input")
    turn.ask()
    assert turn.tts.text == "Which one?"
    assert turn.history == [("user", QUERY), ("assistant", "Which one?")]


def test_rejected_draft_cannot_be_spoken_as_a_whole_or_replace_the_confirmed_answer(turn, cloud):
    def script(model):
        start(model)
        delta(model, '{"status":"completed","reply":"A provisional draft')
        model.execute("one", {})
        finish(model)

    cloud.script = script
    turn.ask()
    assert turn.tts.text == ANSWER
    assert [row[0] for row in cloud.executor.calls] == ["one"]


def test_incomplete_message_cannot_lend_its_voice_to_an_earlier_answer(turn, cloud):
    def script(model):
        if hasattr(model, "server"):
            model.say(json.dumps({"status": "completed", "reply": ANSWER}), None)
        start(model)
        delta(model, '{"status":"completed","reply":"' + FIRST + " More")
        if hasattr(model, "server"):
            model.finish()
        else:
            model.result(text=json.dumps({"status": "completed", "reply": ANSWER}))

    cloud.script = script
    turn.ask()
    assert turn.tts.text == f"{FIRST} {BROKE_OFF}"


def test_shutdown_after_storage_cuts_off_queued_speech(turn, cloud):
    turn.tts.seconds = 5
    begin(turn, cloud)
    assert _wait_until(lambda: turn.tts.heard)
    cloud.gate.release.set()
    assert _wait_until(lambda: turn.history and not turn.listener._pending_replies)
    turn.listener.stop()
    assert _wait_until(lambda: turn.tts.cancelled_at, .5)
    assert turn.history[-1] == ("assistant", f"{FIRST} {INTERRUPTED}")


@pytest.mark.parametrize("early", [False, True])
def test_held_answer_can_discuss_control_tags(turn, cloud, early):
    turn.listener.cfg.speak_replies_early = early
    answer = "Use the <think> tag in the prompt."
    cloud.script = lambda model: finish(model, answer)
    turn.ask()
    assert "tag in the prompt" in turn.tts.text
    assert turn.history[-1] == ("assistant", answer)


@pytest.mark.parametrize("tail", ["Use the <think> tag in the prompt.", "The field is tool_calls: a list."])
def test_suspicious_unit_waits_for_validation_then_completes_normally(turn, cloud, tail):
    reply = FIRST + " " + tail + " More details."
    begin(turn, cloud, text=reply, after=lambda model: finish(model, reply))
    assert _wait_until(lambda: turn.tts.heard)
    assert turn.tts.text == FIRST
    cloud.gate.release.set()
    turn.settle()
    assert turn.tts.text.startswith(FIRST) and turn.tts.text.endswith("More details.")
    assert turn.history[-1] == ("assistant", reply)


def test_nonempty_start_cannot_turn_embedded_json_into_speech(turn, cloud):
    def script(model):
        if hasattr(model, "server"):
            codex(model, "item/started", item={"type": "agentMessage", "id": "out",
                                               "phase": "final_answer", "text": "Preface "})
        else:
            claude(model, "content_block_start", index=1, content_block={
                "type": "tool_use", "name": "StructuredOutput", "id": "out", "input": {"other": {}}})
        delta(model, '{"status":"completed","reply":"Embedded answer. Wrong."}')
        finish(model)

    cloud.script = script
    turn.ask()
    assert turn.tts.text == ANSWER


def test_codex_commentary_remains_commentary_if_completion_omits_phase(turn, monkeypatch):
    bridge = Bridge("codex")
    monkeypatch.setattr(modes, "active_mode", lambda: "codex")
    monkeypatch.setattr(runtime, "get_service", lambda: bridge.service)

    def script(model):
        model.answer("completed", ANSWER)
        start(model, "commentary")
        codex(model, "item/completed", item={"id": "out", "type": "agentMessage",
                                             "text": '{"status":"completed","reply":"Interim only."}'})

    bridge.script = script
    try:
        turn.ask()
        assert turn.tts.text == ANSWER
    finally:
        bridge.service.close()


def test_unmarked_codex_prose_after_a_completed_answer_does_not_replace_speech(turn, monkeypatch):
    bridge = Bridge("codex")
    monkeypatch.setattr(modes, "active_mode", lambda: "codex")
    monkeypatch.setattr(runtime, "get_service", lambda: bridge.service)

    def script(model):
        wire = json.dumps({"status": "completed", "reply": ANSWER})
        start(model)
        delta(model, wire)
        codex(model, "item/completed", item={"id": "out", "type": "agentMessage", "text": wire})
        model.say("Additional prose.", phase=None)

    bridge.script = script
    try:
        turn.ask()
        assert turn.tts.text == ANSWER
        assert turn.history == [("user", QUERY), ("assistant", ANSWER)]
    finally:
        bridge.service.close()


def test_truncated_stream_does_not_join_across_a_gap_or_lose_the_final_answer(monkeypatch):
    from jarvis.codex_bridge import app_server
    from jarvis.claude_bridge import cli

    monkeypatch.setattr(app_server, "MAX_EVENTS", 1)
    monkeypatch.setattr(cli, "MAX_EVENTS", 1)
    server = app_server.AppServerClient("fake")
    child = cli.ClaudeSession("fake", [], session_id="session")
    for _ in range(4):
        server._dispatch(b'{"method":"item/agentMessage/delta","params":{"delta":"text"}}', 1)
        child._dispatch(b'{"type":"stream_event"}')
    server._dispatch(b'{"method":"item/completed"}', 1)
    server._dispatch(b'{"method":"turn/completed"}', 1)
    child._dispatch(b'{"type":"result"}')
    for source in (server, child):
        assert source.poll_event(0)
        assert source.poll_event(0)["kind"] == "stream_gap"
    assert server.poll_event(0)["method"] == "item/completed"
    assert server.poll_event(0)["method"] == "turn/completed"
    assert child.poll_event(0)["type"] == "result"
