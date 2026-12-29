"""Idle diary repair uses only synthetic local embeddings."""
import threading
import time
from types import SimpleNamespace

import pytest

from jarvis.bridge import modes
from jarvis.llm.ollama import OllamaBackend
from jarvis.memory.db import Database


@pytest.fixture
def diary(tmp_path):
    db = Database(str(tmp_path / "idle.db"))
    yield db
    db.close()


@pytest.fixture
def cfg(diary, monkeypatch):
    monkeypatch.setattr(modes, "active_mode", lambda: "local")
    return SimpleNamespace(db_path=diary.db_path, embedding_model="small",
                           embedding_base_url="http://127.0.0.1:18014")


def install(monkeypatch, fn):
    def embed(self, text, model, timeout_sec):
        assert self.base_url == "http://127.0.0.1:18014" and model == "small"
        return fn(text)
    monkeypatch.setattr(OllamaBackend, "embed", embed)


def found(db):
    return {r["summary"] for r in db.search_hybrid("unrelated", "[1,0]", model="small", top_k=50)}


def test_pauses_and_resumes_after_interruption_without_redoing_rows(diary, cfg, monkeypatch):
    from jarvis.memory.vector_backfill import VectorBackfill, BATCH_SIZE

    names = {f"planet{i}" for i in range(BATCH_SIZE + 2)}
    for i, name in enumerate(sorted(names), 1):
        diary.upsert_conversation_summary(f"2026-01-{i:02}", name)
    busy = threading.Event()
    busy.set()
    embedded = []
    def model(text):
        if text != "ping":
            embedded.append(text.strip())
        return [1., 0.]
    install(monkeypatch, model)
    work = VectorBackfill(cfg, busy.is_set)
    work.run_batch()
    assert not embedded and not found(diary)
    busy.clear()
    work.run_batch()
    assert len(found(diary)) == BATCH_SIZE
    assert {r["summary"] for r in diary.search_hybrid("planet0", None)} == {"planet0"}
    VectorBackfill(cfg, busy.is_set).run_batch()
    assert found(diary) == names and sorted(embedded) == sorted(names)


def test_replaces_incompatible_sets_and_ignores_edits_during_inference(diary, cfg, monkeypatch):
    from jarvis.memory.vector_backfill import VectorBackfill

    for i, (model, vec) in enumerate([("other", [1., 0.]), ("small", [1., 0., 0.]), ("small", [1., 0.])], 1):
        sid = diary.upsert_conversation_summary(f"2026-01-0{i}", f"planet{i}")
        diary.upsert_summary_embedding(sid, vec, model=model)
    with diary.conn:
        diary.conn.execute("UPDATE diary_vectors SET version=0 WHERE summary_id=?", (sid,))
    diary.upsert_conversation_summary("2026-01-04", "before", "old")
    def embed(text):
        if text.startswith("before"):
            diary.upsert_conversation_summary("2026-01-04", "after", "new")
        return [1., 0.]
    install(monkeypatch, embed)
    repair = VectorBackfill(cfg, lambda: False)
    repair.run_batch()
    assert found(diary) == {"planet1", "planet2", "planet3"}
    repair.run_batch()
    assert "after" in found(diary)


def test_cloud_disabled_or_remote_backend_never_loads_a_model(diary, cfg, monkeypatch):
    from jarvis.memory.vector_backfill import VectorBackfill

    monkeypatch.setattr(modes, "active_mode", lambda: "claude")
    diary.upsert_conversation_summary("2026-01-01", "Saturn")
    install(monkeypatch, lambda text: pytest.fail("unexpected embedding"))
    VectorBackfill(cfg, lambda: False).run_batch()
    cfg.claude_share_long_term_memory = True
    cfg.embedding_base_url = "https://example.invalid"
    VectorBackfill(cfg, lambda: False).run_batch()
    assert not found(diary)


