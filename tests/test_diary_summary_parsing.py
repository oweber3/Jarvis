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
