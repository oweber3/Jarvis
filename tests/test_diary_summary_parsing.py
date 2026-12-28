"""Diary writes accept only complete, well-formed summaries."""
import json
from datetime import datetime
from types import SimpleNamespace

import pytest
import requests

from jarvis.llm.backend import ChatEnd, TextDelta
from jarvis.memory import conversation as conv
from jarvis.memory.graph_ops import GraphUpdateResult

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def offline(mock_config, monkeypatch):
    mock_config.embedding_model = ""
    monkeypatch.setattr("jarvis.memory.graph_ops.update_graph_from_dialogue",
                        lambda **kwargs: GraphUpdateResult([], 0))


def test_multiline_summary_is_stored_whole(db, mock_config, monkeypatch):
    text = "First line.\nSecond line.\n\nThird line."

    def model(cfg, system, prompt, **kw):
        if "SUMMARY:" in prompt:
            return f"SUMMARY: {text}\nTOPICS: a, b, c"
        return json.dumps({"summary": text, "topics": ["a", "b", "c"]})

    monkeypatch.setattr(conv, "_direct_llm", model)
    assert conv.update_daily_conversation_summary(db, ["User: notes"], mock_config)
    assert db.get_all_conversation_summaries()[0]["summary"] == text


@pytest.mark.parametrize("provider", ["ollama", "openai_compatible"])
@pytest.mark.parametrize("reply,reason", [
    ('{"summary":"Replacement","topics":["a"]}', "length"),
    ('{"summary":"Replacement","topics":["a"', "stop"),
    ('{"summary":"Replacement","topics":[null]}', "stop"),
    ('{"summary":"   ","topics":["a"]}', "stop"),
    ('{"summary":"One","summary":"Two","topics":["a"]}', "stop"),
    ('{"summary":"Replacement","topics":["a"]}', "stop"),
])
def test_provider_completion_and_retry(db, mock_config, monkeypatch, provider, reply, reason):
    mock_config.llm_provider = provider
    day = datetime.now().date().isoformat()
    db.upsert_conversation_summary(day, "Original", "old")
    memory = conv.DialogueMemory()
    memory.add_message("user", "new item")
    complete = False

    def stream_chat(model, messages, *, extra_options, **kwargs):
        nonlocal complete
        # A server without grammar support still honours JSON instructions.
        if "format" in extra_options or "response_format" in extra_options:
            response = requests.Response()
            response.status_code = 400
            raise requests.HTTPError(response=response)
        if "json" not in str(messages).lower():
            return
        yield TextDelta(reply)
        meta = {"done_reason": reason} if provider == "ollama" else {"choices": [{"finish_reason": reason}]}
        complete = True
        yield ChatEnd({"message": {"content": reply}, **meta})

    monkeypatch.setattr(conv, "get_llm_backend", lambda cfg: SimpleNamespace(stream_chat=stream_chat))
    result = conv.update_diary_from_dialogue_memory(db, memory, mock_config, force=True, on_token=lambda token: None)
    valid = reason == "stop" and reply == '{"summary":"Replacement","topics":["a"]}'
    assert complete
    assert bool(result) == valid
    assert db.get_conversation_summary(day)["summary"] == ("Replacement" if valid else "Original")
    assert memory.get_pending_chunks() == ([] if valid else ["User: new item"])


def test_each_turn_belongs_to_its_local_day(db, mock_config, monkeypatch):
    memory = conv.DialogueMemory()
    days = [datetime(2024, 1, 1, 23, 30), datetime(2024, 1, 2, 0, 30)]
    for when, note in zip(days, ["before", "after"]):
        with monkeypatch.context() as patch:
            patch.setattr(conv.time, "time", when.timestamp)
            memory.add_message("user", note)
    graph = []

    def record(**kw):
        graph.append((kw["date_utc"], kw["summary"]))
        return GraphUpdateResult([], 0)

    monkeypatch.setattr("jarvis.memory.graph_ops.update_graph_from_dialogue", record)
    monkeypatch.setattr(conv, "generate_conversation_summary", lambda chunks, *a, **kw: (" ".join(chunks), "tags"))
    assert conv.update_diary_from_dialogue_memory(db, memory, mock_config, force=True)
    expected = [("2024-01-01", "User: before"), ("2024-01-02", "User: after")]
    assert [(r["date_utc"], r["summary"]) for r in db.get_all_conversation_summaries()] == expected
    assert graph == expected
    assert not memory.has_pending_chunks()


def test_diary_debug_has_no_text(db, mock_config, monkeypatch):
    logs = []
    monkeypatch.setattr(conv, "debug_log", lambda line, *a: logs.append(line))
    monkeypatch.setattr(conv, "generate_conversation_summary", lambda *a, **kw: ("secret summary", "secret tag"))
    assert conv.update_daily_conversation_summary(db, ["secret turn"], mock_config)
    assert logs and "secret" not in str(logs)


@pytest.mark.parametrize("reply, expected", [
    ('```json\n{"summary":"Good","topics":["x"]}\n```', "Good"),
    ('Here it is:\n{"summary":"Good","topics":["x"],"extra":1}\nDone.', "Good"),
    ('{"outer":{"summary":"Good","topics":["x"]}', None),
    ('{"summary":"A","topics":["x"]} {"summary":"B","topics":["y"]}', None),
    ('[{"summary":"Good","topics":["x"]}]', None),
])
def test_only_one_complete_outer_object(reply, expected, mock_config, monkeypatch):
    monkeypatch.setattr(conv, "_direct_llm", lambda *a, **kw: reply)
    assert conv.generate_conversation_summary(["User: x"], None, mock_config)[0] == expected


