"""Diary vectors belong to one database, embedding model, dimension and format."""

import shutil
import sqlite3
from types import SimpleNamespace

import pytest

from jarvis.memory import conversation
from jarvis.memory.db import Database


@pytest.fixture
def diary(tmp_path):
    db = Database(str(tmp_path / "diary.db"))
    yield db
    db.close()


@pytest.mark.parametrize("query, sentence", [("собака", "Моя собака дома."), ("京都", "来月は京都に行く。")])
@pytest.mark.parametrize("vectors", [False, True])
def test_unicode_search_is_relevant(diary, monkeypatch, query, sentence, vectors):
    sid = diary.upsert_conversation_summary("2021-04-12", sentence)
    diary.upsert_conversation_summary("2024-04-12", "A recent unrelated meeting")
    cfg = SimpleNamespace(embedding_model="test" if vectors else "")
    if vectors:
        monkeypatch.setattr(conversation, "_embed_text", lambda *a, **k: [1., 0.])
        diary.upsert_summary_embedding(sid, [1., 0.], model="test")
    assert sentence in conversation.search_conversation_memory_by_keywords(
        diary, [query], cfg, max_results=1)[0]


@pytest.mark.parametrize("numpy_only", [True, False])
def test_short_vectors_and_model_changes_survive_reopening(tmp_path, monkeypatch, numpy_only):
    if numpy_only:
        monkeypatch.setattr("jarvis.utils.fast_vector_store.faiss", None)
    path = str(tmp_path / "models.db")
    db = Database(path)
    first = db.upsert_conversation_summary("2024-01-01", "Saturn")
    second = db.upsert_conversation_summary("2024-01-02", "Jupiter")
    db.upsert_summary_embedding(first, [1., 0.], model="first")
    db.upsert_summary_embedding(second, [1., 0.], model="second")
    db.close()
    db = Database(path)
    try:
        for model, expected in (("first", first), ("second", second)):
            assert [r["id"] for r in db.search_hybrid("惑星", "[1,0]", model=model)] == [expected]
        assert db.search_hybrid("planet", "[1,0,0]", model="second") == []
        assert db.search_hybrid("planet", "[1,0]", model="third") == []
        assert db.search_hybrid("Saturn", "[1,0]", model="third")[0]["id"] == first
        db.conn.execute("UPDATE diary_vectors SET version = version + 1")
        assert db.search_hybrid("planet", "[1,0]", model="first") == []
    finally:
        db.close()


def test_copy_of_existing_database_keeps_text_but_never_guesses_model(tmp_path):
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE conversation_summaries(id INTEGER PRIMARY KEY, date_utc TEXT, ts_utc TEXT,
              summary TEXT, topics TEXT, source_app TEXT, UNIQUE(date_utc, source_app));
            INSERT INTO conversation_summaries VALUES (3,'2024-02-01','stamp','Saturn',NULL,'jarvis');
            CREATE TABLE python_vector_store(summary_id INTEGER PRIMARY KEY, vector_json TEXT);
            INSERT INTO python_vector_store VALUES (3,'[1,0]');
        """)
    conn.close()
    copied = shutil.copy(path, tmp_path / "copy.db")
    db = Database(str(copied))
    try:
        assert db.search_hybrid("Saturn", None)[0]["id"] == 3
        assert db.search_hybrid("planet", "[1,0]", model="first") == []
    finally:
        db.close()


@pytest.mark.parametrize("kind", ["direct", "keywords", "date", "semantic"])
def test_calendar_day_bounds_apply_before_both_candidate_limits(diary, monkeypatch, kind):
    cfg = SimpleNamespace(embedding_model="test" if kind == "semantic" else "")
    monkeypatch.setattr(conversation, "_embed_text", lambda *a, **k: [1., 0.])
    for i in range(60):
        sid = diary.upsert_conversation_summary(f"2025-{1+i//20:02}-{1+i%20:02}", "project")
        if cfg.embedding_model:
            diary.upsert_summary_embedding(sid, [1., 0.], model="test")
    sid = diary.upsert_conversation_summary("2001-04-02", "earliest project details")
    if cfg.embedding_model:
        diary.upsert_summary_embedding(sid, [0.8, 0.2], model="test")
    bounds = dict(from_time="2001-04-02T22:00:00-05:00", to_time="2001-04-02", max_results=1)
    if kind == "keywords":
        results = conversation.search_conversation_memory_by_keywords(diary, ["project"], cfg, **bounds)
    else:
        query = {"direct": "project", "date": None, "semantic": "agenda"}[kind]
        results = conversation.search_conversation_memory(diary, cfg, search_query=query, **bounds)
    assert len(results) == 1 and "earliest" in results[0]


def test_search_logs_counts_only(diary, monkeypatch):
    lines = []
    monkeypatch.setattr(conversation, "debug_log", lambda message, *_: lines.append(message))
    diary.upsert_conversation_summary("2024-01-01", "sensitive result")
    cfg = SimpleNamespace(embedding_model="")
    assert conversation.search_conversation_memory_by_keywords(diary, ["sensitive"], cfg)
    assert lines and "sensitive" not in str(lines)


def test_nonstandard_dimension_semantic_only(tmp_path, monkeypatch):
    cfg = SimpleNamespace(embedding_model="small")
    monkeypatch.setattr(conversation, "generate_conversation_summary",
                        lambda *a, **k: ("Quasars.", "space, science, stars"))
    monkeypatch.setattr(conversation, "_embed_text", lambda *a, **k: [1., 0., 0.])
    db = Database(str(tmp_path / "small.db"))
    try:
        conversation.update_daily_conversation_summary(db, ["User: quasars"], cfg)
        assert conversation.get_relevant_conversation_context(db, "astronomy", cfg)
        cfg.embedding_model = "other"
        assert not conversation.get_relevant_conversation_context(db, "astronomy", cfg)
    finally:
        db.close()
