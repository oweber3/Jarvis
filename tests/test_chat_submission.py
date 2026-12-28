"""Behaviour tests for the text-chat submission path in the daemon.

These verify the contract in ``src/jarvis/webchat/webchat.spec.md``:

- ``submit_text_query`` runs the reply engine with ``tts=None`` and the shared
  global dialogue memory (one conversation for voice + text).
- It is fire-and-forget; results arrive via callbacks, not the return value.
- It fires ``on_start`` (with the redacted query) and ``on_complete`` (with the
  reply or ``None`` on failure).
- It rejects a concurrent submission via ``on_busy`` (one query at a time).
- It never passes unredacted user text to the reply engine or to IPC.

Tests patch ``jarvis.reply.engine.run_reply_engine`` (the canonical location
the daemon imports from at call time) per the conftest note about module
instance identity.
"""

import json
import sys
import threading
import time

import pytest

from jarvis import daemon
from jarvis.memory.conversation import DialogueMemory


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _reset_daemon_globals():
    """Restore daemon module globals between tests."""
    daemon._global_dialogue_memory = None
    daemon._global_cfg = None
    daemon._global_db = None
    daemon._global_stop_requested = False
    daemon._chat_query_lock = threading.Lock()


def _install_dialogue_memory(cfg=None, db=None):
    """Install a DialogueMemory plus optional cfg/db into the daemon globals.

    The contract tests pass mock cfg/db so ``submit_text_query`` can hand
    them to the (patched) reply engine without touching the filesystem.
    """
    dm = DialogueMemory(inactivity_timeout=300, max_interactions=20)
    daemon._global_dialogue_memory = dm
    daemon._global_cfg = cfg
    daemon._global_db = db
    return dm


