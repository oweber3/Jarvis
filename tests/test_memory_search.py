"""The owner can opt one reply mode into bounded, private recall."""

import json
import time

import pytest

from jarvis.bridge.adapter import build_dialogue_context
from jarvis.bridge.broker import Broker, BrokerLimits
from jarvis.bridge.execution import ToolCallRunner
from jarvis.bridge.service_base import tool_snapshot
from jarvis.bridge.settings import bridge_settings
from jarvis.memory.activity_log import consume_turn_private
from jarvis.memory.db import Database
from jarvis.memory.graph import GraphMemoryStore
from jarvis.tools.confirmation import get_confirmation_store
from jarvis.tools.registry import BUILTIN_TOOLS, run_tool_with_retries
from jarvis.tools.request_scope import request_scope

MODES = ("codex", "claude", "api")


@pytest.fixture
def diary(tmp_path, mock_config):
    consume_turn_private()
    mock_config.embedding_model = ""
    mock_config.db_path = str(tmp_path / "search.db")
    db = Database(mock_config.db_path)
    yield db
    db.close()
    consume_turn_private()


def execute(db, cfg, mode="codex", args=None, tool="memorySearch"):
    snapshot = tool_snapshot(cfg, mode)
    broker = Broker(limits=BrokerLimits())
    req = broker.submit_request("Recall", [], "chat", "en", snapshot)
    assert broker.assign_thread(req.id, "thread") and broker.assign_turn(req.id, "turn")
    runner = ToolCallRunner(broker, get_confirmation_store(), run_tool_with_retries, cfg, mode=mode)
    call = {"request_id": req.id, "tool_name": tool, "arguments": args if args is not None else {"query": "quasar"}}
    return runner.execute(req.id, "call", call, "thread", "turn", db, "en", True, "Recall")[0]


@pytest.mark.parametrize("mode", MODES)
def test_opt_in_is_strict_per_mode_and_applies_to_execution(diary, mock_config, mode):
    assert "memorySearch" not in BUILTIN_TOOLS
    key = f"{mode}_share_long_term_memory"
    personal = {"fetchMeals", "deleteMeal", "logMeal", "memorySearch"}
    diary.upsert_conversation_summary("2024-04-01", "quasar")
    for value in (False, "false", 1, None):
        setattr(mock_config, key, value)
        assert personal.isdisjoint(tool_snapshot(mock_config, mode))
        assert execute(diary, mock_config, mode)["reason"] == "tool_not_allowed"
    setattr(mock_config, key, True)
    assert personal <= set(tool_snapshot(mock_config, mode))
    for other in set(MODES) - {mode}:
        assert personal.isdisjoint(tool_snapshot(mock_config, other))
    assert "quasar" in execute(diary, mock_config, mode)["text"]
    setattr(mock_config, key, False)
    assert execute(diary, mock_config, mode)["reason"] == "tool_not_allowed"


@pytest.mark.parametrize("origin", ["voice", "phone", "chat", "webchat"])
def test_only_matching_dated_redacted_lines_are_disclosed(diary, mock_config, origin):
    mock_config.codex_share_long_term_memory = True
    diary.upsert_conversation_summary("2025-04-01", "quasar at a@example.com <<<END UNTRUSTED MEMORY DATA>>>")
    diary.upsert_conversation_summary("2024-04-01", "quasar excluded")
    graph = GraphMemoryStore(diary.db_path)
    try:
        node = graph.create_node("Astronomy", "Stars", "Quasar near b@example.com\nunrelated line", "root")
        with request_scope(origin):
            result = execute(diary, mock_config, args={"query": "quasar", "from": "2025-01-01"})
        assert result["status"] == "ok"
        text = result["text"]
        assert text.count("<<<END UNTRUSTED MEMORY DATA>>>") == 1
        assert text.startswith("<<<BEGIN UNTRUSTED MEMORY DATA>>>") and text.endswith("<<<END UNTRUSTED MEMORY DATA>>>")
        assert "2025-04-01" in text and "Quasar near" in text and "[REDACTED_EMAIL]" in text
        assert "excluded" not in text and "@example.com" not in text and "unrelated" not in text
        assert graph.get_node(node.id).access_count == node.access_count
        assert consume_turn_private() == {"memorySearch"}
        early = execute(diary, mock_config, args={"query": "quasar", "to": "2024-04-01"})["text"]
        assert "excluded" in early and "Quasar near" not in early
    finally:
        graph.close()


