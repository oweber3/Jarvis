"""Competing diary writers must only build on committed text."""
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from threading import Event

import pytest

from jarvis.memory import conversation as conv
from jarvis.memory.db import Database
from jarvis.memory.graph_ops import GraphUpdateResult

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def offline(mock_config, monkeypatch):
    mock_config.embedding_model = ""
    monkeypatch.setattr("jarvis.memory.graph_ops.update_graph_from_dialogue",
                        lambda **kwargs: GraphUpdateResult([], 0))


@pytest.mark.parametrize("shutdown", [False, True])
def test_competing_flushes(tmp_path, mock_config, monkeypatch, shutdown):
    path = str(tmp_path / "diary.db")
    first, second = Database(path), Database(path)
    started, release = Event(), Event()
    a, b = conv.DialogueMemory(), conv.DialogueMemory()
    a.add_message("user", "watercolour")
    b.add_message("user", "climbing")

    def summarise(chunks, previous, *args, **kw):
        if "watercolour" in chunks[0]:
            started.set()
            assert release.wait(5)
        return (previous or "") + chunks[0], "hobbies"

    monkeypatch.setattr(conv, "generate_conversation_summary", summarise)
    try:
        with ThreadPoolExecutor(2) as pool:
            writer = pool.submit(conv.update_diary_from_dialogue_memory, first, a, mock_config, force=True)
            try:
                assert started.wait(3)
                contender = pool.submit(conv.update_diary_from_dialogue_memory, second, b, mock_config,
                                        force=True, total_timeout_sec=0.05 if shutdown else None)
                if shutdown:
                    assert contender.result(timeout=1) is None
                    assert b.has_pending_chunks()
                else:
                    # Give an unlocked writer time to overwrite from the stale snapshot.
                    wait([contender], timeout=0.1)
            finally:
                release.set()
            assert writer.result(timeout=3)
            if shutdown:
                assert conv.update_diary_from_dialogue_memory(second, b, mock_config, force=True)
            else:
                assert contender.result(timeout=3)
        entry = first.get_all_conversation_summaries()[0]["summary"]
        assert "watercolour" in entry and "climbing" in entry
        assert not a.has_pending_chunks() and not b.has_pending_chunks()
    finally:
        first.close()
        second.close()


def test_sweep_does_not_restore_a_stale_snapshot(db, mock_config, monkeypatch):
    day = datetime.now().date().isoformat()
    db.upsert_conversation_summary("2001-01-01", "Early", "a")
    db.upsert_conversation_summary(day, "Old", "b")
    monkeypatch.setattr(conv, "_rewrite_diary_summary", lambda original, *a, **kw: original + " cleaned")
    sweep = conv.rewrite_all_diary_summaries(db, mock_config)
    next(sweep)
    monkeypatch.setattr(conv, "generate_conversation_summary", lambda *a, **kw: ("New", "c"))
    assert conv.update_daily_conversation_summary(db, ["User: new"], mock_config)
    list(sweep)
    assert db.get_conversation_summary(day)["summary"] == "New cleaned"


def test_viewer_deletion_waits_for_inflight_writer(tmp_path, mock_config, monkeypatch):
    pytest.importorskip("flask")
    from desktop_app import memory_viewer

    path = str(tmp_path / "viewer.db")
    db = Database(path)
    day = datetime.now().date().isoformat()
    sid = db.upsert_conversation_summary(day, "Old", "a")
    monkeypatch.setattr(memory_viewer, "_get_db_path", lambda: path)
    monkeypatch.setattr(memory_viewer, "_db_conn", None)
    started, release = Event(), Event()

    def summarise(*a, **kw):
        started.set()
        assert release.wait(5)
        return "New", "b"

    monkeypatch.setattr(conv, "generate_conversation_summary", summarise)
    try:
        with ThreadPoolExecutor(2) as pool:
            save = pool.submit(conv.update_daily_conversation_summary, db, ["User: new"], mock_config)
            try:
                assert started.wait(3)
                delete = pool.submit(memory_viewer.app.test_client().delete, f"/api/memory/{sid}")
                wait([delete], timeout=0.1)
            finally:
                release.set()
            assert save.result(timeout=3)
            assert delete.result(timeout=3).status_code == 200
        assert db.get_conversation_summary(day) is None
    finally:
        memory_viewer.get_db().close()
        db.close()


def test_completed_batch_survives_abrupt_process_exit(tmp_path, mock_config, monkeypatch):
    import os
    import subprocess
    import sys

    path = str(tmp_path / "interrupted.db")
    # A child process has only its own import path, wherever this one found Jarvis.
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
    child = """
import os
import sys
from types import SimpleNamespace
from jarvis.memory import conversation as conv
from jarvis.memory.db import Database

db = Database(sys.argv[1])
conv.generate_conversation_summary = lambda *a, **kw: ("Committed", "test")
conv.update_daily_conversation_summary(
    db, ["turn"] * (conv.DIARY_BATCH_CHUNKS + 1), SimpleNamespace(embedding_model=""),
    on_batch_stored=lambda count: os._exit(42))
"""
    assert subprocess.run([sys.executable, "-c", child, path], env=env, timeout=20).returncode == 42
    db = Database(path)
    try:
        assert db.get_all_conversation_summaries()[0]["summary"] == "Committed"
        monkeypatch.setattr(conv, "generate_conversation_summary",
                            lambda chunks, previous, *a, **kw: (previous + " continued", "test"))
        assert conv.update_daily_conversation_summary(db, ["next"], mock_config, total_timeout_sec=2)
        assert db.get_all_conversation_summaries()[0]["summary"] == "Committed continued"
    finally:
        db.close()