def _wait_for_complete(events, timeout=5.0):
    """Block until an ``on_complete`` event lands, or time out."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if any(e[0] == "complete" for e in events):
            return
        time.sleep(0.01)
    raise AssertionError("on_complete was not fired within timeout")


@pytest.mark.unit
class TestSubmitTextQueryContract:
    """Core contract: shares memory, no TTS, callbacks fire."""

    def setup_method(self, _method):
        _reset_daemon_globals()

    def teardown_method(self, _method):
        _reset_daemon_globals()

    def test_runs_engine_with_tts_none_and_shared_memory(self, monkeypatch):
        """The worker must call run_reply_engine with tts=None and the global
        DialogueMemory, so text and voice share one conversation."""
        dm = _install_dialogue_memory(cfg=object(), db=object())
        captured = {}

        def fake_engine(db, cfg, tts, text, dialogue_memory, language=None, **kwargs):
            captured["tts"] = tts
            captured["dialogue_memory"] = dialogue_memory
            captured["text"] = text
            captured["language"] = language
            captured["quiet"] = kwargs.get("quiet")
            return "hello from the engine"

        monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", fake_engine)

        events = []
        daemon.submit_text_query(
            "hi there",
            on_start=lambda q: events.append(("start", q)),
            on_complete=lambda r: events.append(("complete", r)),
        )
        _wait_for_complete(events)

        assert captured["tts"] is None
        assert captured["dialogue_memory"] is dm
        assert captured["language"] is None
        assert captured["text"] == "hi there"

    def test_engine_called_with_quiet_so_reply_stays_out_of_logs(self, monkeypatch):
        """Chat queries must run the engine in quiet mode: the engine prints
        the reply to stdout, which subprocess mode forwards to the desktop
        app's general log viewer — a surface outside the chat redaction
        invariant. ``quiet=True`` suppresses that print."""
        _install_dialogue_memory(cfg=object(), db=object())
        captured = {}

        def fake_engine(*args, **kwargs):
            captured["quiet"] = kwargs.get("quiet")
            return "a reply"

        monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", fake_engine)

        events = []
        daemon.submit_text_query(
            "private question",
            on_complete=lambda r: events.append(("complete", r)),
        )
        _wait_for_complete(events)

        assert captured["quiet"] is True

    def test_fires_on_start_with_query_then_on_complete_with_reply(self, monkeypatch):
        """on_start fires first with the query, on_complete fires last with
        the reply text. Ordering matters for the UI."""
        _install_dialogue_memory(cfg=object(), db=object())
        monkeypatch.setattr(
            "jarvis.reply.engine.run_reply_engine",
            lambda *a, **k: "the reply",
        )

        events = []
        daemon.submit_text_query(
            "what is 2+2",
            on_start=lambda q: events.append(("start", q)),
            on_complete=lambda r: events.append(("complete", r)),
        )
        _wait_for_complete(events)

        start_idx = next(i for i, e in enumerate(events) if e[0] == "start")
        complete_idx = next(i for i, e in enumerate(events) if e[0] == "complete")
        assert start_idx < complete_idx
        assert events[start_idx][1] == "what is 2+2"
        assert events[complete_idx][1] == "the reply"

    def test_a_message_sent_as_soon_as_the_reply_arrives_is_accepted(self, monkeypatch):
        """The one-query lock is free by the time ``on_complete`` runs, so a page that sends its next
        message from the reply callback is never told Jarvis is busy."""
        _install_dialogue_memory(cfg=object(), db=object())
        monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", lambda *a, **k: "the reply")
        events = []

        def send_next(reply):
            events.append(("complete", reply))
            if len(events) == 1:
                daemon.submit_text_query("the next one", on_busy=lambda: events.append(("busy", None)),
                                         on_complete=lambda r: events.append(("complete", r)))

        daemon.submit_text_query("first", on_complete=send_next)
        deadline = time.time() + 5
        while time.time() < deadline and len(events) < 2:
            time.sleep(0.01)
        assert events == [("complete", "the reply"), ("complete", "the reply")]

    def test_on_complete_none_when_engine_returns_none(self, monkeypatch):
        """An empty/stop reply surfaces as on_complete(None), not silence."""
        _install_dialogue_memory(cfg=object(), db=object())
        monkeypatch.setattr(
            "jarvis.reply.engine.run_reply_engine", lambda *a, **k: None
        )
        events = []
        daemon.submit_text_query(
            "hi",
            on_complete=lambda r: events.append(("complete", r)),
        )
        _wait_for_complete(events)
        assert events[-1] == ("complete", None)

    def test_on_complete_none_when_engine_raises(self, monkeypatch):
        """An engine exception must not crash the worker; on_complete(None)
        fires so the UI can recover."""
        _install_dialogue_memory(cfg=object(), db=object())
        def boom(*a, **k):
            raise RuntimeError("engine exploded")

        monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", boom)
        events = []
        daemon.submit_text_query(
            "hi",
            on_complete=lambda r: events.append(("complete", r)),
        )
        _wait_for_complete(events)
        assert events[-1] == ("complete", None)

    def test_callbacks_are_optional(self, monkeypatch):
        """With no callbacks registered, submit_text_query still runs the
        engine and returns without error."""
        monkeypatch.setattr(
            "jarvis.reply.engine.run_reply_engine", lambda *a, **k: "ok"
        )
        _install_dialogue_memory(cfg=object(), db=object())
        daemon.submit_text_query("hi")
        time.sleep(0.5)
        # No assertion needed — reaching here without hanging means it worked.

    def test_daemon_not_initialised_fires_complete_none(self, monkeypatch):
        """When the daemon globals are None (daemon not booted), submit_text_query
        fails open with complete(None) so the UI doesn't hang. The engine must
        never be called."""
        called = []
        monkeypatch.setattr(
            "jarvis.reply.engine.run_reply_engine",
            lambda *a, **k: called.append(True),
        )
        # Globals left as None by _reset_daemon_globals.
        events = []
        daemon.submit_text_query(
            "hi", on_complete=lambda r: events.append(("complete", r)),
        )
        _wait_for_complete(events)
        assert events[-1] == ("complete", None)
        assert called == []

    def test_stop_requested_fires_complete_none_and_keeps_lock_free(
        self, monkeypatch,
    ):
        """While the daemon is shutting down (``is_stop_requested()``), a text
        query must fail open with complete(None), never spawn a worker that
        could touch a closed DB, and leave the query lock acquirable for any
        future submission."""
        _install_dialogue_memory(cfg=object(), db=object())
        called = []
        monkeypatch.setattr(
            "jarvis.reply.engine.run_reply_engine",
            lambda *a, **k: called.append(True),
        )
        daemon._global_stop_requested = True
        try:
            events = []
            daemon.submit_text_query(
                "hi", on_complete=lambda r: events.append(("complete", r)),
            )
            _wait_for_complete(events)
            assert events[-1] == ("complete", None)
            assert called == []
            # The lock was never taken, so a follow-up submission can proceed.
            assert daemon._chat_query_lock.acquire(blocking=False)
            daemon._chat_query_lock.release()
        finally:
            daemon._global_stop_requested = False

    def test_empty_or_whitespace_does_not_run_engine(self, monkeypatch):
        """Empty / whitespace input is dropped before the worker spawns; no
        callbacks fire and the engine is never called."""
        called = []
        monkeypatch.setattr(
            "jarvis.reply.engine.run_reply_engine",
            lambda *a, **k: called.append(True),
        )
        _install_dialogue_memory(cfg=object(), db=object())
        events = []
        daemon.submit_text_query(
            "   ", on_start=lambda q: events.append(("start", q)),
            on_complete=lambda r: events.append(("complete", r)),
        )
        time.sleep(0.3)
        assert events == []
        assert called == []

    def test_cancel_drops_reply_and_emits_complete_none(self, monkeypatch):
        """cancel_active_chat_query sets the per-query flag so the worker drops
        the reply (complete(None)) instead of displaying it."""
        _install_dialogue_memory(cfg=object(), db=object())
        started = threading.Event()

        def slow_engine(*a, **k):
            started.set()
            time.sleep(0.3)  # let cancel fire mid-run
            return "the reply that should be dropped"

        monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", slow_engine)
        events = []
        daemon.submit_text_query(
            "hi", on_complete=lambda r: events.append(("complete", r)),
        )
        assert started.wait(timeout=2)
        daemon.cancel_active_chat_query()
        _wait_for_complete(events)
        assert events[-1] == ("complete", None)

    def test_stop_ends_a_running_request_and_frees_the_chat_at_once(self, monkeypatch):
        """Stop is not only a hidden reply: a request that is still working ends at its next check and the
        next message is accepted straight away."""
        from jarvis.reply.cancellation import check_cancelled

        _install_dialogue_memory(cfg=object(), db=object())
        started = threading.Event()

        def working_engine(*a, **k):
            started.set()
            for _ in range(500):  # up to 25 s of work, checking for Stop as the real engine does
                check_cancelled()
                time.sleep(0.05)
            return "finished anyway"

        monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", working_engine)
        events = []
        daemon.submit_text_query("hi", on_complete=lambda r: events.append(("complete", r)))
        assert started.wait(timeout=2)
        stopped_at = time.monotonic()
        daemon.cancel_active_chat_query()
        _wait_for_complete(events, timeout=3)
        assert events[-1] == ("complete", None)
        assert time.monotonic() - stopped_at < 2.0

        monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", lambda *a, **k: "next answer")
        events.clear()
        busy = []
        daemon.submit_text_query("again", on_busy=lambda: busy.append(True),
                                 on_complete=lambda r: events.append(("complete", r)))
        _wait_for_complete(events)
        assert busy == [] and events[-1] == ("complete", "next answer")

    def test_start_event_carries_redacted_query(self, monkeypatch):
        """on_start receives the redacted query, not the raw input. Verifies the
        privacy boundary with a redactable pattern (email)."""
        _install_dialogue_memory(cfg=object(), db=object())
        monkeypatch.setattr(
            "jarvis.reply.engine.run_reply_engine", lambda *a, **k: "ok"
        )
        events = []
        daemon.submit_text_query(
            "my email is test@example.com",
            on_start=lambda q: events.append(("start", q)),
            on_complete=lambda r: events.append(("complete", r)),
        )
        _wait_for_complete(events)
        start_query = next((e[1] for e in events if e[0] == "start"), None)
        assert start_query is not None
        assert "test@example.com" not in start_query
        assert "[REDACTED_EMAIL]" in start_query

    def test_redaction_failure_releases_lock_and_fails_open(self, monkeypatch):
        """If redact() raises on the caller's thread, submit_text_query must
        release the query lock, fire complete(None), and leave the daemon able
        to accept a subsequent submission. A leaked lock would reject every
        future query as busy forever."""
        _install_dialogue_memory(cfg=object(), db=object())
        engine_calls = []
        monkeypatch.setattr(
            "jarvis.reply.engine.run_reply_engine",
            lambda *a, **k: engine_calls.append(True),
        )

        def boom(_text):
            raise RuntimeError("redact exploded")

        monkeypatch.setattr("jarvis.utils.redact.redact", boom)

        events = []
        daemon.submit_text_query(
            "hi", on_complete=lambda r: events.append(("complete", r)),
        )
        _wait_for_complete(events)
        assert events[-1] == ("complete", None)
        assert engine_calls == []

        # The lock must be released so a follow-up submission is accepted.
        assert daemon._chat_query_lock.acquire(blocking=False) is True
        daemon._chat_query_lock.release()
        # _chat_cancel_event must be cleared (not orphaned on the failed query).
        assert daemon._chat_cancel_event is None


@pytest.mark.unit
class TestSubmitTextQueryConcurrency:
    """One query at a time: a second submission is rejected, not queued."""

    def setup_method(self, _method):
        _reset_daemon_globals()

    def teardown_method(self, _method):
        _reset_daemon_globals()

    def test_second_submission_fires_on_busy(self, monkeypatch):
        """While a query is running, a second submission fires on_busy and
        does NOT call the reply engine a second time."""
        _install_dialogue_memory(cfg=object(), db=object())
        call_count = {"n": 0}
        slow_done = threading.Event()

        def slow_engine(*a, **k):
            call_count["n"] += 1
            slow_done.wait(timeout=5)
            return "first reply"

        monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", slow_engine)

        events = []
        on_complete = lambda r: events.append(("complete", r))  # noqa: E731
        on_busy = lambda: events.append(("busy", None))  # noqa: E731

        daemon.submit_text_query("first", on_complete=on_complete, on_busy=on_busy)
        # Give the worker a moment to acquire the lock.
        time.sleep(0.1)
        daemon.submit_text_query("second", on_complete=on_complete, on_busy=on_busy)

        assert ("busy", None) in events
        assert call_count["n"] == 1  # second submission did not run the engine

        # Let the first query finish so the worker thread exits cleanly.
        slow_done.set()
        _wait_for_complete(events)


@pytest.mark.unit
class TestSharedVoiceTextQueryLock:
    """Voice and text run_reply_engine against one dialogue memory, so they
    share ``_chat_query_lock``. The voice path acquires it blocking
    (``daemon.query_lock()``); the text path acquires it non-blocking. This is
    the load-bearing invariant of the "one conversation" design."""

    def setup_method(self, _method):
        _reset_daemon_globals()

    def teardown_method(self, _method):
        _reset_daemon_globals()

    def test_voice_query_lock_blocks_while_text_holds_the_lock(self):
        """While a text query holds _chat_query_lock, the voice path's
        query_lock() context manager must block until it is released."""
        acquired = threading.Event()
        released = threading.Event()
        voice_entered = threading.Event()

        def hold_then_release():
            daemon._chat_query_lock.acquire()
            acquired.set()
            released.wait(timeout=5)
            daemon._chat_query_lock.release()

        holder = threading.Thread(target=hold_then_release)
        holder.start()
        assert acquired.wait(timeout=2)

        def voice_path():
            with daemon.query_lock():
                voice_entered.set()

        voice = threading.Thread(target=voice_path)
        voice.start()
        # Voice must NOT enter while the text path holds the lock.
        assert not voice_entered.wait(timeout=0.3)

        released.set()
        # Voice enters once the lock is released.
        assert voice_entered.wait(timeout=2)
        holder.join(timeout=2)
        voice.join(timeout=2)

    def test_text_submission_rejected_as_busy_while_voice_holds_the_lock(self):
        """While the voice path holds the lock, a text submission is rejected
        via on_busy (non-blocking acquire) rather than queueing."""
        _install_dialogue_memory(cfg=object(), db=object())
        daemon._chat_query_lock.acquire()
        try:
            events = []
            daemon.submit_text_query(
                "during voice",
                on_busy=lambda: events.append("busy"),
                on_complete=lambda r: events.append(("complete", r)),
            )
            assert "busy" in events
        finally:
            daemon._chat_query_lock.release()


@pytest.mark.unit
class TestDaemonShutdownMode:
    """``request_stop`` flags a graceful stop; the final diary save always runs."""

    def setup_method(self, _method):
        _reset_daemon_globals()

    def teardown_method(self, _method):
        _reset_daemon_globals()

    def test_request_stop_requests_graceful_stop(self):
        daemon.request_stop()

        assert daemon.is_stop_requested() is True


@pytest.mark.unit
class TestTurnLine:
    """Every typed request prints a content-free turn line before anything else, so readers of the
    console output (the desktop app's issue report) know where the conversation starts."""

    def setup_method(self, _method):
        _reset_daemon_globals()

    def teardown_method(self, _method):
        _reset_daemon_globals()

    @pytest.mark.parametrize("origin", ["chat", "phone"])
    def test_a_typed_request_starts_with_its_turn_line(self, monkeypatch, capsys, origin):
        _install_dialogue_memory(cfg=object(), db=object())

        def fake_engine(*args, **kwargs):
            print("  🔍 Memory search: private words", flush=True)
            return "reply"

        monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", fake_engine)
        events = []
        daemon.submit_text_query("private words", origin=origin,
                                 on_complete=lambda r: events.append(("complete", r)))
        _wait_for_complete(events)

        lines = capsys.readouterr().out.splitlines()
        assert lines[0] == f"{daemon.TURN_LINE_PREFIX}{origin}"
        assert "private" not in lines[0]


@pytest.mark.unit
class TestWebChatRewind:
    """The web chat's Rewind (``webchat/webchat.spec.md``, Edit, regenerate and Rewind): the conversation goes back
    to just before a stored message of the open chat and the message (as it was, or edited) is asked again, under
    one hold of the query lock. The chat is the record, so the point is found by position, never by matching text,
    and a turn older than memory holds can be asked again too."""

    def setup_method(self, _method):
        _reset_daemon_globals()

    def teardown_method(self, _method):
        _reset_daemon_globals()

    @staticmethod
    def _chat(*texts):
        return [{"role": "user" if i % 2 == 0 else "assistant", "content": t} for i, t in enumerate(texts)]

    @staticmethod
    def _memory_of(history):
        dm = _install_dialogue_memory(cfg=object(), db=object())
        for turn in history:
            dm.add_message(turn["role"], turn["content"])
        return dm

    def _engine(self, monkeypatch, seen):
        def fake_engine(db, cfg, tts, text, dialogue_memory, language=None, **kwargs):
            seen.append((text, [m["content"] for m in dialogue_memory.all_messages()], kwargs.get("origin")))
            return "fresh reply"
        monkeypatch.setattr("jarvis.reply.engine.run_reply_engine", fake_engine)

    def _rewind(self, history, keep, text, events, **extra):
        daemon.rewind_chat_conversation(
            history, keep, text,
            on_rewind=lambda cursor: events.append(("rewind", cursor)),
            on_complete=lambda reply: events.append(("complete", reply)),
            on_busy=lambda: events.append(("busy", None)), **extra)

    def test_the_message_is_asked_again_with_the_conversation_before_it(self, monkeypatch):
        history = self._chat("buy oat milk", "Noted.", "and eggs?", "Eggs too.")
        self._memory_of(history)
        seen, events = [], []
        self._engine(monkeypatch, seen)

        self._rewind(history, 2, "and bread?", events)
        _wait_for_complete(events)

        assert seen == [("and bread?", ["buy oat milk", "Noted."], "chat")]
        assert events[0][0] == "rewind" and isinstance(events[0][1], float)
        assert events[-1] == ("complete", "fresh reply")

    def test_a_message_older_than_memory_holds_brings_back_the_turns_before_it(self, monkeypatch):
        history = self._chat("one", "1", "two", "2", "three", "3")
        self._memory_of(history[4:])  # memory kept only the last exchange
        seen, events = [], []
        self._engine(monkeypatch, seen)

        self._rewind(history, 2, "two again", events)
        _wait_for_complete(events)

        assert seen[0][:2] == ("two again", ["one", "1"])

    def test_turns_memory_holds_redacted_again_still_line_up_with_the_chat(self, monkeypatch):
        from jarvis.utils.redact import redact

        history = self._chat("write to test@example.com", "Done.", "and again", "Again.")
        dm = _install_dialogue_memory(cfg=object(), db=object())
        dm.set_messages([{"role": t["role"], "content": redact(t["content"])} for t in history], saved=True)
        seen, events = [], []
        self._engine(monkeypatch, seen)

        self._rewind(history, 2, "and again", events)
        _wait_for_complete(events)

        assert seen[0][1] == [redact("write to test@example.com"), "Done."]

    def test_the_turns_taken_back_never_reach_the_diary(self, monkeypatch):
        history = self._chat("keep this", "Kept.", "forget this", "Forgotten.")
        dm = self._memory_of(history)
        events = []
        self._engine(monkeypatch, [])

        self._rewind(history, 2, "something else", events)
        _wait_for_complete(events)

        assert [m["content"] for m in dm.detach_unsaved().all_messages()] == ["keep this", "Kept."]

    def test_a_conversation_that_disagrees_with_the_chat_changes_nothing(self, monkeypatch):
        history = self._chat("one", "1", "two", "2")
        dm = self._memory_of(self._chat("one", "1", "something the chat never had", "?"))
        seen, events = [], []
        self._engine(monkeypatch, seen)

        self._rewind(history, 2, "two", events)

        assert events == [("rewind", None)]
        assert seen == [] and len(dm.all_messages()) == 4
        assert not daemon.is_query_running(), "a refused rewind must release the query lock"

    def test_a_query_already_running_answers_busy_and_changes_nothing(self, monkeypatch):
        history = self._chat("one", "1")
        dm = self._memory_of(history)
        events = []
        self._engine(monkeypatch, [])
        daemon._chat_query_lock.acquire()
        try:
            self._rewind(history, 0, "one", events)
        finally:
            daemon._chat_query_lock.release()

        assert events == [("busy", None)]
        assert len(dm.all_messages()) == 2

    def test_private_turns_brought_back_stay_private_with_their_sources(self, monkeypatch):
        history = self._chat("what's on today?", "A dentist at 3.", "and tomorrow?", "Nothing.")
        history[1] = {**history[1], "diary": False, "private_sources": ["calendar"]}
        dm = self._memory_of(history[2:])
        events = []
        self._engine(monkeypatch, [])

        self._rewind(history, 2, "and tomorrow?", events)
        _wait_for_complete(events)

        restored = dm.all_messages()
        assert restored[1]["diary"] is False and restored[1]["private_sources"] == ["calendar"]

    def test_a_phone_request_keeps_its_origin(self, monkeypatch):
        history = self._chat("one", "1")
        self._memory_of(history)
        seen, events = [], []
        self._engine(monkeypatch, seen)

        self._rewind(history, 0, "one", events, origin="phone")
        _wait_for_complete(events)

        assert seen[0][2] == "phone"

    def test_an_announcement_landing_while_the_rewind_checks_is_never_taken_back_in_its_place(self, monkeypatch):
        """A timer or reminder adds its turn without the query lock. Landing while the rewind compares the chat
        with the conversation, it must not be dropped in place of a turn taken back."""
        import jarvis.utils.redact as redact_module

        history = self._chat("one", "1", "two", "2")
        dm = self._memory_of(history)
        seen, events = [], []
        self._engine(monkeypatch, seen)
        real_redact = redact_module.redact
        landed = []

        def redact_while_a_timer_fires(text, *args, **kwargs):
            if not landed:
                landed.append(True)
                dm.add_message("assistant", "Your timer is done.")
            return real_redact(text, *args, **kwargs)

        monkeypatch.setattr(redact_module, "redact", redact_while_a_timer_fires)
        self._rewind(history, 2, "two, reworded", events)

        assert landed
        assert [m["content"] for m in dm.all_messages()] == ["one", "1", "two", "2", "Your timer is done."]
        assert events == [("rewind", None)] and seen == []
        assert not daemon.is_query_running()

    def test_when_the_chat_cannot_take_its_messages_back_the_conversation_is_put_back(self, monkeypatch):
        history = self._chat("one", "1", "two", "2")
        dm = self._memory_of(history)
        unsaved = [m["content"] for m in dm.detach_unsaved().all_messages()]
        seen, events = [], []
        self._engine(monkeypatch, seen)

        def store_fails(cursor):
            events.append(("rewind", cursor))
            dm.add_message("assistant", "Your timer is done.")  # lands after the rewind, before the store fails
            raise OSError("the chat could not take its messages back")

        daemon.rewind_chat_conversation(history, 2, "two, reworded", on_rewind=store_fails,
                                        on_complete=lambda reply: events.append(("complete", reply)))

        assert [m["content"] for m in dm.all_messages()] == ["one", "1", "two", "2", "Your timer is done."]
        assert [m.content for m in dm.messages_after(events[0][1])] == ["Your timer is done."]
        assert [m["content"] for m in dm.detach_unsaved().all_messages()] == unsaved + ["Your timer is done."]
        assert seen == [] and [e[0] for e in events] == ["rewind"]
        assert not daemon.is_query_running()

    def test_a_diary_pass_that_finishes_while_the_rewind_is_undone_is_not_undone_with_it(self):
        """A diary pass runs on its own thread: one that took its turns before the rewind and marks them summarised
        before the rewind is put back must not see them come back as never summarised."""
        from jarvis.memory.conversation import DialogueMemory

        for keep in (2, 0):  # some turns stay, or memory gets the chat's turns before the point instead
            dm = DialogueMemory()
            for role, text in (("user", "one"), ("assistant", "1"), ("user", "two"), ("assistant", "2")):
                dm.add_message(role, text)
            summarised_up_to = dm.last_timestamp()  # the pass took every turn so far
            chat = [(m["role"], (m["content"],)) for m in dm.all_messages()]
            taken = dm.take_back(chat, keep, [])
            dm.mark_saved_up_to(summarised_up_to)  # and finished meanwhile
            dm.put_back(taken)
            assert [m["content"] for m in dm.all_messages()] == ["one", "1", "two", "2"]
            assert dm.detach_unsaved().all_messages() == [], keep

    def test_a_refusal_from_the_chat_puts_back_turns_older_than_memory_held(self, monkeypatch):
        history = self._chat("one", "1", "two", "2", "three", "3")
        history[5] = {**history[5], "diary": False, "private_sources": ["calendar"]}
        dm = self._memory_of([])
        dm.add_message("user", "three")
        dm.add_message("assistant", "3", diary=False, private_sources=["calendar"])
        before = dm.all_messages()
        seen = []
        self._engine(monkeypatch, seen)

        daemon.rewind_chat_conversation(history, 2, "two again", on_rewind=lambda cursor: False)

        assert dm.all_messages() == before
        assert seen == [] and not daemon.is_query_running()
