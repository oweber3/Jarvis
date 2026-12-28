"""Wall-clock limits using local HTTP and Windows action fakes."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from jarvis.platform.windows import _bounded
from jarvis.tools.builtin import web_search
from jarvis.tools.builtin.windows import input_control


@pytest.mark.unit
@pytest.mark.parametrize("drip", [False, True])
def test_page_cascade_returns_available_content_at_deadline(monkeypatch, drip):
    stop = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            try:
                if self.path == "/quick":
                    self.wfile.write(b"<p>Available answer</p>")
                elif drip:
                    for _ in range(60):
                        self.wfile.write(b"x")
                        if stop.wait(0.05):
                            break
                else:
                    stop.wait(3)
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        # Exercise the real streamed fetch against a local fake. The SSRF
        # policy itself is covered separately by the URL guard tests.
        monkeypatch.setattr(
            web_search, "fetch_public", lambda url, *, deadline, **kwargs: requests.get(url, **kwargs),
        )
        try:
            start = time.monotonic()
            answer = web_search._cascade_fetch(
                [("Slow", base + "/slow"), ("Quick", base + "/quick")], wall_clock_sec=0.5,
            )
            elapsed = time.monotonic() - start
        finally:
            stop.set()
            server.shutdown()
            thread.join()
    assert elapsed < 0.8
    assert answer == "Available answer"


@pytest.mark.unit
def test_provider_deadline_keeps_an_instant_answer(monkeypatch):
    stop = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            try:
                if self.path.split("?", 1)[0] == "/instant":
                    self.wfile.write(b'{"Abstract":"An available instant answer"}')
                else:
                    while not stop.wait(0.05):
                        self.wfile.write(b"x")
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        get = requests.get

        def get_locally(url, **kwargs):
            path = "/instant" if url == "https://api.duckduckgo.com/" else "/lite"
            return get(base + path, **kwargs)

        monkeypatch.setattr(web_search.requests, "get", get_locally)
        monkeypatch.setattr(web_search, "_TOTAL_WALL_CLOCK_SEC", 0.5)
        context = SimpleNamespace(cfg=SimpleNamespace(), user_print=lambda message: None)
        try:
            start = time.monotonic()
            result = web_search.WebSearchTool().run({"search_query": "available answer"}, context)
            elapsed = time.monotonic() - start
        finally:
            stop.set()
            server.shutdown()
            thread.join()
    assert elapsed < 0.8
    assert "An available instant answer" in result.reply_text


@pytest.mark.unit
def test_hung_windows_worker_keeps_its_slot(monkeypatch):
    monkeypatch.setattr(_bounded, "_WORKER_SLOTS", threading.BoundedSemaphore(1))
    release = threading.Event()
    finished = threading.Event()

    def blocked_read():
        release.wait(2)
        finished.set()

    try:
        with pytest.raises(TimeoutError, match="did not finish"):
            _bounded.run_bounded(blocked_read, 0.05)
        with pytest.raises(TimeoutError, match="did not start"):
            _bounded.run_bounded(lambda: pytest.fail("A saturated worker must not start"), 0.05)
    finally:
        release.set()
        assert finished.wait(1)


@pytest.mark.unit
def test_late_clipboard_action_reports_unknown(monkeypatch):
    release = threading.Event()
    writes = []
    finished = threading.Event()

    def write(text):
        release.wait(2)
        writes.append(text)
        finished.set()
        return {"length": len(text)}

    monkeypatch.setattr(input_control, "_CLIPBOARD_TIMEOUT_SEC", 0.05)
    monkeypatch.setattr(input_control.input_control, "write_clipboard", write)
    context = SimpleNamespace(cfg=SimpleNamespace(), user_print=lambda message: None)
    try:
        result = input_control.InputControlTool().run(
            {"action": "clipboard_write", "text": "fake"}, context,
        )
        assert not result.success and result.outcome_unknown
        assert "outcome is unknown" in result.reply_text.lower()
        assert "do not repeat" not in result.reply_text.lower()
        assert not writes
    finally:
        release.set()
        assert finished.wait(1)
    assert writes == ["fake"]