def test_shutdown_can_save_during_a_periodic_graph_update(tmp_path, mock_config, monkeypatch):
    path = str(tmp_path / "shutdown.db")
    db = Database(path)
    memory = conv.DialogueMemory(inactivity_timeout=0)
    memory.add_message("user", "first")
    started, release = Event(), Event()
    overlaps = []

    def graph(**kwargs):
        if started.is_set() and not release.is_set():
            overlaps.append(kwargs["summary"])
        started.set()
        release.wait(5)
        return GraphUpdateResult([], 0)

    monkeypatch.setattr("jarvis.memory.graph_ops.update_graph_from_dialogue", graph)
    monkeypatch.setattr(conv, "generate_conversation_summary",
                        lambda chunks, previous, *a, **kw: ((previous or "") + chunks[0], "tag"))
    try:
        with ThreadPoolExecutor(2) as pool:
            periodic = pool.submit(conv.update_diary_from_dialogue_memory, db, memory, mock_config)
            try:
                assert started.wait(3)
                memory.add_message("user", "second")
                shutdown = pool.submit(conv.update_diary_from_dialogue_memory, db, memory, mock_config,
                                       force=True, total_timeout_sec=0.5)
                assert shutdown.result(timeout=1.5)
                assert not memory.has_pending_chunks()
                assert db.get_all_conversation_summaries()[0]["summary"] == "User: firstUser: second"
                assert not overlaps
            finally:
                release.set()
            assert periodic.result(timeout=3)
    finally:
        db.close()


@pytest.mark.parametrize("busy_in", ["diary", "graph"])
def test_busy_delete_returns_promptly_and_can_be_retried(tmp_path, mock_config, monkeypatch, busy_in):
    pytest.importorskip("flask")
    from desktop_app import memory_viewer

    path = str(tmp_path / "busy.db")
    db = Database(path)
    memory = conv.DialogueMemory()
    memory.add_message("user", "new")
    day = datetime.now().date().isoformat()
    sid = db.upsert_conversation_summary(day, "Old", "a")
    monkeypatch.setattr(memory_viewer, "_get_db_path", lambda: path)
    monkeypatch.setattr(memory_viewer, "_db_conn", None)
    started, release = Event(), Event()

    def block(phase):
        if phase == busy_in:
            started.set()
            release.wait(5)

    def summarise(*a, **kw):
        block("diary")
        return "Saved", "topic"

    def graph(**kw):
        block("graph")
        return GraphUpdateResult([], 0)

    monkeypatch.setattr(conv, "generate_conversation_summary", summarise)
    monkeypatch.setattr("jarvis.memory.graph_ops.update_graph_from_dialogue", graph)
    client = memory_viewer.app.test_client()
    try:
        with ThreadPoolExecutor(2) as pool:
            writer = pool.submit(conv.update_diary_from_dialogue_memory, db, memory, mock_config, force=True)
            try:
                assert started.wait(3)
                response = pool.submit(client.delete, f"/api/memory/{sid}").result(timeout=1.5)
                assert response.status_code == 409
                assert "try again" in response.get_json()["error"].lower()
                assert db.get_conversation_summary(day) is not None
            finally:
                release.set()
            assert writer.result(timeout=3)
        assert client.delete(f"/api/memory/{sid}").status_code == 200
        assert db.get_conversation_summary(day) is None
    finally:
        memory_viewer.get_db().close()
        db.close()


def test_viewer_import_drops_snapshot_deleted_before_extraction(tmp_path, mock_config, monkeypatch):
    pytest.importorskip("flask")
    from desktop_app import memory_viewer
    from jarvis.memory.graph import GraphMemoryStore

    path = str(tmp_path / "gone.db")
    db = Database(path)
    store = GraphMemoryStore(path)
    sid = db.upsert_conversation_summary("2024-01-01", "Deleted", "tag")
    extracted = []

    def graph(**kw):
        extracted.append(kw["summary"])
        return GraphUpdateResult([], 0)

    monkeypatch.setattr("jarvis.config.load_settings", lambda: mock_config)
    monkeypatch.setattr(memory_viewer, "_get_db_path", lambda: path)
    monkeypatch.setattr(memory_viewer, "get_graph_store", lambda: store)
    monkeypatch.setattr(memory_viewer, "_db_conn", None)
    monkeypatch.setattr("jarvis.memory.graph_ops.update_graph_from_dialogue", graph)
    client = memory_viewer.app.test_client()
    try:
        response = client.post("/api/graph/import-diary", buffered=False)
        assert client.delete(f"/api/memory/{sid}").status_code == 200
        assert b"complete" in response.get_data()
        assert not extracted
        assert not db.get_all_conversation_summaries()
    finally:
        memory_viewer.get_db().close()
        store.close()
        db.close()
