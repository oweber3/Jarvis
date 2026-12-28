"""The desktop window around the web chat: the daemon-status page, loading the chat, retrying, and links.

The embedded browser is replaced by a stub with the same two members the window uses, so no Chromium
starts. See ``webchat/webchat.spec.md``, Desktop window.
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import QUrl, pyqtSignal
from PyQt6.QtWidgets import QWidget

from desktop_app.web_chat_window import FOREIGN, JARVIS, UNREACHABLE, WebChatWindow, is_chat_url, web_chat_url

PORT = 8766


class StubView(QWidget):
    loadFinished = pyqtSignal(bool)

    def __init__(self):
        super().__init__()
        self.loaded = []

    def setUrl(self, url: QUrl) -> None:
        self.loaded.append(url.toString())


class Verifier:
    """Stands in for the identity check: says Jarvis (or whatever ``verdict`` is) and records calls."""

    def __init__(self, verdict=JARVIS):
        self.verdict = verdict
        self.calls = []

    def __call__(self, port, token):
        self.calls.append((port, token))
        return self.verdict


@pytest.fixture
def window(qapp):
    view = StubView()
    verifier = Verifier()
    win = WebChatWindow(PORT, "stopped", view_factory=lambda: view, retry_ms=15,
                        identity=lambda: "token", verifier=verifier)
    win.stub = view
    win.verifier = verifier
    yield win
    win.close()


def pump(qapp, ms=120):
    import time
    end = time.time() + ms / 1000
    while time.time() < end:
        qapp.processEvents()
        time.sleep(0.005)


def running(window, qapp):
    """Report the daemon running and let the identity check (on its own thread) come back."""
    window.set_daemon_status("running")
    pump(qapp, 60)


def test_the_chat_address_is_the_loopback_port():
    assert web_chat_url(PORT) == f"http://127.0.0.1:{PORT}/"


class TestDaemonStatusPage:
    def test_status_page_has_no_decorative_badge_or_logo(self, window):
        from PyQt6.QtWidgets import QLabel
        labels = window._notice_page.findChildren(QLabel)
        assert all(label.pixmap().isNull() for label in labels)
        assert [label.text() for label in labels] == [window._notice_title.text(), window._notice_body.text()]

    @pytest.mark.parametrize("status", ["starting", "stopping", "stopped", "crashed"])
    def test_a_daemon_that_is_not_running_shows_a_status_page_not_the_chat(self, window, status):
        window.set_daemon_status(status)
        assert not window.is_showing_chat()
        assert window.notice_text()
        assert window.stub.loaded == []

    def test_each_state_says_something_different(self, window):
        texts = set()
        for status in ("starting", "stopping", "stopped", "crashed"):
            window.set_daemon_status(status)
            texts.add(window.notice_text())
        assert len(texts) == 4

    def test_a_crash_tells_the_owner_how_to_recover(self, window):
        window.set_daemon_status("crashed")
        assert "tray" in window.notice_text().lower()


class TestLoadingTheChat:
    def test_a_running_daemon_loads_the_chat_once(self, window, qapp):
        running(window, qapp)
        running(window, qapp)
        assert window.stub.loaded == [web_chat_url(PORT)]

    def test_the_chat_shows_once_the_page_has_loaded(self, window, qapp):
        running(window, qapp)
        assert not window.is_showing_chat()
        window.stub.loadFinished.emit(True)
        assert window.is_showing_chat()

    def test_a_restarted_daemon_reloads_the_page(self, window, qapp):
        running(window, qapp)
        window.stub.loadFinished.emit(True)
        window.set_daemon_status("stopped")
        running(window, qapp)
        assert len(window.stub.loaded) == 2

    def test_a_page_that_is_not_up_yet_is_retried_until_it_loads(self, window, qapp):
        running(window, qapp)
        window.stub.loadFinished.emit(False)
        assert not window.is_showing_chat()
        pump(qapp)
        attempts = len(window.stub.loaded)
        assert attempts >= 2
        window.stub.loadFinished.emit(True)
        assert window.is_showing_chat()
        pump(qapp)
        assert len(window.stub.loaded) == attempts  # no more retries once it loaded

    def test_retries_stop_when_the_daemon_stops(self, window, qapp):
        running(window, qapp)
        window.stub.loadFinished.emit(False)
        window.set_daemon_status("stopped")
        pump(qapp)
        before = len(window.stub.loaded)
        pump(qapp)
        assert len(window.stub.loaded) == before

    def test_a_page_that_never_comes_up_explains_what_to_check(self, window, qapp):
        running(window, qapp)
        window.stub.loadFinished.emit(False)
        assert "settings" in window.notice_text().lower()


class TestOnlyJarvisIsShown:
    def test_every_load_is_checked_against_the_current_identity(self, window, qapp):
        running(window, qapp)
        window.stub.loadFinished.emit(False)
        pump(qapp)
        assert window.verifier.calls and all(call == (PORT, "token") for call in window.verifier.calls)
        assert len(window.verifier.calls) >= len(window.stub.loaded) >= 2

    def test_another_program_on_the_port_is_never_loaded_and_the_window_says_so(self, window, qapp):
        window.verifier.verdict = FOREIGN
        running(window, qapp)
        pump(qapp)
        assert window.stub.loaded == []
        assert not window.is_showing_chat()
        assert "another program" in window.notice_text().lower()

    def test_the_chat_loads_once_jarvis_holds_the_port_again(self, window, qapp):
        window.verifier.verdict = FOREIGN
        running(window, qapp)
        window.verifier.verdict = JARVIS
        pump(qapp)
        assert window.stub.loaded and window.stub.loaded[0] == web_chat_url(PORT)

    def test_nothing_on_the_port_yet_means_waiting(self, window, qapp):
        window.verifier.verdict = UNREACHABLE
        running(window, qapp)
        assert window.stub.loaded == []
        assert "waiting" in window.notice_text().lower()

    def test_an_unknown_identity_loads_nothing_and_asks_no_server(self, qapp):
        view, verifier = StubView(), Verifier()
        win = WebChatWindow(PORT, "stopped", view_factory=lambda: view, retry_ms=15,
                            identity=lambda: None, verifier=verifier)
        try:
            running(win, qapp)
            assert view.loaded == [] and verifier.calls == []
            assert not win.is_showing_chat()
        finally:
            win.close()

    def test_a_check_that_returns_after_the_daemon_stopped_loads_nothing(self, qapp):
        import threading
        release = threading.Event()

        def slow(port, token):
            release.wait(2)
            return JARVIS

        view = StubView()
        win = WebChatWindow(PORT, "stopped", view_factory=lambda: view, identity=lambda: "token", verifier=slow)
        try:
            win.set_daemon_status("running")
            win.set_daemon_status("stopped")
            release.set()
            pump(qapp, 150)
            assert view.loaded == []
        finally:
            win.close()


class TestWithoutAnEmbeddedBrowser:
    def test_the_window_says_the_chat_opens_in_the_default_browser(self, qapp):
        win = WebChatWindow(PORT, "running", view_factory=lambda: None)
        try:
            assert not win.has_embedded_view
            assert "browser" in win.notice_text().lower()
        finally:
            win.close()


class TestLinks:
    def test_only_the_chat_itself_may_be_shown_in_the_window(self):
        assert is_chat_url(QUrl(f"http://127.0.0.1:{PORT}/"), PORT)
        assert is_chat_url(QUrl(f"http://127.0.0.1:{PORT}/assets/index.js"), PORT)

    @pytest.mark.parametrize("address", [
        "https://example.com/", "http://127.0.0.1:9999/", "http://localhost:8766/", "http://127.0.0.1.evil.example:8766/",
        "file:///C:/Windows/win.ini", "javascript:alert(1)", "http://[::1]:8766/",
    ])
    def test_everything_else_is_not(self, address):
        assert not is_chat_url(QUrl(address), PORT)


def test_the_platform_close_shortcut_hides_the_window_and_keeps_it(window, qapp):
    """As in the desktop chat: Ctrl+W (Cmd+W) hides the chat; the conversation and the window stay for the tray."""
    from PyQt6.QtGui import QKeySequence, QShortcut

    window.show()
    pump(qapp, 30)
    closing = [s for s in window.findChildren(QShortcut)
               if set(QKeySequence.keyBindings(QKeySequence.StandardKey.Close)) <= set(s.keys())]
    assert closing, "no shortcut for the platform's close keys"
    closing[0].activated.emit()
    pump(qapp, 30)
    assert not window.isVisible()
    window.show()
    assert window.isVisible()


def test_missing_browser_explains_how_to_retry_and_only_opens_a_verified_page(qapp, monkeypatch):
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
    verdict = FOREIGN
    win = WebChatWindow(PORT, "running", view_factory=lambda: None, identity=lambda: "token",
                        verifier=lambda *_: verdict)
    try:
        assert not win._retry_button.isHidden()
        win._retry_button.click()
        assert opened == []
        verdict = JARVIS
        win._retry_button.click()
        assert opened == [web_chat_url(PORT)]
    finally:
        win.close()


def test_a_stopped_daemon_explains_that_chat_needs_listening(window):
    window.set_daemon_status("stopped")
    assert "Start Listening" in window.notice_text()
    assert "chat" in window.notice_text().lower()


def test_open_window_uses_actual_port_after_a_restart(window, qapp):
    window.set_server_port(12349)
    running(window, qapp)
    assert window.stub.loaded == [web_chat_url(12349)]