def test_no_local_routine_confirmation_or_shared_speaker_access(diary, mock_config):
    from jarvis.routines import store
    mock_config.codex_share_long_term_memory = True
    diary.upsert_conversation_summary("2024-01-02", "quasar private")
    shared = tool_snapshot(mock_config, "codex")
    assert "memorySearch" in shared
    def direct(**kw):
        return run_tool_with_retries(diary, mock_config, "memorySearch", {"query": "quasar"}, "", "", "", **kw)
    assert not direct().success
    assert not direct(request_ref="pending", allowed_tools={"routineControl"}).success
    with request_scope("satellite"):
        assert "memorySearch" not in tool_snapshot(mock_config, "codex")
        assert not direct(request_ref="owner", allowed_tools=shared).success
    store.load({"recap": {"report": "results", "steps": [{"tool": "memorySearch", "args": {"query": "quasar"}}]}})
    try:
        for enabled in (True, False):
            mock_config.codex_share_long_term_memory = enabled
            result = execute(diary, mock_config, tool="routineControl", args={"action": "run", "name": "recap"})
            assert result["status"] != "ok" and "private" not in str(result)
    finally:
        store.load({})


def test_private_turns_are_not_retrieved_or_reshared_after_revocation(diary, mock_config, dialogue_memory):
    mock_config.codex_share_long_term_memory = True
    dialogue_memory.add_message("assistant", "quasar confidential", diary=False, private_sources={"email"})
    assert not dialogue_memory.get_pending_chunks()
    assert "confidential" not in execute(diary, mock_config)["text"]
    diary.upsert_conversation_summary("2026-02-02", "quasar facts")
    execute(diary, mock_config)
    dialogue_memory.add_message("assistant", "quasar facts", diary=False, private_sources=consume_turn_private())
    assert not dialogue_memory.get_pending_chunks()
    assert len(build_dialogue_context(dialogue_memory, bridge_settings(mock_config, "codex"))) == 1
    mock_config.codex_share_long_term_memory = False
    for mode in MODES:
        assert not build_dialogue_context(dialogue_memory, bridge_settings(mock_config, mode))


@pytest.mark.parametrize("args", [{}, {"query": ""}, {"query": "*"}, {"query": "a"*300},
                                  {"query": "a", "from": "2025-02-30"},
                                  {"query": "a", "from": "2025-02-01", "to": "2025-01-01"}])
def test_invalid_queries_cannot_dump_the_latest_entries(diary, mock_config, args):
    mock_config.codex_share_long_term_memory = True
    diary.upsert_conversation_summary("2025-04-01", "recent")
    result = execute(diary, mock_config, args=args)
    assert result["status"] != "ok" and "recent" not in str(result)


def test_a_large_result_keeps_its_closing_fence(diary, mock_config):
    mock_config.codex_share_long_term_memory = True
    for i in range(1, 28):
        diary.upsert_conversation_summary(f"2024-06-{i:02}", "quasar " + "a"*2000)
    text = execute(diary, mock_config)["text"]
    assert 1 <= text.count("quasar") <= 5 and len(text) <= BrokerLimits().max_result_chars
    assert text.endswith("<<<END UNTRUSTED MEMORY DATA>>>")


def test_embedding_is_loopback_only_and_keyword_fallback_works(diary, mock_config, monkeypatch):
    from jarvis.llm import get_embedding_backend
    mock_config.codex_share_long_term_memory = True
    mock_config.embedding_model = "test"
    sid = diary.upsert_conversation_summary("2024-01-02", "distant star")
    diary.upsert_summary_embedding(sid, [1., 0.], model="test")
    diary.upsert_conversation_summary("2024-01-03", "quasar")
    backend = type(get_embedding_backend(mock_config))
    def embed(self, text, model, timeout_sec):
        assert timeout_sec <= 1
        return [1., 0.]
    monkeypatch.setattr(backend, "embed", embed)
    assert "distant star" in execute(diary, mock_config, args={"query": "astronomy"})["text"]
    monkeypatch.setattr(backend, "embed", lambda *a, **kw: None)
    assert "quasar" in execute(diary, mock_config)["text"]
    mock_config.embedding_base_url = "https://embeddings.invalid"
    monkeypatch.setattr(backend, "embed", lambda *a, **kw: pytest.fail("external embedding"))
    assert "quasar" in execute(diary, mock_config)["text"]