@pytest.mark.parametrize("provider", ["ollama", "openai_compatible"])
def test_reasoning_retry_shows_only_the_readable_saved_answer(provider, db, mock_config, monkeypatch):
    mock_config.llm_provider = provider
    summary = "New line:\n\u65e5\u672c\u8a9e \"quoted\" \\ path"
    visible = []

    def stream_chat(model, messages, *, extra_options, **kw):
        # The first 700 generated tokens are hidden reasoning.
        insufficient = extra_options["max_tokens"] - 700 < 100
        reason = "length" if insufficient else "stop"
        text = json.dumps({"summary": "discarded" if insufficient else summary, "topics": ["x"]})
        for char in text:
            yield TextDelta(char)
        meta = {"done_reason": reason} if provider == "ollama" else {"choices": [{"finish_reason": reason}]}
        yield ChatEnd({"message": {"content": text}, **meta})

    monkeypatch.setattr(conv, "get_llm_backend", lambda cfg: SimpleNamespace(stream_chat=stream_chat))
    assert conv.update_daily_conversation_summary(db, ["User: new"], mock_config, on_token=visible.append)
    assert "".join(visible) == summary == db.get_all_conversation_summaries()[0]["summary"]


def test_bad_turn_isolated_while_later_turns_and_days_save(db, mock_config, monkeypatch):
    memory = conv.DialogueMemory()
    for when, note in [(datetime(2024, 2, 1, 22), "first"), (datetime(2024, 2, 1, 23), "difficult"),
                       (datetime(2024, 2, 1, 23, 30), "later"), (datetime(2024, 2, 2, 1), "tomorrow")]:
        with monkeypatch.context() as patch:
            patch.setattr(conv.time, "time", when.timestamp)
            memory.add_message("user", note)
    memory.add_message("user", "private", diary=False)
    recover = False

    def summarise(chunks, previous, *a, **kw):
        if len(chunks) > 1 or (not recover and "difficult" in chunks[0]):
            return None, None
        return (previous or "") + chunks[0], "tag"

    monkeypatch.setattr(conv, "generate_conversation_summary", summarise)
    visible = []
    assert conv.update_diary_from_dialogue_memory(db, memory, mock_config, force=True, on_token=visible.append) is None
    assert memory.get_pending_chunks() == ["User: difficult"]
    assert memory.detach_unsaved().get_pending_chunks() == ["User: difficult"]
    assert memory.should_update_diary()
    assert "".join(visible) == "User: first\n\nUser: firstUser: later\n\nUser: tomorrow"
    recover = True
    assert conv.update_diary_from_dialogue_memory(db, memory, mock_config, force=True)
    assert not memory.has_pending_chunks()
    assert [row["summary"] for row in db.get_all_conversation_summaries()] == [
        "User: firstUser: laterUser: difficult", "User: tomorrow"]


def test_failed_attempts_share_one_batch_deadline(db, mock_config, monkeypatch):
    clock = [0.0]

    def fail(*a, timeout_sec, **kw):
        clock[0] += timeout_sec
        return None, None

    monkeypatch.setattr(conv, "generate_conversation_summary", fail)
    assert conv.update_daily_conversation_summary(
        db, ["a", "b", "c"], mock_config, timeout_sec=2, clock=lambda: clock[0]) is None
    assert clock[0] <= 2


def test_a_timeout_cannot_block_the_same_neighbours_on_every_pass(db, mock_config, monkeypatch):
    memory = conv.DialogueMemory()
    memory.add_message("user", "stuck")
    memory.add_message("user", "save me")
    clock = [0.0]

    def answer(chunks, previous, cfg, *, timeout_sec, **kw):
        if "User: stuck" in chunks:
            clock[0] += timeout_sec
            return None, None
        return "Saved neighbour", "topic"

    monkeypatch.setattr(conv, "generate_conversation_summary", answer)
    for _ in range(2):
        conv.update_diary_from_dialogue_memory(db, memory, mock_config, force=True,
                                               timeout_sec=1, clock=lambda: clock[0])
    assert memory.get_pending_chunks() == ["User: stuck"]
    assert db.get_all_conversation_summaries()[0]["summary"] == "Saved neighbour"


def test_viewer_uses_calendar_days_through_both_clock_changes():
    import os
    import shutil
    import subprocess

    pytest.importorskip("flask")
    from desktop_app import memory_viewer

    node = shutil.which("node")
    if not node:
        pytest.skip("Node is unavailable for the viewer date check")
    page = memory_viewer.index()
    formatter = page[page.index("function formatDate("):page.index("function renderMemories(")]
    script = """
        const NativeDate = Date;
        let now;
        global.Date = class extends NativeDate {
            constructor(...args) { super(...(args.length ? args : [now])); }
        };
    """ + formatter + """
        now = '2026-03-09T00:05:00';
        console.log(formatDate('2026-03-08'));
        now = '2026-11-01T23:55:00';
        console.log(formatDate('2026-11-01'));
        console.log(formatDate('2026-10-31'));
    """
    output = subprocess.check_output([node, "-e", script], text=True,
                                     env={**os.environ, "TZ": "America/Chicago"}, timeout=10)
    assert output.splitlines() == ["Yesterday", "Today", "Yesterday"]
