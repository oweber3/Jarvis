"""The service contract at the wire boundaries, with no real provider or device."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

import claude_bridge_fakes as claude
import codex_bridge_fakes as codex
from jarvis.claude_bridge.service import ClaudeBridgeService
from jarvis.codex_bridge.app_server import AppServerError
from jarvis.codex_bridge.service import BridgeService
from jarvis.tools.types import ToolExecutionResult

pytestmark = pytest.mark.unit


class Gate:
    """Pause the transport at one chosen boundary until the test releases it."""

    def __init__(self):
        self.stage = None
        self.entered = threading.Event()
        self.release = threading.Event()

    def pause(self, stage):
        if self.stage == stage and not self.entered.is_set():
            self.entered.set()
            assert self.release.wait(10)


class Bridge:
    def __init__(self, mode):
        self.gate = Gate()
        self.now = 0
        self.executor = codex.FakeExecutor()
        self.models = []
        self.interrupted = threading.Event()
        self.usage = []
        self.script = lambda model: model.answer("completed", model.request["utterance"])

        def tools(cfg):
            return {"one": {}, "two": {}} if getattr(cfg, f"{mode}_share_lists_reminders", True) else {"one": {}}

        options = dict(executor=self.executor, confirmation_store=codex.FakeStore(), tools_provider=tools,
                       clock=lambda: self.now)
        bridge = self

        class Server(codex.FakeAppServer):
            def request(self, method, params, timeout_sec):
                if method == "account/read":
                    bridge.gate.pause("preflight")
                if method == "thread/start":
                    bridge.gate.pause("session")
                if method == "thread/unsubscribe":
                    bridge.gate.pause("cleanup")
                if method == "turn/interrupt":
                    bridge.interrupted.set()
                if method == "turn/start":
                    bridge.gate.pause("turn")
                return super().request(method, params, timeout_sec)

            def take_token_usage(self, thread_id, turn_id):
                if any((m.thread_id, m.turn_id) == (thread_id, turn_id) for m in self.turns):
                    return {"outputTokens": 7}
                return {}

        class Session(claude.FakeSession):
            def start(self):
                if self.factory.started:  # The first process is the sign-in probe.
                    bridge.gate.pause("session")
                super().start()

            def send_user_text(self, text, images=()):
                bridge.gate.pause("turn")
                super().send_user_text(text, images)

            def send_control(self, subtype, payload=None):
                if subtype == "interrupt":
                    bridge.interrupted.set()
                return super().send_control(subtype, payload)

            def close(self, timeout_sec=3):
                if self.user_texts:
                    bridge.gate.pause("cleanup")
                super().close(timeout_sec)

        def auth():
            self.gate.pause("preflight")
            return claude.SIGNED_IN

        def reply(model):
            self.models.append(model)
            self.script(model)
            if mode == "codex":
                model.finish()

        if mode == "api":
            from api_bridge_fakes import Provider, FAKE_KEY
            from jarvis.api_bridge.service import ApiBridgeService
            from jarvis.api_connection import store_key

            class Api(ApiBridgeService):
                def _ensure_ready(self):
                    bridge.gate.pause("preflight")
                    return super()._ensure_ready()

                def _open_session(self, key, *, spare):
                    bridge.gate.pause("session")
                    return super()._open_session(key, spare=spare)

                def _start_turn(self, session, text, images):
                    bridge.gate.pause("turn")
                    return super()._start_turn(session, text, images)

                def _interrupt(self, session):
                    bridge.interrupted.set()
                    super()._interrupt(session)

                def _dispose(self, session):
                    if session.turn_id:
                        bridge.gate.pause("cleanup")
                    super()._dispose(session)

            self.server = Provider(reply)
            self.cfg = self.server.cfg()
            assert store_key(self.server.url, FAKE_KEY)
            self.service = Api(self.cfg, **options)
        elif mode == "codex":
            self.server = Server(reply)
            self.service = BridgeService(codex.make_cfg(), self.server, usage_sink=self.usage.append, **options)
        else:
            self.factory = claude.FakeClaude(reply)
            self.service = ClaudeBridgeService(claude.make_cfg(), lambda sid, args: Session(self.factory, sid, args),
                                               auth_reader=auth, **options)

    def ask(self, text="first"):
        return self.service.run_request(text, [], "chat", "en", None, True)

    def wait_for_submission(self):
        for _ in range(100):
            if self.service.is_busy():
                return
            self.gate.release.wait(0.01)
        pytest.fail("request was not submitted")

    def children_survive(self):
        if self.service.mode == "codex":
            return self.server.alive
        if self.service.mode == "api":
            self.server.stop()
            return self.server.thread.is_alive()
        return any(session.alive for session in self.factory.started)


@pytest.fixture(params=["codex", "claude", "api"])
def bridge(request):
    instance = Bridge(request.param)
    with ThreadPoolExecutor(max_workers=2) as pool:
        instance.pool = pool
        try:
            yield instance
        finally:
            instance.gate.release.set()
            instance.service.close()
    assert not instance.children_survive()


def test_the_request_says_the_local_date_and_time_so_relative_times_resolve(bridge):
    bridge.ask("what was I doing yesterday afternoon?")

    now = datetime.now().astimezone()
    stamp = datetime.fromisoformat(bridge.models[0].request["local_time"])
    assert stamp.utcoffset() == now.utcoffset()  # "yesterday afternoon" means the user's afternoon
    assert abs((now - stamp).total_seconds()) < 120


@pytest.mark.parametrize("stage", ["preflight", "session"])
def test_stop_during_startup_returns_without_sending(bridge, stage):
    bridge.gate.stage = stage
    reply = bridge.pool.submit(bridge.ask)
    assert bridge.gate.entered.wait(3)
    assert bridge.service.cancel_active("stop")
    assert reply.result(timeout=1).kind == "cancelled"
    assert not bridge.service.is_busy()
    bridge.gate.release.set()
    bridge.service.close()
    assert not bridge.models


def test_stop_while_a_spare_is_starting(bridge):
    bridge.gate.stage = "session"
    assert bridge.service.prepare() is None
    assert bridge.gate.entered.wait(3)
    reply = bridge.pool.submit(bridge.ask)
    bridge.wait_for_submission()
    assert bridge.service.cancel_active("stop")
    assert reply.result(timeout=1).kind == "cancelled"
    bridge.gate.release.set()
    assert bridge.ask("second").text == "second"
    assert [model.request["utterance"] for model in bridge.models] == ["second"]


@pytest.mark.parametrize("mode", ["codex", "claude", "api"])
def test_a_late_spare_cannot_keep_a_withdrawn_tool_in_the_next_snapshot(mode, monkeypatch):
    monkeypatch.setattr("jarvis.codex_bridge.service._RPC_TIMEOUT_SEC", 0.05)
    monkeypatch.setattr("jarvis.claude_bridge.service._CLOSE_TIMEOUT_SEC", 0.05)
    bridge = Bridge(mode)
    bridge.gate.stage = "session"

    def attempt(model):
        model.execute("two", {})
        model.answer("completed", "Finished.")

    bridge.script = attempt
    if mode == "api":
        cfg = bridge.server.cfg(api_share_lists_reminders=False)
    elif mode == "codex":
        cfg = codex.make_cfg(codex_share_lists_reminders=False)
    else:
        cfg = claude.make_cfg(claude_share_lists_reminders=False)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert bridge.service.prepare() is None
            assert bridge.gate.entered.wait(3)
            assert bridge.service.reconfigure(cfg)
            reply = pool.submit(bridge.ask)
            bridge.wait_for_submission()
            bridge.gate.release.set()
            assert reply.result(timeout=3).text == "Finished."
            assert bridge.models[0].results[0]["data"]["reason"] == "tool_not_allowed"
            assert not bridge.executor.calls
        finally:
            bridge.gate.release.set()
            bridge.service.close()
            assert not bridge.children_survive()


def test_close_unblocks_pending_codex_preflight():
    started, stopped = threading.Event(), threading.Event()

    class Stalled(codex.FakeAppServer):
        def request(self, method, params, timeout_sec):
            if method == "account/read":
                started.set()
                stopped.wait(5)
            return super().request(method, params, timeout_sec)

        def close(self, timeout_sec=5):
            super().close(timeout_sec)
            stopped.set()

    server = Stalled()
    service = BridgeService(codex.make_cfg(), server, executor=codex.FakeExecutor(),
                            confirmation_store=codex.FakeStore(), tools_provider=lambda cfg: {})
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            reply = pool.submit(service.run_request, "first", [], "chat", "en", None, True)
            assert started.wait(3)
            pool.submit(service.close).result(timeout=1)
            assert reply.result(timeout=1).kind == "cancelled"
            assert not server.alive and not server.turns
        finally:
            stopped.set()
            service.close()


@pytest.mark.parametrize("reason", ["cancelled", "timeout"])
def test_late_turn_is_interrupted_and_never_delivered(bridge, reason):
    bridge.gate.stage = "turn"
    reply = bridge.pool.submit(bridge.ask)
    assert bridge.gate.entered.wait(3)
    if reason == "cancelled":
        assert bridge.service.cancel_active("stop")
    else:
        bridge.now += 1000
    assert reply.result(timeout=1).reason == reason
    bridge.gate.release.set()
    assert bridge.interrupted.wait(3)
    assert bridge.ask("second").text == "second"
    assert not bridge.executor.calls


def test_slow_cleanup_cannot_delay_or_contaminate_either_answer(bridge):
    bridge.gate.stage = "cleanup"
    reply = bridge.pool.submit(bridge.ask)
    assert bridge.gate.entered.wait(3)
    assert reply.result(timeout=1).text == "first"
    first = bridge.models[0]

    def second(model):
        if bridge.service.mode == "codex":
            first.answer("completed", "stale")
            first.server.notify("turn/completed", {"threadId": first.thread_id,
                                                   "turn": {"id": first.turn_id, "status": "completed"}})
        elif bridge.service.mode == "claude":
            first.session.message({"type": "result", "subtype": "success",
                                   "structured_output": {"status": "completed", "reply": "stale"}})
        model.answer("completed", "fresh")

    bridge.script = second
    assert bridge.pool.submit(bridge.ask, "second").result(timeout=1).text == "fresh"
    assert "first" not in bridge.models[1].text
    assert first.request_id != bridge.models[1].request_id
    closing = bridge.pool.submit(bridge.service.close)
    bridge.gate.release.set()
    closing.result(timeout=3)
    assert not bridge.children_survive()


def test_unknown_outcome_stops_other_actions_and_overrides_the_answer(bridge):
    report = "The action may still complete. Check the window."
    bridge.executor.next = ToolExecutionResult(False, report, outcome_unknown=True)

    def script(model):
        model.execute("one", {})
        model.execute("two", {})
        model.answer("completed", "All done.")

    bridge.script = script
    assert bridge.ask().text == report
    assert [r["data"]["status"] for r in bridge.models[0].results] == ["uncertain", "uncertain"]
    assert bridge.executor.threads == [threading.get_ident()]


def test_claude_checks_sign_in_again_after_a_failed_session_start():
    factory = claude.FakeClaude()
    auth = dict(claude.SIGNED_IN)

    def create(session_id, args):
        if factory.started:  # The probe succeeds but the request's process cannot start.
            raise claude.ClaudeCliError("start_failed")
        return factory(session_id, args)

    service = ClaudeBridgeService(claude.make_cfg(), create, auth_reader=lambda: auth,
                                   executor=codex.FakeExecutor(), confirmation_store=codex.FakeStore(),
                                   tools_provider=lambda cfg: {})
    try:
        assert service.run_request("first", [], "chat", "en", None, True).reason == "start_failed"
        auth["loggedIn"] = False
        assert service.run_request("second", [], "chat", "en", None, True).reason == "signed_out"
    finally:
        service.close()


def test_standard_tier_and_usage_are_available_before_cleanup_finishes():
    bridge = Bridge("codex")
    bridge.gate.stage = "cleanup"
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            reply = pool.submit(bridge.ask)
            assert bridge.gate.entered.wait(3)
            assert reply.result(timeout=1).kind == "reply"
            assert bridge.usage == [{"outputTokens": 7}]
            turn, = bridge.server.params_of("turn/start")
            assert turn["serviceTierForTurn"] == "default" and "serviceTier" not in turn
            assert bridge.server.threads[turn["threadId"]]["serviceTier"] == "default"
        finally:
            bridge.gate.release.set()
            bridge.service.close()


@pytest.mark.parametrize("announced", [True, False])
@pytest.mark.parametrize("response", ["timeout", "empty_id"])
def test_codex_lost_start_response_cannot_leave_a_running_turn(announced, response):
    class LostResponse(codex.FakeAppServer):
        def request(self, method, params, timeout_sec):
            result = super().request(method, params, timeout_sec)
            if method == "turn/start":
                if announced:
                    self.notify("turn/started", {"threadId": params["threadId"], **result})
                if response == "empty_id":
                    return {"turn": {"id": ""}}
                raise AppServerError("timeout")
            return result

    server = LostResponse()
    service = BridgeService(codex.make_cfg(), server, executor=codex.FakeExecutor(),
                            confirmation_store=codex.FakeStore(), tools_provider=lambda cfg: {})
    try:
        assert service.run_request("first", [], "chat", "en", None, True).reason == "session_failed"
        if announced:
            assert server.turns[0].finished.wait(1)
        else:
            assert not server.alive
    finally:
        service.close()