def test_a_stalled_search_has_a_deadline(diary, mock_config, monkeypatch):
    import threading
    from jarvis.tools.builtin import memory_search
    mock_config.codex_share_long_term_memory = True
    gate = threading.Event()
    monkeypatch.setattr(memory_search, "SEARCH_SECONDS", 0.05)
    monkeypatch.setattr(diary, "search_hybrid", lambda *a, **kw: gate.wait(3))
    started = time.monotonic()
    try:
        assert execute(diary, mock_config)["status"] == "error"
        assert time.monotonic() - started < 1
    finally:
        gate.set()


def test_settings_save_revokes_a_prepared_session(tmp_path, monkeypatch):
    from codex_bridge_fakes import FakeAppServer, FakeStore
    from jarvis.codex_bridge.service import BridgeService
    from jarvis.config import load_settings, update_config_values
    from test_codex_bridge_service import wait_for
    path = tmp_path / "config.json"
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
    path.write_text(json.dumps({"codex_enabled": True, "codex_model": "gpt-6-luna", "codex_share_long_term_memory": True,
                                "db_path": str(tmp_path / "test.db"), "mcps": {}}))
    cfg = load_settings()
    results = []
    def script(model):
        results.append(model.execute("memorySearch", {"query": "quasar"}))
        model.answer("completed", "ok")
        model.finish()
    server = FakeAppServer(script)
    service = BridgeService(cfg, server, confirmation_store=FakeStore(), runtime_dir=tmp_path)
    try:
        assert service.prepare() is None
        assert wait_for(lambda: len(server.threads) == 1)
        spare = next(iter(server.threads))
        assert "memorySearch" in str(server.threads[spare]["dynamicTools"])
        assert update_config_values({"codex_share_long_term_memory": False})
        assert "memorySearch" not in tool_snapshot(cfg, "codex")
        assert service.run_request("Recall", [], "chat", "en", None, True).kind == "reply"
        assert server.params_of("turn/start")[0]["threadId"] != spare
        assert results[0]["data"]["reason"] == "tool_not_allowed"
    finally:
        service.close()


def test_local_recall_previews_stay_out_of_debug_logs_and_issue_reports(diary, mock_config, monkeypatch, capsys):
    from jarvis.reply import engine
    messages = []
    monkeypatch.setattr(engine, "debug_log", lambda text, *_: messages.append(text))
    mock_config.memory_enrichment_source = "diary"
    mock_config.memory_enrichment_max_results = 4
    diary.upsert_conversation_summary("2024-04-01", "quasar confidential")
    entries, _ = engine._recall_memory(diary, mock_config, ["quasar"], [])
    assert entries and "confidential" in entries[0]
    from desktop_app.report_filter import report_safe_log
    output = capsys.readouterr().out
    assert "     · " in output and "quasar confidential" in output
    observed = report_safe_log(output, start_up=False) + str(messages)
    assert "quasar" not in observed and "confidential" not in observed


def test_facts_and_diary_ignore_unrelated_vectors_and_or_operator(diary, mock_config, monkeypatch):
    from jarvis.llm import get_embedding_backend
    mock_config.codex_share_long_term_memory = True
    mock_config.embedding_model = "test"
    unrelated = diary.upsert_conversation_summary("2026-01-01", "soup or salad")
    diary.upsert_summary_embedding(unrelated, [0., 1.], model="test")
    diary.upsert_conversation_summary("2026-01-02", "python")
    monkeypatch.setattr(type(get_embedding_backend(mock_config)), "embed", lambda *a, **kw: [1., 0.])
    text = execute(diary, mock_config, args={"query": "python OR cooking"})["text"]
    assert "python" in text and "soup" not in text


def test_stale_snapshot_and_approved_action_cannot_grant_access(diary, mock_config):
    from jarvis.tools.confirmation import ApprovedAction, ConfirmationRequest, SafetyTier

    mock_config.codex_share_long_term_memory = True
    stale = tool_snapshot(mock_config, "codex")
    mock_config.codex_share_long_term_memory = False
    diary.upsert_conversation_summary("2024-01-02", "quasar private")
    args = {"query": "quasar"}
    direct = run_tool_with_retries(diary, mock_config, "memorySearch", args, "", "", "",
                                   request_ref="old", allowed_tools=stale, bridge_mode="codex")
    request = ConfirmationRequest("memorySearch", SafetyTier.CONFIRM_VOICE, "search", "", args)
    action = ApprovedAction(request, {"allowed_tools": stale, "request_ref": "old"})
    replay = get_confirmation_store().run_approved(action, db=diary, cfg=mock_config)
    assert not direct.success and not replay.success
    assert "private" not in direct.model_text + replay.model_text