def test_a_cold_miss_prepares_the_next_search_only_when_idle(diary, cfg, monkeypatch):
    from jarvis.memory.vector_backfill import VectorBackfill
    from jarvis.memory.search import search

    monkeypatch.setattr(modes, "active_mode", lambda: "codex")
    cfg.codex_share_long_term_memory = True
    sid = diary.upsert_conversation_summary("2026-01-01", "Saturn")
    diary.upsert_summary_embedding(sid, [1., 0.], model="small")
    warm = threading.Event()
    def model(text):
        if text == "ping":
            warm.set()
        if warm.is_set():
            return [1., 0.]
    install(monkeypatch, model)
    busy = threading.Event()
    work = VectorBackfill(cfg, busy.is_set)
    work.run_batch()
    assert warm.is_set()
    warm.clear()
    busy.set()
    assert not search(diary, cfg, "planet", "2026-01-01", "2026-01-01", 2)
    work.run_batch()
    assert not warm.is_set()
    busy.clear()
    work.run_batch()
    assert search(diary, cfg, "planet", "2026-01-01", "2026-01-01", 2)[0]["text"] == "Saturn"


def test_background_retries_and_stops_without_waiting_for_inference(diary, cfg, monkeypatch, capsys):
    from jarvis.memory import vector_backfill

    monkeypatch.setattr(vector_backfill, "IDLE_SECONDS", 0.02)
    monkeypatch.setattr(vector_backfill, "RETRY_SECONDS", 0.03)
    diary.upsert_conversation_summary("2026-01-01", "Saturn")
    diary.upsert_conversation_summary("2026-01-02", "Mars")
    unavailable, started, release = threading.Event(), threading.Event(), threading.Event()
    def embed(text):
        if not unavailable.is_set():
            unavailable.set()
            raise RuntimeError("synthetic provider failure")
        if text.startswith("Mars"):
            started.set()
            release.wait(3)
        return [1., 0.]
    install(monkeypatch, embed)
    work = vector_backfill.start(cfg, lambda: False)
    try:
        assert started.wait(2) and found(diary) == {"Saturn"}
        before = time.monotonic()
        work.stop()
        assert time.monotonic() - before < .25
    finally:
        release.set()
        work.stop()
    assert not capsys.readouterr().out
    assert found(diary) == {"Saturn"}


def test_cloud_listener_leaves_embedding_warmup_to_idle_worker(monkeypatch):
    from test_voice_listener import _make_listener_for_warmup

    monkeypatch.setattr(modes, "active_mode", lambda: "claude")
    listener = _make_listener_for_warmup(chat_model="", judge_model=None, embed_model="small")
    listener.cfg.tool_selection_strategy = "all"
    monkeypatch.setattr(OllamaBackend, "embed", lambda *a, **kw: [1.])
    for thread in listener._start_llm_warmup():
        thread.join(timeout=2)
    assert "embed" not in listener._llm_warmup_results


def test_transport_cancellation_leaves_repair_ready_to_resume(diary, cfg, monkeypatch):
    from jarvis.llm.errors import RequestCancelled
    from jarvis.memory.vector_backfill import VectorBackfill

    busy = threading.Event()
    diary.upsert_conversation_summary("2026-01-01", "Mars")
    def interrupt(text):
        if text != "ping":
            busy.set()
            raise RequestCancelled()
        return [1., 0.]
    install(monkeypatch, interrupt)
    repair = VectorBackfill(cfg, busy.is_set)
    repair.run_batch()
    assert not found(diary)
    busy.clear()
    install(monkeypatch, lambda text: [1., 0.])
    repair.run_batch()
    assert found(diary) == {"Mars"}


def test_stop_during_query_embedding_releases_the_search_slot(diary, cfg, monkeypatch):
    from jarvis.llm.errors import RequestCancelled
    from jarvis.memory.search import search

    diary.upsert_conversation_summary("2026-01-01", "Mars")
    def interrupt(text):
        raise RequestCancelled()
    install(monkeypatch, interrupt)
    with pytest.raises(RequestCancelled):
        search(diary, cfg, "Mars", "2026-01-01", "2026-01-01", .5)
    install(monkeypatch, lambda text: None)
    assert search(diary, cfg, "Mars", "2026-01-01", "2026-01-01", 1)[0]["text"] == "Mars"
