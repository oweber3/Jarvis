"""Real local HTTP, fake credential store and inert tools only."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from api_bridge_fakes import FAKE_KEY, Provider
from codex_bridge_fakes import FakeExecutor, FakeStore
from jarvis import api_connection as keys
from jarvis.api_bridge.service import ApiBridgeService
from jarvis.bridge.service_base import tool_snapshot
from jarvis.bridge.settings import bridge_settings
from jarvis.config import get_default_config
from jarvis.personality import bridge_voice

pytestmark = pytest.mark.unit


@pytest.fixture
def provider():
    server = Provider()
    try:
        assert keys.store_key(server.url, FAKE_KEY)
        yield server
    finally:
        server.stop()


@pytest.fixture
def api(provider):
    services = []

    def create(**overrides):
        executor = FakeExecutor()
        store = FakeStore()
        cfg = provider.cfg(**overrides)
        service = ApiBridgeService(cfg, executor=executor, confirmation_store=store,
                                   tools_provider=lambda cfg: {"two": {}, "one": {}})
        services.append(service)
        return SimpleNamespace(ask=lambda: service.run_request("Hello", [], "chat", "en", None, True),
                               service=service, executor=executor, store=store, cfg=cfg)
    yield create
    for service in services:
        service.close()


@pytest.mark.parametrize("address", [
    "http://example.com", "https://user:password@example.com", "https://@example.com", "https://host?",
    "https://host#fragment", "https://host:99999", "https://host/\r\n", "http://localhost.example",
    "http://127.0.0.1\\@example.com", "http://[::1]example.org", "file:///tmp/test", "https:///path",
])
def test_unsafe_address_is_refused_before_a_key_can_be_saved(address):
    assert not keys.store_key(address, FAKE_KEY)


def test_key_belongs_to_one_address_and_is_not_cached(provider, api):
    bridge = api()
    assert bridge.service.prepare() is None and not provider.bodies
    assert keys.store_key("https://elsewhere.invalid/v1", FAKE_KEY)
    assert bridge.ask().reason == "missing_key"
    assert not provider.bodies
    assert keys.store_key(provider.url + "/", FAKE_KEY)
    assert bridge.ask().kind == "reply"
    assert keys.remove_key()
    assert bridge.ask().reason == "missing_key"
    assert len(provider.bodies) == 1
    assert FAKE_KEY not in repr(bridge.service)


def test_defaults_and_private_tools_are_gated():
    cfg = SimpleNamespace(**get_default_config())
    assert cfg.api_enabled is False
    assert bridge_settings(cfg, "api") == bridge_settings(cfg, "claude") == bridge_settings(cfg, "codex")
    cfg.api_share_lists_reminders = False
    from jarvis.tools.registry import BUILTIN_TOOLS
    from unittest.mock import patch
    names = {"activityLog", "documentSearch", "calendar", "email", "homeControl", "replyMode", "gestureControl",
             "logMeal", "listControl", "noteControl", "scheduleControl"}
    with patch.dict(BUILTIN_TOOLS, {n: SimpleNamespace(description="", inputSchema={}) for n in names}):
        assert not names.intersection(tool_snapshot(cfg, "api"))


def test_split_stream_multiple_tools_dedupe_and_warm_connection(provider, api, capsys):
    def script(model):
        model.execute("one", {})
        model.execute("two", {})
        model.execute("one", {})
        model.answer("completed", "Très bien.")
    provider.script = script
    bridge = api()
    assert bridge.ask().text == "Très bien."
    assert bridge.executor.threads == [threading.get_ident()] * 2
    assert [c[0] for c in bridge.executor.calls] == ["one", "two"]
    first, second = provider.bodies
    assert first["stream"] and first["stream_options"]["include_usage"]
    assert first["model"] == bridge.cfg.api_model
    assert bridge_voice(bridge.cfg) in first["messages"][0]["content"]
    assert [m["role"] for m in second["messages"]] == ["system", "user", "assistant", "tool", "tool", "tool"]
    assert first["tools"] == second["tools"]
    assert first["tools"][0]["function"]["parameters"]["properties"]["tool_name"]["enum"] == ["one", "two"]
    assert json.loads(second["messages"][-1]["content"])["repeated"]
    assert bridge.ask().kind == "reply"
    assert len(set(provider.ports)) == 1
    out = capsys.readouterr().out
    assert "24" in out and "14" in out and FAKE_KEY not in out


def test_call_cap_and_withheld_tools(provider, api):
    def script(model):
        model.execute("forbidden", {})
        model.execute("one", {})
        model.execute("two", {})
    provider.script = script
    bridge = api(api_max_tool_calls=1)
    assert bridge.ask().kind == "reply"
    model, = provider.models.values()
    assert [r["data"].get("reason") for r in model.results] == ["tool_not_allowed", None, "too_many_calls"]
    assert [c[0] for c in bridge.executor.calls] == ["one"]


def test_confirmation_stops_batch_and_never_continues(provider, api):
    bridge = api()
    from jarvis.tools.types import ToolExecutionResult
    bridge.executor.next = ToolExecutionResult(False, None, "Approve?")
    def script(model):
        model.execute("one", {})
        model.execute("two", {})
        bridge.store.pending[model.request_id] = SimpleNamespace(request=SimpleNamespace(id="approval"))
    provider.script = script
    result = bridge.ask()
    assert result.kind == "awaiting_confirmation" and result.confirmation_id == "approval"
    assert len(bridge.executor.calls) == len(provider.bodies) == 1


def test_malformed_arguments_cannot_run_any_action(provider, api):
    def script(model):
        model.execute("one", {})
        model.execute("two", {})
        model.calls[1]["function"]["arguments"] = "{"
    provider.script = script
    bridge = api()
    assert bridge.ask().kind == "error" and not bridge.executor.calls


@pytest.mark.parametrize("status,reason", [(401, "bad_key"), (402, "no_credit"), (404, "model_unavailable"),
    (429, "rate_limit"), (500, "service_unavailable"), (400, "tools_unsupported"), (307, "redirect")])
def test_errors_are_safe_and_no_request_is_replayed(provider, api, status, reason, capsys, caplog):
    provider.status = status
    bridge = api()
    outcome = bridge.ask()
    assert outcome.reason == reason and outcome.kind == "error"
    assert len(provider.bodies) == 1 and not bridge.executor.calls
    assert FAKE_KEY not in repr(outcome) + str(capsys.readouterr()) + caplog.text


@pytest.mark.parametrize("fault", ["before", "during"])
def test_cut_stream_never_executes_or_replays(provider, api, fault):
    provider.script = lambda m: m.execute("one", {})
    provider.fault = fault
    bridge = api()
    assert bridge.ask().kind == "error"
    assert len(provider.bodies) == 1 and not bridge.executor.calls


@pytest.mark.parametrize("cancel", [True, False])
def test_stop_and_deadline_close_a_stalled_stream(provider, api, cancel):
    provider.fault = "stall"
    bridge = api(api_timeout_sec=5 if cancel else 0.35)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(bridge.ask)
        assert provider.streaming.wait(2)
        if cancel:
            assert bridge.service.cancel_active("stop")
        assert pending.result(timeout=1).reason == ("cancelled" if cancel else "timeout")
        assert provider.disconnected.wait(1)
        assert not bridge.executor.calls


def test_an_echoed_key_never_reaches_the_reply(provider, api):
    provider.script = lambda model: model.answer("completed", FAKE_KEY)
    result = api().ask()
    assert result.kind == "error" and FAKE_KEY not in repr(result)


def test_eval_profile_uses_the_selected_model_and_an_inert_executor(provider, tmp_path):
    from unittest.mock import patch
    from evals.codex_runner import main
    from jarvis.tools.builtin.windows.system_volume import SystemVolumeTool
    from jarvis.tools.registry import BUILTIN_TOOLS

    def mute(model):
        model.execute("systemVolume", {"action": "mute"})
        model.answer("completed", "Muted.")
    provider.script = mute
    key = tmp_path / "synthetic"
    key.write_text(FAKE_KEY)
    assert keys.remove_key()
    path = tmp_path / "report.json"
    # The mute case needs the Windows tool schema even on other hosts. Execution stays inert.
    with patch.dict(BUILTIN_TOOLS, {"systemVolume": SystemVolumeTool()}):
        assert main(["--mode", "api", "--base-url", provider.url, "--model", "eval-model",
                     "--key-file", str(key), "--only", "bridge_answer_after_tool",
                     "--reasoning-effort", "low", "--out", str(path)]) == 0
    report = json.loads(path.read_text(encoding="utf8"))
    assert report["summary"]["passed"] == 1 and provider.bodies[0]["model"] == "eval-model"
    assert all(body["reasoning_effort"] == "low" for body in provider.bodies)
    assert FAKE_KEY not in str(report)


def test_packaged_desktop_can_import_each_registered_transport():
    import ast
    from pathlib import Path
    from jarvis.bridge.modes import PROVIDERS

    spec = Path(__file__).resolve().parents[1] / "jarvis_desktop.spec"
    modules = {item.value for item in ast.walk(ast.parse(spec.read_text(encoding="utf8")))
               if isinstance(item, ast.Constant) and isinstance(item.value, str)}
    for provider in PROVIDERS.values():
        assert provider.package + ".lifecycle" in modules and provider.package + ".service" in modules


def test_no_partial_answer_or_second_execution_after_a_cut_followup(provider, api):
    def script(model):
        model.execute("one", {})
        provider.fault = "after_action"
    provider.script = script
    bridge = api()
    assert bridge.ask().kind == "error"
    assert len(bridge.executor.calls) == 1 and len(provider.bodies) == 2


def test_wrong_request_id_is_refused_and_images_stay_in_their_turn(provider, api):
    from jarvis.tools.types import ToolExecutionResult, ToolImage

    def script(model):
        model.execute("two", {})
        args = model.calls[0]["function"]
        args["arguments"] = args["arguments"].replace(model.request_id, "stale")
        model.execute("one", {})
    provider.script = script
    bridge = api()
    bridge.executor.next = ToolExecutionResult(True, "Here", images=(ToolImage("image/jpeg", "YQ=="),))
    assert bridge.ask().kind == "reply"
    model, = provider.models.values()
    assert model.results[0]["data"]["reason"] == "wrong_request"
    assert [c[0] for c in bridge.executor.calls] == ["one"]
    assert "data:image/jpeg;base64,YQ==" in str(provider.bodies[-1])
    provider.script = lambda model: None
    assert bridge.ask().kind == "reply"
    assert "data:image" not in str(provider.bodies[-1])


def test_no_phone_foreground_or_private_history_or_raw_email_reaches_provider(provider, api, monkeypatch):
    from jarvis.bridge import adapter
    bridge = api(api_share_desktop_referents=False)
    monkeypatch.setattr(adapter.runtime, "get_service", lambda: bridge.service)
    history = SimpleNamespace(has_recent_messages=lambda: True, get_recent_messages=lambda **kw: [
        {"role": "assistant", "content": "secret meeting", "private": True, "private_sources": ["calendar"]},
        {"role": "user", "content": "abc@example.org"}])
    reply = adapter.run_bridge_reply("api", None, bridge.cfg, None, "Hello", history, "en", True,
                                     lambda text, *args: text, origin="phone",
                                     read_foreground=lambda: pytest.fail("phone queried the foreground"))
    assert reply == "Done."
    model, = provider.models.values()
    assert "secret meeting" not in model.text and "abc@example.org" not in model.text
    assert "foreground_window" not in model.request and model.request["context"]


def test_oversized_stream_is_rejected(provider, api, monkeypatch):
    monkeypatch.setattr("jarvis.api_bridge.transport.MAX_BYTES", 90)
    bridge = api()
    assert bridge.ask().reason == "too_large" and not bridge.executor.calls


def test_malformed_final_json_is_not_delivered(provider, api):
    provider.script = lambda model: setattr(model, "content", "[" * 1500)
    assert api().ask().kind == "error"


def test_untrusted_certificate_gets_no_request_then_trusted_tls_reuses_socket(tmp_path, monkeypatch):
    import ssl
    from tls_fixtures import make_certificate, client_context
    cert, key = make_certificate(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server = Provider(tls=context)
    service = ApiBridgeService(server.cfg(), executor=FakeExecutor(), confirmation_store=FakeStore(),
                               tools_provider=lambda _: {})
    try:
        assert keys.store_key(server.url, FAKE_KEY)
        def ask():
            return service.run_request("hello", [], "chat", "en", None, True)
        assert ask().kind == "error" and not server.bodies
        trusted = client_context(cert)
        monkeypatch.setattr(ssl, "create_default_context", lambda: trusted)
        assert ask().kind == "reply" and ask().kind == "reply"
        assert len(set(server.ports)) == 1
        server.fault = "idle_close"
        assert ask().kind == "reply" and server.disconnected.wait(1)
        server.fault = None
        assert ask().kind == "reply"
        assert len(server.ports) == 4 and server.ports[-1] != server.ports[-2]
    finally:
        service.close()
        server.stop()


@pytest.mark.parametrize("limit,connections", [(3600, 1), (0, 2)])
def test_a_connection_idle_past_the_limit_is_replaced_before_sending(provider, api, monkeypatch, limit, connections):
    """A router can drop a quiet connection silently, which would hang the next request."""
    from jarvis.api_bridge import transport
    monkeypatch.setattr(transport, "MAX_IDLE_SEC", limit)
    bridge = api()
    assert bridge.ask().kind == "reply" and bridge.ask().kind == "reply"
    assert len(set(provider.ports)) == connections


def test_shared_speaker_never_receives_the_owners_custom_voice(provider, api):
    from jarvis.tools.request_scope import request_scope
    bridge = api(personality="custom", personality_custom_text="Personal greeting")
    assert bridge.service.prepare() is None
    with request_scope("satellite"):
        assert bridge.service.run_request("hello", [], "satellite", "en", None, True).kind == "reply"
    assert "Personal greeting" not in str(provider.bodies)
    assert bridge.ask().kind == "reply"
    assert "Personal greeting" in str(provider.bodies[-1])


def test_credential_read_failure_cannot_escape_in_an_exception_or_a_log(provider, capsys, caplog):
    def broken(_):
        raise RuntimeError(FAKE_KEY)
    service = ApiBridgeService(provider.cfg(), executor=FakeExecutor(), confirmation_store=FakeStore(),
                               tools_provider=lambda _: {}, key_reader=broken)
    try:
        assert service.prepare() == "missing_key"
        assert not provider.bodies
        assert FAKE_KEY not in caplog.text + str(capsys.readouterr())
    finally:
        service.close()


def test_no_redirect_to_a_second_origin_even_if_it_would_accept_the_key(provider, api):
    other = Provider()
    try:
        provider.status = 307
        provider.redirect_to = other.url + "/chat/completions"
        assert api().ask().reason == "redirect"
        assert not other.bodies
    finally:
        other.stop()


def test_api_mode_is_off_by_default_and_retains_no_socket_on_exit(provider, monkeypatch):
    from jarvis.bridge import modes, runtime
    monkeypatch.setattr(modes, "_release_local_models_soon", lambda *_: None)
    try:
        modes.start(provider.cfg(api_enabled=False), save=lambda _: True)
        assert modes.switch("api").reason == "not_enabled"
        modes.start(provider.cfg(), save=lambda _: True)
        assert modes.switch("api").ok and modes.wait_for_warm_up(2)
        assert not provider.bodies
        assert runtime.get_service().run_request("hello", [], "chat", "en", None, True).kind == "reply"
        assert modes.switch("local").ok
        assert provider.disconnected.wait(1)
    finally:
        modes.reset()


def test_broken_http_framing_after_done_never_authorises_a_tool(provider, api):
    provider.fault = "short"
    provider.script = lambda model: model.execute("one", {})
    bridge = api()
    assert bridge.ask().kind == "error" and not bridge.executor.calls


def test_slow_stream_blocks_the_queue_and_stop_cancels_the_waiter(provider, api):
    import time
    provider.fault = "stall"
    bridge = api(api_queue_limit=1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(bridge.ask)
        assert provider.streaming.wait(2)
        second = pool.submit(bridge.ask)
        time.sleep(0.1)
        assert bridge.ask().reason == "bridge_busy"
        assert bridge.service.cancel_active("stop")
        assert first.result(timeout=1).kind == second.result(timeout=1).kind == "cancelled"
        assert len(provider.bodies) == 1


def test_chunked_sse_can_share_the_connection_between_turns(provider, api):
    provider.fault = "chunked"
    bridge = api()
    assert bridge.ask().kind == bridge.ask().kind == "reply"
    assert len(provider.ports) == 2 and len(set(provider.ports)) == 1


def test_usage_survives_a_completed_stream_without_a_valid_answer(provider, api, capsys):
    provider.script = lambda model: setattr(model, "content", '{"status":')
    result = api().ask()
    out = capsys.readouterr().out
    assert result.reason == "no_answer"
    assert "prompt_tokens=12" in out and "completion_tokens=7" in out


@pytest.mark.parametrize("effort", ["", "none", "minimal", "low", "medium", "high"])
def test_effort_applies_to_each_round_only_when_selected(provider, api, effort):
    provider.script = lambda model: model.execute("one", {})
    assert api(api_reasoning_effort=effort).ask().kind == "reply"
    for body in provider.bodies:
        assert "response_format" not in body
        if effort:
            assert body["reasoning_effort"] == effort
        else:
            assert "reasoning_effort" not in body


def test_rejected_request_explains_what_to_check(provider, api):
    provider.status = 400
    result = api().ask()
    assert all(term in result.text.lower() for term in ("model", "tool", "reasoning effort"))


@pytest.mark.parametrize("text", [
    "  Done.  ", '```json\n{"status":"completed","reply":"Done."}\n```',
    '```\n{"status":"completed","reply":"Done."}\n```', "```text\nDone.\n```",
])
def test_compatible_final_answers_after_an_action(provider, api, text):
    def script(model):
        model.execute("one", {})
        model.content = text
    provider.script = script
    bridge = api()
    assert bridge.ask().text == "Done."
    assert len(bridge.executor.calls) == 1


@pytest.mark.parametrize("text", [
    "  ", '{"status":[],"reply":"Done."}', '{"reply":', '["Done."]', '{"status":"completed"}', '```json\n{"reply":"Done."',
    '```json\n{"reply":\n```', '```\n```\nDone.\n```\n```', '"status":"completed","reply":"Done."}',
])
def test_invalid_answer_objects_are_never_read_as_plain_text(provider, api, text):
    provider.script = lambda model: setattr(model, "content", text)
    assert api().ask().kind == "error"


@pytest.mark.parametrize("finish", ["tool_calls", "length", "content_filter", None])
def test_plain_answer_requires_stop(provider, api, finish):
    def script(model):
        model.answer_finish = finish
        model.content = "Done."
    provider.script = script
    assert api().ask().kind == "error"


def test_plain_answers_are_redacted_and_bounded(provider, api):
    from jarvis.bridge.broker import BrokerLimits
    limit = BrokerLimits().max_reply_chars
    provider.script = lambda model: setattr(model, "content", "abc@example.org " + "a" * limit + "omitted")
    result = api().ask()
    assert result.kind == "reply" and "abc@example.org" not in result.text and "omitted" not in result.text


def test_plain_answer_cannot_override_an_uncertain_outcome(provider, api):
    from jarvis.tools.types import ToolExecutionResult
    bridge = api()
    report = "Check whether the action completed."
    bridge.executor.next = ToolExecutionResult(False, report, outcome_unknown=True)

    def script(model):
        model.execute("one", {})
        model.content = "Done."
    provider.script = script
    assert bridge.ask().text == report


@pytest.mark.parametrize("finish", ["stop", "tool_calls", "length", "content_filter", None])
def test_only_successful_finish_reasons_authorise_complete_calls(provider, api, finish):
    def script(model):
        model.execute("one", {})
        model.execute("two", {})
        model.finish = finish
    provider.script = script
    bridge = api()
    result = bridge.ask()
    if finish in ("stop", "tool_calls"):
        assert result.kind == "reply" and len(bridge.executor.calls) == 2
    else:
        assert result.kind == "error" and not bridge.executor.calls


@pytest.mark.parametrize("field", ["id", "name", "arguments"])
def test_stop_cannot_authorise_a_partly_valid_batch(provider, api, field):
    def script(model):
        model.execute("one", {})
        model.execute("two", {})
        model.finish = "stop"
        call = model.calls[-1]
        if field == "id":
            call[field] = " "
        else:
            call["function"][field] = ""
    provider.script = script
    bridge = api()
    assert bridge.ask().kind == "error" and not bridge.executor.calls


@pytest.mark.parametrize("placeholder", ["x", "ollama", "a" * 15, "a" * 16], ids=["letter", "word", "15", "16"])
def test_only_long_key_matches_block_a_reply(provider, api, placeholder):
    provider.expected_key = placeholder
    assert keys.store_key(provider.url, placeholder)
    provider.script = lambda model: model.answer("completed", "Test " + placeholder)
    assert api().ask().kind == ("reply" if len(placeholder) < 16 else "error")