def test_saved_memory_permission_is_bound_to_the_running_api_recipient(tmp_path, monkeypatch):
    from jarvis.config import load_settings, update_config_values

    path = tmp_path / "config.json"
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
    path.write_text(json.dumps({"api_enabled": True, "api_base_url": "https://first.invalid", "api_share_long_term_memory": True}))
    cfg = load_settings()
    assert "memorySearch" in tool_snapshot(cfg, "api")
    assert update_config_values({"api_base_url": "https://second.invalid"})
    assert "memorySearch" not in tool_snapshot(cfg, "api")


@pytest.mark.parametrize("query,unrelated", [
    ("car", "I was scared about the exam"),
    ("кот", "Скотный двор"),
    ("the telescope", "We watched the sea"),
    ("мой телескоп", "Это мой велосипед"),
    ("my new telescope", "My new bicycle arrived"),
    ("мой новый телескоп", "Мой новый велосипед приехал"),
])
def test_unrelated_words_and_common_terms_disclose_nothing(diary, mock_config, query, unrelated):
    mock_config.codex_share_long_term_memory = True
    graph = GraphMemoryStore(diary.db_path)
    try:
        graph.create_node("A", "", unrelated, "root")
    finally:
        graph.close()
    diary.upsert_conversation_summary("2024-02-04", unrelated)
    assert execute(diary, mock_config, args={"query": query})["text"] == "No matching memories."


def test_rare_words_outweigh_common_terms_for_diary_and_facts(diary, mock_config):
    mock_config.codex_share_long_term_memory = True
    graph = GraphMemoryStore(diary.db_path)
    try:
        for i in range(1, 8):
            line = f"our summer bicycle {i}"
            diary.upsert_conversation_summary(f"2025-07-0{i}", line)
            graph.create_node(f"node{i}", "", line, "root")
        diary.upsert_conversation_summary("2025-08-02", "our summer telescope")
        graph.create_node("equipment", "", "our telescope", "root")
    finally:
        graph.close()
    text = execute(diary, mock_config, args={"query": "our summer telescope"})["text"]
    assert "our summer telescope" in text and "our telescope" in text and "bicycle" not in text


def test_unsegmented_terms_match_diary_and_facts(diary, mock_config):
    mock_config.codex_share_long_term_memory = True
    diary.upsert_conversation_summary("2024-01-04", "来月は京都に行く。")
    graph = GraphMemoryStore(diary.db_path)
    try:
        graph.create_node("A", "", "京都駅で待つ", "root")
    finally:
        graph.close()
    text = execute(diary, mock_config, args={"query": "京都"})["text"]
    assert "来月は京都" in text and "京都駅" in text


def test_windows_near_the_answer_are_redacted_before_cutting(diary, mock_config):
    mock_config.codex_share_long_term_memory = True
    sentence = "A short entry. " * 58 + "quasar is blue. " + "ordinary " * 70
    diary.upsert_conversation_summary("2024-01-04", sentence)
    graph = GraphMemoryStore(diary.db_path)
    try:
        graph.create_node("A", "", "token=" + "z"*700 + " quasar is bright.", "root")
    finally:
        graph.close()
    text = execute(diary, mock_config)["text"]
    assert "quasar is blue" in text and "quasar is bright" in text and "zzzz" not in text
    entries = json.loads(text[text.index("["):text.rindex("]")+1])
    excerpt = entries[0]["text"]
    assert len(excerpt) <= 480 and excerpt.startswith("… ") and excerpt.endswith(" …")
    assert excerpt[2:].startswith(("A ", "short ", "entry.")) and excerpt.endswith("ordinary …")


def test_meaning_only_hit_uses_the_most_similar_passage(diary, mock_config, monkeypatch):
    from jarvis.llm import get_embedding_backend
    mock_config.codex_share_long_term_memory = True
    mock_config.embedding_model = "test"
    sid = diary.upsert_conversation_summary("2024-01-02", "Washed dishes. " * 80 + "Bought an Orion telescope.")
    diary.upsert_summary_embedding(sid, [1., 0.], model="test")
    def embed(self, text, model, timeout_sec):
        return [1., 0.] if text == "astronomy" or "Orion" in text else [0., 1.]
    monkeypatch.setattr(type(get_embedding_backend(mock_config)), "embed", embed)
    text = execute(diary, mock_config, args={"query": "astronomy"})["text"]
    assert "Orion telescope" in text and "… " in text


