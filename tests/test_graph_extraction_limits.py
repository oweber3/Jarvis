"""Complete extraction, including cut-off, replay and local diary integration."""
import json
from types import SimpleNamespace

import pytest

from jarvis.llm.backend import ChatEnd
from jarvis.memory import conversation as conv, graph_ops as ops
from jarvis.memory.db import Database
from jarvis.memory.graph import GraphMemoryStore

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path):
    graph = GraphMemoryStore(str(tmp_path / "graph.db"))
    yield graph
    graph.close()


def _facts(lines):
    return json.dumps([{"branch": "USER", "fact": line} for line in lines])


def _capped_model(*, user_content, max_tokens, **kwargs):
    # One token per four characters. The response cuts off inside a record.
    lines = [line for line in user_content.splitlines() if line.startswith("Project ")]
    return _facts(lines)[:max_tokens * 4]


def test_long_conversation_survives_token_limits_and_replay(store, mock_config, monkeypatch):
    lines = [f"Project {n} has its own independent workshop and a special booking code {n}."
             for n in range(25)]
    monkeypatch.setattr(ops, "call_llm_direct", _capped_model)
    summary = "\n".join(lines)
    result = ops.update_graph_from_dialogue(store, summary, mock_config, "test")
    assert len(result.stored) == len(lines)
    assert store.get_node("user").data.splitlines() == lines
    replay = ops.update_graph_from_dialogue(store, summary, mock_config, "test")
    assert not replay.stored and replay.skipped == len(lines)
    assert store.get_node("user").data.splitlines() == lines


@pytest.mark.parametrize("provider", ["ollama", "openai_compatible"])
def test_complete_looking_cutoff_is_retried_on_smaller_inputs(store, mock_config, monkeypatch, provider):
    mock_config.llm_provider = provider
    lines = ["Project One belongs to Ada.", "Project Two belongs to Bea."]

    def stream_chat(model, messages, **kwargs):
        part = [line for line in lines if line in messages[-1]["content"]]
        reason = "length" if len(part) > 1 else "stop"
        text = _facts(["Partial invention"] if reason == "length" else part)
        meta = {"done_reason": reason} if provider == "ollama" else {"choices": [{"finish_reason": reason}]}
        yield ChatEnd({"message": {"content": text}, **meta})

    monkeypatch.setattr(ops, "get_llm_backend", lambda cfg: SimpleNamespace(stream_chat=stream_chat))
    ops.update_graph_from_dialogue(store, " ".join(lines), mock_config, "test")
    assert store.get_node("user").data.splitlines() == lines


def test_partial_output_never_contributes_a_fact(store, mock_config, monkeypatch):
    lines = ["Project A belongs to Amy.", "Project B belongs to Bob."]

    def incomplete(**kw):
        if all(line in kw["user_content"] for line in lines):
            return _facts(["Partial invention"])[:-1] + ', {"branch":"USER","fact":"Cut'
        return _capped_model(**kw)

    monkeypatch.setattr(ops, "call_llm_direct", incomplete)
    ops.update_graph_from_dialogue(store, "\n".join(lines), mock_config, "test")
    assert store.get_node("user").data.splitlines() == lines


def test_replay_cannot_duplicate_a_fact_by_changing_child(store, mock_config, monkeypatch):
    store.create_node(name="One", description="A", data="Likes chess", parent_id="user")
    other = store.create_node(name="Two", description="B", data="", parent_id="user")
    monkeypatch.setattr(ops, "call_llm_direct", lambda **kw: _facts(["Likes chess"]))
    monkeypatch.setattr(ops, "_llm_pick_best_child", lambda *a, **kw: other.id)
    result = ops.update_graph_from_dialogue(store, "summary", mock_config, "test")
    assert not result.stored and result.skipped == 1
    assert not store.get_node(other.id).data


def test_graph_sees_only_clean_batches_even_on_later_diary_failure(store, mock_config, monkeypatch):
    db = Database(store.db_path)
    mock_config.embedding_model = ""
    memory = conv.DialogueMemory()
    memory.add_message("user", "private", diary=False)
    for n in range(conv.DIARY_BATCH_CHUNKS + 1):
        memory.add_message("user", f"unsanitised {n}")
    answers = iter([("Project A belongs to Amy.", "a"), (None, None)])
    monkeypatch.setattr(conv, "generate_conversation_summary", lambda *a, **kw: next(answers))

    def extract(**kw):
        assert "private" not in kw["user_content"] and "unsanitised" not in kw["user_content"]
        return _capped_model(**kw)

    monkeypatch.setattr(ops, "call_llm_direct", extract)
    try:
        assert conv.update_diary_from_dialogue_memory(db, memory, mock_config, force=True) is None
        assert store.get_node("user").data == "Project A belongs to Amy."
        assert len(memory.get_pending_chunks()) == 1
    finally:
        db.close()


