"""Web chat start-up: loopback only and a free port when the preferred one is taken."""
import http.client
import socket
from types import SimpleNamespace

import pytest

from fake_webchat_backend import FakeWebChatBackend
from jarvis.webchat import runtime


def settings(tmp_path, **values):
    base = dict(web_chat_port=0, db_path=str(tmp_path / "jarvis.db"))
    base.update(values)
    return SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def stopped():
    yield
    runtime.stop()


@pytest.mark.unit
class TestRuntime:
    def test_always_available_without_the_ui_switch(self, tmp_path):
        server = runtime.start(settings(tmp_path), backend=FakeWebChatBackend())
        assert server is runtime.current() and server.port > 0

    def test_the_page_is_served(self, tmp_path, capsys):
        server = runtime.start(settings(tmp_path), backend=FakeWebChatBackend())
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.request("GET", "/api/state")
        response = conn.getresponse()
        assert response.status == 200
        conn.close()
        assert "💬" in capsys.readouterr().out

    def test_it_listens_on_the_loopback_interface_only(self, tmp_path):
        server = runtime.start(settings(tmp_path), backend=FakeWebChatBackend())
        assert server._httpd.server_address[0] == "127.0.0.1"

    def test_chats_live_in_the_jarvis_database_file(self, tmp_path):
        server = runtime.start(settings(tmp_path), backend=FakeWebChatBackend())
        server.hub.new_chat()
        assert (tmp_path / "jarvis.db").exists()

    def test_a_taken_port_uses_a_free_loopback_port_and_preserves_the_preference(self, tmp_path, capsys):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        try:
            port = blocker.getsockname()[1]
            cfg = settings(tmp_path, web_chat_port=port)
            server = runtime.start(cfg, backend=FakeWebChatBackend())
            assert server is not None and server.port != port
            assert cfg.web_chat_port == port and server.requested_port == port
            from desktop_app.web_chat_window import verify_web_chat, JARVIS
            assert verify_web_chat(server.port, server.identity_token) == JARVIS
        finally:
            blocker.close()

    def test_stop_closes_the_port(self, tmp_path):
        server = runtime.start(settings(tmp_path), backend=FakeWebChatBackend())
        port = server.port
        runtime.stop()
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()

    def test_starting_again_replaces_the_running_server(self, tmp_path):
        first = runtime.start(settings(tmp_path), backend=FakeWebChatBackend())
        first_port = first.port
        second = runtime.start(settings(tmp_path), backend=FakeWebChatBackend())
        assert runtime.current() is second
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", first_port), timeout=1).close()

    def test_optional_benchmark_uses_verified_chat_and_keeps_identity_out_of_logs(self, tmp_path):
        import io
        import json
        from docs.benchmarks.efficiency_harness import run_bench

        backend = FakeWebChatBackend()
        server = runtime.start(settings(tmp_path), backend=backend)
        data = {"token": server.identity_token, "port": server.port}
        ready = "__WEB_CHAT__:" + json.dumps({"type": "ready", "data": data})
        log = io.StringIO()
        lines, identity = [], {}
        run_bench.reader(SimpleNamespace(stdout=[ready, "Listening!"]), lines, log, identity)
        assert server.identity_token not in log.getvalue() + repr(lines)
        assert run_bench.submit_chat(identity, "Test question")
        assert backend.submitted == ["Test question"]
        assert not run_bench.submit_chat(dict(identity, token="wrong"), "Keep private")
        assert backend.submitted == ["Test question"]
