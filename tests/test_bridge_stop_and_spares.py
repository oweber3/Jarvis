"""Stop, spare sessions and closing for both background bridges (fake Claude Code sessions and a fake
Codex app-server: no real process, no network).

See ``bridge/bridge.spec.md`` (Request lifecycle, Reply path, Cloud models, Reply modes and switching).
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from claude_bridge_fakes import SIGNED_IN, FakeClaude, FakeSession, make_cfg, scripted
from codex_bridge_fakes import LUNA, FakeAppServer, FakeExecutor, FakeStore
from codex_bridge_fakes import make_cfg as codex_cfg
from codex_bridge_fakes import scripted as codex_scripted
from jarvis.bridge.broker import State
from jarvis.claude_bridge.service import ClaudeBridgeService
from jarvis.codex_bridge.service import BridgeService

TOOLS = {
    "getTime": {"description": "time", "inputSchema": {"type": "object", "properties": {}, "required": []}},
}


def wait_for(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def build_claude(script=None, cfg=None, auth_reader=None, factory=None):
    claude = factory or FakeClaude(script)
    service = ClaudeBridgeService(cfg or make_cfg(), claude, executor=FakeExecutor(), confirmation_store=FakeStore(),
                                  tools_provider=lambda c: dict(TOOLS),
                                  auth_reader=auth_reader or (lambda: dict(SIGNED_IN)),
                                  instructions_provider=lambda: "CONTRACT")
    return service, claude


def build_codex(server, cfg=None):
    return BridgeService(cfg or codex_cfg(), server, executor=FakeExecutor(), confirmation_store=FakeStore(),
                         tools_provider=lambda c: dict(TOOLS), runtime_dir=Path("."))


def run(service, text="open word"):
    return service.run_request(text, context=[], origin="voice", language="en", db=None, quiet=False)


def run_in_background(service, text="open word"):
    holder = {}
    worker = threading.Thread(target=lambda: holder.setdefault("out", run(service, text)), daemon=True)
    worker.start()
    return worker, holder


def queued(service):
    return any(r.state is State.QUEUED for r in service.broker._requests.values())


@pytest.mark.unit
class TestStopWhileQueuedBehindTheReadinessCheck:
    """A request that arrives while the readiness check (``prepare``, at start-up or after a model change)
    holds the turn is queued; a stop cancels it (``queued -> cancelled``) and nothing is sent."""

    def test_claude(self):
        gate = threading.Event()

        def slow_auth():
            gate.wait(5.0)
            return dict(SIGNED_IN)

        service, claude = build_claude(scripted(("answer", "completed", "Opened Word.")), auth_reader=slow_auth)
        warm = threading.Thread(target=service.prepare, daemon=True)
        warm.start()
        assert wait_for(lambda: service._turn_lock.locked())
        worker, holder = run_in_background(service)
        try:
            assert wait_for(lambda: queued(service))
            assert service.is_busy(), "a queued request counts as in flight, so a spoken stop reaches it"
            assert service.cancel_active("stop") is True
            # The stopped request ends at once; it does not wait for the readiness check.
            worker.join(1.0)
            assert not worker.is_alive() and not service.is_busy()
        finally:
            gate.set()
            worker.join(10.0)
            warm.join(10.0)
            service.close()

        assert holder["out"].kind == "cancelled"
        assert claude.used() == []
        assert not service.is_busy()

    def test_codex(self):
        gate = threading.Event()

        class SlowPreflight(FakeAppServer):
            def request(self, method, params, timeout_sec):
                if method == "account/read":
                    gate.wait(5.0)
                return super().request(method, params, timeout_sec)

        server = SlowPreflight(codex_scripted(("answer", "completed", "Opened Word.")))
        service = build_codex(server)
        warm = threading.Thread(target=service.prepare, daemon=True)
        warm.start()
        assert wait_for(lambda: service._turn_lock.locked())
        worker, holder = run_in_background(service)
        try:
            assert wait_for(lambda: queued(service))
            assert service.is_busy()
            assert service.cancel_active("stop") is True
            worker.join(1.0)
            assert not worker.is_alive() and not service.is_busy()
        finally:
            gate.set()
            worker.join(10.0)
            warm.join(10.0)
            service.close()

        assert holder["out"].kind == "cancelled"
        assert server.turns == []
        assert not service.is_busy()

    def test_a_request_that_waits_past_its_deadline_unstopped_still_times_out(self):
        gate = threading.Event()

        def slow_auth():
            gate.wait(5.0)
            return dict(SIGNED_IN)

        service, claude = build_claude(scripted(("answer", "completed", "Done.")),
                                       cfg=make_cfg(claude_timeout_sec=0.3), auth_reader=slow_auth)
        warm = threading.Thread(target=service.prepare, daemon=True)
        warm.start()
        assert wait_for(lambda: service._turn_lock.locked())
        try:
            out = run(service)
        finally:
            gate.set()
            warm.join(10.0)
            service.close()
        assert out.kind == "error" and out.reason == "timeout"
        assert claude.used() == []

    def test_with_nothing_running_or_waiting_stop_reports_nothing_cancelled(self):
        service, _ = build_claude(scripted(("answer", "completed", "Done.")))
        try:
            assert service.is_busy() is False
            assert service.cancel_active("stop") is False
        finally:
            service.close()


class _SlowStartClaude(FakeClaude):
    """Sessions created while ``delay_next_sec`` is set take that long to finish their handshake."""

    def __init__(self, script=None):
        super().__init__(script)
        self.delay_next_sec = 0.0

    def __call__(self, session_id, args):
        session = _SlowSession(self, session_id, args, self.delay_next_sec)
        self.delay_next_sec = 0.0
        self.sessions.append(session)
        return session


class _SlowSession(FakeSession):
    def __init__(self, factory, session_id, args, delay):
        super().__init__(factory, session_id, args)
        self._delay = delay

    def _initialise(self, request_id):
        if self._delay:
            time.sleep(self._delay)
        super()._initialise(request_id)


@pytest.mark.unit
class TestSpareStartedWithOldSettings:
    """A spare session or thread started with the old model or effort is closed and never used."""

    def test_a_late_claude_spare_is_closed_and_the_next_request_uses_the_new_model(self, monkeypatch):
        from jarvis.claude_bridge import service as claude_service

        monkeypatch.setattr(claude_service, "_CLOSE_TIMEOUT_SEC", 0.2)
        claude = _SlowStartClaude(scripted(("answer", "completed", "Done.")))
        service, _ = build_claude(cfg=make_cfg(claude_model="sonnet"), factory=claude)
        try:
            original_prestart = service._prestart

            def slow_prestart():
                claude.delay_next_sec = 0.6  # longer than reconfigure waits for a starting spare
                original_prestart()

            service._prestart = slow_prestart
            assert run(service, "hello").kind == "reply"
            service._prestart = original_prestart
            # The spare starts on a background thread: it is the session created with the slow handshake.
            assert wait_for(lambda: any(session._delay for session in claude.sessions))
            late_spare = next(session for session in claude.sessions if session._delay)

            assert service.reconfigure(make_cfg(claude_model="haiku"))
            assert run(service, "hello again").kind == "reply"

            used = claude.used()[-1]
            assert used.arg("--model") == "haiku"
            assert late_spare.arg("--model") == "sonnet"
            assert late_spare.user_texts == [] and late_spare.closes >= 1
        finally:
            service.close()

    def test_a_codex_spare_finishing_after_a_model_change_is_closed_and_never_used(self):
        gate = threading.Event()
        starting = threading.Event()
        holding = {"on": False}

        class SlowSpare(FakeAppServer):
            def request(self, method, params, timeout_sec):
                if method == "thread/start" and holding["on"]:
                    starting.set()
                    gate.wait(5.0)
                return super().request(method, params, timeout_sec)

        other = {"id": "gpt-6-sol", "model": "gpt-6-sol",
                 "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}
        server = SlowSpare(codex_scripted(("answer", "completed", "Done.")), models=[LUNA, other])
        service = build_codex(server)
        try:
            assert service.prepare() is None
            assert wait_for(lambda: server.threads)
            holding["on"] = True
            assert run(service, "hello").kind == "reply"  # its end starts a spare whose thread/start waits
            assert starting.wait(5.0)

            switched = threading.Thread(
                target=lambda: service.reconfigure(codex_cfg(codex_model="gpt-6-sol")), daemon=True)
            switched.start()
            time.sleep(0.2)
            holding["on"] = False
            gate.set()
            switched.join(10.0)
            late_thread = list(server.threads)[-1]
            assert server.threads[late_thread]["model"] == "gpt-6-luna"
            assert late_thread in server.unsubscribed

            assert run(service, "hello again").kind == "reply"
            last_turn = server.params_of("turn/start")[-1]
            assert last_turn["threadId"] != late_thread
            assert server.threads[last_turn["threadId"]]["model"] == "gpt-6-sol"
        finally:
            gate.set()
            service.close()


@pytest.mark.unit
class TestNoProcessAfterClose:
    """A readiness check waiting for a running request when the user switches away starts nothing once
    the turn is free: a closed service starts no process."""

    def test_codex_does_not_restart_its_child(self):
        server = FakeAppServer(codex_scripted(("answer", "completed", "Done.")))
        service = build_codex(server)
        assert service.prepare() is None
        assert server.alive and server.starts == 1

        service._turn_lock.acquire()  # a request is running
        recheck = threading.Thread(target=service.prepare, daemon=True)
        recheck.start()
        time.sleep(0.2)
        assert recheck.is_alive()

        service.close()
        service._turn_lock.release()
        recheck.join(5.0)

        assert not server.alive
        assert server.starts == 1

    def test_claude_starts_no_session(self):
        service, claude = build_claude(scripted(("answer", "completed", "Done.")))
        service._turn_lock.acquire()  # a request is running
        recheck = threading.Thread(target=service.prepare, daemon=True)
        recheck.start()
        time.sleep(0.2)
        assert recheck.is_alive()

        service.close()
        service._turn_lock.release()
        recheck.join(5.0)

        assert claude.sessions == []


def _confirming_executor(store):
    """A tool call that needs the user's spoken confirmation (deleting a file), as the central path raises it."""
    from jarvis.tools.confirmation import ConfirmationRequest, SafetyTier
    from jarvis.tools.types import ToolExecutionResult

    def execute(db, cfg, tool, args, *rest, request_ref=None, **kwargs):
        store.set_pending(ConfirmationRequest(tool_name="localFiles", tier=SafetyTier.CONFIRM_VOICE,
                                              action="delete", target="a.pdf", parameters={}),
                          execution_context={"request_ref": request_ref, "tool_name": "localFiles"})
        return ToolExecutionResult(False, "Delete a.pdf? Say yes or no.")

    return execute