def test_cut_off_outer_object_cannot_replace_a_node(store, mock_config, monkeypatch):
    store.update_node("user", data="Original")
    monkeypatch.setattr(ops, "call_llm_direct", lambda **kw: '{"partial":{"facts":["Poison"]},')
    result = ops.merge_node_data(store, "user", ["Fresh"], mock_config, "test")
    assert not result.success
    assert store.get_node("user").data == "Original"


@pytest.mark.parametrize("operation", ["merge", "split"])
def test_rewrite_length_stop_preserves_original(store, mock_config, monkeypatch, operation):
    original = "Original " * ops.SPLIT_THRESHOLD
    store.update_node("user", data=original)
    replacement = {"facts": ["Poison"]} if operation == "merge" else {
        "summary": "Poison",
        "categories": [{"name": key, "description": key, "facts": [key]} for key in ("A", "B")],
    }

    def stream_chat(*args, **kwargs):
        yield ChatEnd({"message": {"content": json.dumps(replacement)}, "done_reason": "length"})

    monkeypatch.setattr(ops, "get_llm_backend", lambda cfg: SimpleNamespace(stream_chat=stream_chat))
    if operation == "merge":
        assert not ops.merge_node_data(store, "user", ["Fresh"], mock_config, "test").success
    else:
        assert not ops.auto_split_node(store, "user", mock_config, "test")
    assert store.get_node("user").data == original
    assert not store.get_children("user")


def test_twenty_five_turns_reach_graph_through_the_diary(store, mock_config, monkeypatch):
    db = Database(store.db_path)
    mock_config.embedding_model = ""
    memory = conv.DialogueMemory()
    lines = [f"Project {n} has an independent workshop with its own code {n}." for n in range(25)]
    for line in lines:
        memory.add_message("user", line)

    def summarise(chunks, previous, *a, **kw):
        # The diary has a finite word budget. Older facts can fall out of the summary.
        return "\n".join(c.removeprefix("User: ") for c in chunks), "projects"

    monkeypatch.setattr(conv, "generate_conversation_summary", summarise)
    monkeypatch.setattr(ops, "call_llm_direct", _capped_model)
    try:
        assert conv.update_diary_from_dialogue_memory(db, memory, mock_config, force=True)
        assert store.get_node("user").data.splitlines() == lines
        assert not memory.has_pending_chunks()
    finally:
        db.close()


def test_fenced_split_with_extra_keys(store, mock_config, monkeypatch):
    store.update_node("user", data="Original " * ops.SPLIT_THRESHOLD)
    reply = {"summary": "Combined", "extra": 1, "categories": [
        {"name": "One", "description": "First", "facts": ["A"]},
        {"name": "Two", "description": "Second", "facts": ["B"]},
    ]}
    monkeypatch.setattr(ops, "call_llm_direct", lambda **kw: "```json\n" + json.dumps(reply) + "\n```")
    assert ops.auto_split_node(store, "user", mock_config, "test")
    assert {node.data for node in store.get_children("user")} == {"A", "B"}


@pytest.mark.parametrize("provider", ["ollama", "openai_compatible"])
def test_reasoning_can_consume_extraction_cap(provider, mock_config, monkeypatch):
    mock_config.llm_provider = provider

    def stream_chat(model, messages, *, extra_options, **kw):
        reason = "length" if extra_options["max_tokens"] - 700 < 100 else "stop"
        meta = {"done_reason": reason} if provider == "ollama" else {"choices": [{"finish_reason": reason}]}
        yield ChatEnd({"message": {"content": _facts(["Knows Ada"])}, **meta})

    monkeypatch.setattr(ops, "get_llm_backend", lambda cfg: SimpleNamespace(stream_chat=stream_chat))
    assert ops.extract_graph_memories("Ada", mock_config, "test") == [("user", "Knows Ada")]


def test_compatible_picker_has_room_for_hidden_reasoning(store, mock_config, monkeypatch):
    mock_config.llm_provider = "openai_compatible"
    child = store.create_node(name="Music", description="Instruments", data="", parent_id="user")

    def answer(*a, max_tokens, **kw):
        return "1" if max_tokens > 700 else None

    monkeypatch.setattr(ops, "get_llm_backend", lambda cfg: SimpleNamespace(direct=answer))
    chosen = ops.find_best_node(store, "Plays cello", mock_config, "test", branch_root_id="user")
    assert chosen == child.id


def test_unavailable_graph_batch_does_not_skip_later_commits(db, mock_config, monkeypatch):
    memory = conv.DialogueMemory()
    for i in range(conv.DIARY_BATCH_CHUNKS + 1):
        memory.add_message("user", f"item {i}")
    mock_config.embedding_model = ""
    answers = iter([("First", "a"), ("Second", "b")])
    monkeypatch.setattr(conv, "generate_conversation_summary", lambda *a, **kw: next(answers))
    extracted = []

    def graph(**kwargs):
        if kwargs["summary"] == "First":
            raise OSError()
        extracted.append(kwargs["summary"])
        return ops.GraphUpdateResult([], 0)

    monkeypatch.setattr(ops, "update_graph_from_dialogue", graph)
    assert conv.update_diary_from_dialogue_memory(db, memory, mock_config, force=True)
    assert extracted == ["Second"]