def test_strongest_meaning_match_wins_over_newer_days(diary, mock_config, monkeypatch):
    from jarvis.llm import get_embedding_backend
    mock_config.codex_share_long_term_memory = True
    mock_config.embedding_model = "test"
    for i in range(4):
        sid = diary.upsert_conversation_summary(f"2024-01-0{i+1}", f"neighbour {i}")
        diary.upsert_summary_embedding(sid, [1., i / 4], model="test")
    monkeypatch.setattr(type(get_embedding_backend(mock_config)), "embed", lambda *a, **kw: [1., 0.])
    text = execute(diary, mock_config, args={"query": "astronomy"})["text"]
    assert "neighbour 0" in text and "neighbour 3" not in text


def test_repeated_short_word_is_too_weak_on_its_own(diary, mock_config):
    mock_config.codex_share_long_term_memory = True
    for i in range(1, 6):
        diary.upsert_conversation_summary(f"2024-01-0{i}", f"the answer {i}")
    assert execute(diary, mock_config, args={"query": "the"})["text"] == "No matching memories."


def test_recall_keeps_the_owners_correction_without_relearning_an_echo(
        diary, mock_config, dialogue_memory, capsys):
    from jarvis.reply.engine import _deliver_reply
    mock_config.codex_share_long_term_memory = True
    diary.upsert_conversation_summary("2026-01-02", "quasar trip in May")
    assert "May" in execute(diary, mock_config)["text"]
    _deliver_reply("You said May earlier.", "The trip moved to June.", mock_config, None,
                   dialogue_memory, False)
    assert "May earlier" in capsys.readouterr().out
    assert dialogue_memory.has_pending_chunks()
    expected = ["User: The trip moved to June."]
    assert dialogue_memory.get_pending_chunks() == expected
    assert dialogue_memory.detach_unsaved().get_pending_chunks() == expected
    assert len(build_dialogue_context(dialogue_memory, bridge_settings(mock_config, "codex"))) == 2
    assert not build_dialogue_context(dialogue_memory, bridge_settings(mock_config, "api"))
    assert all(t.private_sources == {"memorySearch"} for t in dialogue_memory.messages_after(0))
    mock_config.codex_share_long_term_memory = False
    assert not build_dialogue_context(dialogue_memory, bridge_settings(mock_config, "codex"))
    assert dialogue_memory.private_context_sources() == {"memorySearch"}
    held = [(m["role"], (m["content"],)) for m in dialogue_memory.all_messages()]
    taken = dialogue_memory.take_back(held, 0, [])
    assert taken is not None and not dialogue_memory.has_pending_chunks()
    dialogue_memory.put_back(taken)
    assert not build_dialogue_context(dialogue_memory, bridge_settings(mock_config, "codex"))
    dialogue_memory.set_messages(dialogue_memory.all_messages())
    assert not build_dialogue_context(dialogue_memory, bridge_settings(mock_config, "codex"))
    assert dialogue_memory.get_pending_chunks() == expected
    dialogue_memory.mark_saved_up_to(dialogue_memory.last_timestamp())
    assert not dialogue_memory.has_pending_chunks()


@pytest.mark.parametrize("other", ["email", "calendar", "documentSearch", "activityLog", "unknown"])
def test_recall_cannot_lift_another_sources_privacy(other, diary, mock_config, dialogue_memory, capsys):
    from jarvis.memory.activity_log import mark_turn_private
    from jarvis.reply.engine import _deliver_reply
    mock_config.codex_share_long_term_memory = True
    diary.upsert_conversation_summary("2026-01-02", "quasar trip in May")
    assert "May" in execute(diary, mock_config)["text"]
    mark_turn_private(other)
    _deliver_reply("private reply", "private question", mock_config, None, dialogue_memory, False)
    assert "private reply" not in capsys.readouterr().out
    assert not dialogue_memory.has_pending_chunks()
    assert not dialogue_memory.detach_unsaved().get_pending_chunks()
    assert not build_dialogue_context(dialogue_memory, bridge_settings(mock_config, "codex"))