def _assert_nothing_armed(store):
    from jarvis.tools.confirmation import VoiceResponseStatus

    assert store.has_pending_voice() is False
    assert store.handle_voice_response("yes", language="en") is not VoiceResponseStatus.AFFIRMATIVE
    assert store.claim_approved() is None


@pytest.mark.unit
class TestStopAfterAConfirmationQuestion:
    """A stop that lands once a call has raised a confirmation, before its question reaches the user,
    discards that confirmation: a later "yes" approves nothing."""

    def test_claude(self, monkeypatch):
        from jarvis.tools.confirmation import ConfirmationStore

        store = ConfirmationStore()
        claude = FakeClaude(scripted(("exec", "getTime", {}), ("answer", "completed", "Deleted.")))
        service = ClaudeBridgeService(make_cfg(), claude, executor=_confirming_executor(store),
                                      confirmation_store=store, tools_provider=lambda c: dict(TOOLS),
                                      auth_reader=lambda: dict(SIGNED_IN), instructions_provider=lambda: "CONTRACT")
        stopping, release = threading.Event(), threading.Event()
        respond = FakeSession.respond

        def paused_response(session, request_id, response):
            if session.user_texts and not stopping.is_set():
                stopping.set()  # the call raised a question that the user has yet to hear
                release.wait(5.0)
            respond(session, request_id, response)

        monkeypatch.setattr(FakeSession, "respond", paused_response)
        worker, holder = run_in_background(service)
        try:
            assert stopping.wait(5.0)
            assert store.has_pending_voice()
            assert service.cancel_active("stop") is True
        finally:
            release.set()
            worker.join(5.0)
            service.close()
        _assert_nothing_armed(store)

    def test_codex(self):
        from jarvis.tools.confirmation import ConfirmationStore

        store = ConfirmationStore()
        server = FakeAppServer(codex_scripted(("exec", "getTime", {}), ("answer", "completed", "Deleted.")))
        service = BridgeService(codex_cfg(), server, executor=_confirming_executor(store), confirmation_store=store,
                                tools_provider=lambda c: dict(TOOLS), runtime_dir=Path("."))
        stopping, release = threading.Event(), threading.Event()
        respond = server.respond

        def paused_response(request_id, result):
            if not stopping.is_set():
                stopping.set()  # the call raised a question that the user has yet to hear
                release.wait(5.0)
            respond(request_id, result)

        server.respond = paused_response
        worker, holder = run_in_background(service)
        try:
            assert stopping.wait(5.0)
            assert store.has_pending_voice()
            assert service.cancel_active("stop") is True
        finally:
            release.set()
            worker.join(5.0)
            service.close()
        _assert_nothing_armed(store)
