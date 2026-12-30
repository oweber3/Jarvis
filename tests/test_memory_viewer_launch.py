"""Opening the memory viewer and the server behind it.

The window stays responsive while the server starts, says it is loading, and
loads the page only once Jarvis's own server answers on the port. The
source-run child writes a start-up banner to a log file in the log directory,
so however much it writes it keeps answering, and a start-up failure still
shows what the child printed. Ports are free ones, never 5050.
"""
import http.server
import socket
import sys
import threading
import time
import webbrowser

import pytest

from PyQt6.QtWidgets import QApplication, QLabel


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _child(port: int, preamble: str = "") -> list[str]:
    """A stand-in server child that proves its identity with the key it was given."""
    code = (
        "import http.server, json, os, sys, time, urllib.parse\n"
        "from jarvis.webchat import identity\n"
        f"{preamble}\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_GET(self):\n"
        "        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)\n"
        "        body = json.dumps({'proof': identity.proof(\n"
        "            os.environ['JARVIS_MEMORY_VIEWER_KEY'], q['nonce'][0])}).encode()\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Length', str(len(body)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(body)\n"
        f"http.server.ThreadingHTTPServer(('127.0.0.1', {port}), H).serve_forever()\n"
    )
    return [sys.executable, "-c", code]


_EXIT = [sys.executable, "-c", "import sys; print('memory viewer exploded'); sys.exit(3)"]


def _pump(condition, timeout: float = 20.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


def _settle(window):
    assert _pump(lambda: window._server_worker is None), "the server check never reported back"


def _text(window) -> str:
    return " ".join(label.text() for label in window.findChildren(QLabel))


@pytest.fixture
def opened(monkeypatch):
    urls = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: urls.append(url) or True)
    return urls


@pytest.fixture
def viewer(qapp, tmp_path, monkeypatch, opened):
    """A memory viewer window with no web engine, logging into ``tmp_path``."""
    import desktop_app.app as app_mod
    import desktop_app.paths as paths_mod

    monkeypatch.setattr(app_mod, "HAS_WEBENGINE", False)
    monkeypatch.setattr(paths_mod, "get_log_dir", lambda: tmp_path)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    window = app_mod.MemoryViewerWindow()
    window.MEMORY_VIEWER_PORT = _free_port()
    window.launches = []

    def command(cmd=_child(window.MEMORY_VIEWER_PORT, "time.sleep(1.5)")):
        window.launches.append(cmd)
        return cmd

    window._server_command = command
    yield window
    window.close()
    window.stop_server()


@pytest.mark.unit
def test_opening_shows_a_loading_state_without_waiting_for_the_server(viewer, opened):
    started = time.monotonic()
    viewer.show()

    assert time.monotonic() - started < 1.0
    assert "Starting" in _text(viewer)
    assert opened == []
    _settle(viewer)
    assert opened == [f"http://localhost:{viewer.MEMORY_VIEWER_PORT}"]


@pytest.mark.unit
def test_opening_twice_quickly_starts_one_server(viewer, opened):
    viewer.show()
    viewer.hide()
    viewer.show()
    _settle(viewer)

    assert len(viewer.launches) == 1
    assert len(opened) == 1


@pytest.mark.unit
def test_closing_while_loading_opens_nothing_and_reopening_works(viewer, opened):
    viewer.show()
    viewer.close()
    _settle(viewer)
    assert opened == []

    viewer.show()
    _settle(viewer)
    assert len(opened) == 1
    assert len(viewer.launches) == 1


@pytest.mark.unit
def test_reopening_after_a_failure_tries_again(viewer, opened, capsys):
    viewer._server_command = lambda: _EXIT
    viewer.show()
    _settle(viewer)
    assert "failed to start" in _text(viewer)
    assert opened == []
    assert "memory viewer exploded" in capsys.readouterr().out

    viewer.close()
    viewer._server_command = lambda: _child(viewer.MEMORY_VIEWER_PORT)
    viewer.show()
    _settle(viewer)
    assert len(opened) == 1
    assert "failed to start" not in _text(viewer)


@pytest.mark.unit
def test_another_program_on_the_port_is_not_opened(viewer, opened):
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", viewer.MEMORY_VIEWER_PORT), http.server.SimpleHTTPRequestHandler)
    server.RequestHandlerClass.log_message = lambda *a: None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        viewer.show()
        _settle(viewer)
    finally:
        server.shutdown()
        server.server_close()

    assert opened == []
    assert viewer.launches == []
    assert "another program" in _text(viewer)


@pytest.mark.unit
def test_quitting_while_loading_leaves_no_server_behind(viewer, opened):
    viewer.show()
    assert _pump(lambda: viewer.server_process is not None)
    child = viewer.server_process

    viewer.stop_server()

    assert child.poll() is not None
    _settle(viewer)
    assert opened == []


@pytest.mark.unit
def test_server_that_writes_a_lot_still_starts(viewer):
    """Output beyond any pipe buffer does not block the server before it listens."""
    noisy = ("for _ in range(40000):\n"
             "    sys.stdout.write('GET /api/search?q=x HTTP/1.1 200 -\\n')\n"
             "sys.stdout.flush()")
    viewer._server_command = lambda: _child(viewer.MEMORY_VIEWER_PORT, noisy)

    assert viewer.start_server() is True


@pytest.mark.unit
def test_start_up_failure_shows_what_the_server_printed(viewer, capsys):
    viewer._server_command = lambda: _EXIT

    assert viewer.start_server() is False
    assert "memory viewer exploded" in capsys.readouterr().out


@pytest.mark.unit
def test_bundled_server_that_never_listens_is_a_failure(viewer, monkeypatch):
    pytest.importorskip("flask")
    from desktop_app import memory_viewer

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(memory_viewer.app, "run", lambda **kwargs: None)

    assert viewer.start_server() is False


@pytest.mark.unit
def test_bundled_server_proves_it_is_jarvis(viewer):
    pytest.importorskip("flask")
    from desktop_app import memory_viewer

    before = dict(memory_viewer.app.config)
    sys.frozen = True  # restored by the viewer fixture's monkeypatch
    try:
        assert viewer.start_server() is True
        assert viewer.start_server() is True  # reused, and still verified
    finally:
        memory_viewer.app.config.clear()
        memory_viewer.app.config.update(before)


@pytest.mark.unit
def test_server_does_not_log_each_request():
    """Request lines (which carry memory search terms) stay out of the log file."""
    import logging

    pytest.importorskip("flask")
    from desktop_app import memory_viewer

    logger = logging.getLogger("werkzeug")
    before = logger.level
    try:
        memory_viewer.quiet_request_log()
        assert not logger.isEnabledFor(logging.INFO)
    finally:
        logger.setLevel(before)
