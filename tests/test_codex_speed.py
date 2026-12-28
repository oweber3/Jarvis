import sys
from pathlib import Path

import pytest

from codex_bridge_fakes import LUNA, make_cfg, scripted
from test_codex_bridge_service import build, run

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_priority_requires_the_selected_model_to_advertise_it():
    other = dict(LUNA, id="other", model="other", serviceTiers=[{"id": "priority"}])
    service, server, _, _ = build(cfg=make_cfg(codex_service_tier="priority"),
                                  server_kwargs={"models": [LUNA, other]})
    try:
        assert run(service).reason == "tier_unsupported"
        assert not server.params_of("thread/start")
    finally:
        service.close()


def test_reconfigured_tier_replaces_the_spare_thread():
    model = dict(LUNA, serviceTiers=[{"id": "priority", "name": "Fast", "description": ""}])
    service, server, _, _ = build(scripted(("answer", "completed", "ok")),
                                  server_kwargs={"models": [model]})
    try:
        assert service.prepare() is None
        assert service.reconfigure(make_cfg(codex_service_tier="priority"))
        assert run(service).text == "ok"
        turn = server.params_of("turn/start")[0]
        assert server.threads[turn["threadId"]]["serviceTier"] == "priority"
        assert turn["serviceTier"] == "priority"
    finally:
        service.close()


def test_comparison_checks_same_cases_for_all_profiles(monkeypatch):
    from evals import codex_runner

    observed = []

    def fake_run(mode, only, *, profile):
        observed.append((mode, only, profile))
        return {"summary": {"passed": 1, "cases": 1, "total_seconds": {"median": 1, "p90": 1},
                            "usage": {"outputTokens": 3}}}

    monkeypatch.setattr(codex_runner, "run_all", fake_run)
    rows = codex_runner.compare(["greeting_no_tools"])
    assert {profile for _, _, profile in observed} == {
        "standard", "fast", "lowest", "haiku",
    }
    assert all(only == ["greeting_no_tools"] for _, only, _ in observed)
    assert all(row["summary"]["usage"] == {"outputTokens": 3} for row in rows.values())


def test_token_counts_bypass_the_turn_event_queue(tmp_path):
    from test_codex_app_server import make

    usage = {"threadId": "thread", "turnId": "turn",
             "tokenUsage": {"total": {"inputTokens": 9, "outputTokens": 3, "unknown": "ignore"}}}
    client = make(tmp_path)
    try:
        init = client.start()
        assert "thread/tokenUsage/updated" not in init["params"]["capabilities"]["optOutNotificationMethods"]
        client.request("test/usage", {"updates": [usage, ["malformed"], {"threadId": "thread", "turnId": "turn"}]}, 5)
        assert client.poll_event(0)["method"] == "turn/completed"
        assert client.poll_event(0) is None
        assert client.take_token_usage("other", "turn") == {}
        assert client.take_token_usage("thread", "turn") == {"inputTokens": 9, "outputTokens": 3}
        assert client.take_token_usage("thread", "turn") == {}
    finally:
        client.close()


@pytest.mark.parametrize("finish, effort", [("tool_calls", ""), ("stop", "minimal")])
def test_api_benchmark_times_a_complete_inert_tool_call(tmp_path, capsys, finish, effort):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from scripts import benchmark_api_latency

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.path, json.loads(body)))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for data in (
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {
                    "name": "jarvis_execute", "arguments": '{"tool_name":"getTime","request_id":"benchmark-time",'}}]}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {
                    "arguments": '"arguments":{"location":"Tokyo"}}'}}]}, "finish_reason": finish}]},
                {"choices": [], "usage": {"completion_tokens": 7}},
            ):
                self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    key_file = tmp_path / "fake-key"
    key_file.write_text("fake-benchmark-secret")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            assert benchmark_api_latency.main([
                "--base-url", f"http://127.0.0.1:{server.server_port}/v1", "--model", "fake-model",
                "--key-file", str(key_file), "--requests", "1",
                *(["--reasoning-effort", effort] if effort else []),
            ]) == 0
        finally:
            server.shutdown()
            worker.join()
    assert len(requests) == 1
    path, body = requests[0]
    assert path == "/v1/chat/completions"
    if effort:
        assert body["reasoning_effort"] == effort
    else:
        assert "reasoning_effort" not in body
    assert body["tools"][0]["function"]["name"] == "jarvis_execute"
    output = capsys.readouterr().out
    assert "first_token_seconds" in output and "complete_tool_seconds" in output
    assert "fake-benchmark-secret" not in output


def test_api_benchmark_rejects_remote_http_before_reading_the_key(tmp_path):
    import pytest

    from scripts import benchmark_api_latency

    with pytest.raises(SystemExit) as error:
        benchmark_api_latency.main([
            "--base-url", "http://example.org/v1", "--model", "fake",
            "--key-file", str(tmp_path / "missing"),
        ])
    assert error.value.code == 2


def test_api_benchmark_does_not_follow_redirects(tmp_path, capsys):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from scripts import benchmark_api_latency

    paths = []

    class Redirect(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            paths.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/redirected")
            self.end_headers()

        def do_GET(self):
            paths.append(self.path)
            self.send_response(400)
            self.end_headers()

    key_file = tmp_path / "fake-key"
    key_file.write_text("fake-benchmark-secret")
    with HTTPServer(("127.0.0.1", 0), Redirect) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            assert benchmark_api_latency.main([
                "--base-url", f"http://127.0.0.1:{server.server_port}/v1",
                "--model", "fake-model", "--key-file", str(key_file),
            ]) == 1
        finally:
            server.shutdown()
            worker.join()
    assert paths == ["/v1/chat/completions"]
    assert "fake-benchmark-secret" not in capsys.readouterr().err


def test_lowest_effort_uses_the_advertised_levels_for_a_hidden_model():
    from evals.codex_runner import lowest_effort

    hidden = dict(LUNA, id="listed-alias", hidden=True,
                  supportedReasoningEfforts=[{"reasoningEffort": effort} for effort in ("high", "minimal", "low")])
    service, _, _, _ = build(cfg=make_cfg(codex_model="listed-alias", codex_reasoning_effort=""),
                             server_kwargs={"models": [hidden]})
    try:
        assert service.prepare() is None
        assert lowest_effort(service.selected_reasoning_efforts()) == "minimal"
    finally:
        service.close()
