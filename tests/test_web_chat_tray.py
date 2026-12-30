"""The tray's Chat entry opens the web chat when it is turned on, and the classic chat otherwise."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

import desktop_app.app as app_mod


class FakeWebChatWindow:
    created = []

    def __init__(self, port, daemon_status="stopped", **kwargs):
        self.port = port
        self.statuses = [daemon_status]
        self.shown = 0
        self.has_embedded_view = True
        self.url = f"http://127.0.0.1:{port}/"
        self.identity = kwargs.get("identity")
        self.verified = True
        FakeWebChatWindow.created.append(self)

    def set_server_port(self, port):
        self.port = port

    def verified_browser_url(self):
        return self.url if self.verified else None

    def set_daemon_status(self, status):
        self.statuses.append(status)

    def show(self):
        self.shown += 1

    def raise_(self):
        pass

    def activateWindow(self):
        pass


@pytest.fixture(autouse=True)
def fake_window(monkeypatch):
    FakeWebChatWindow.created = []
    monkeypatch.setattr("desktop_app.web_chat_window.WebChatWindow", FakeWebChatWindow)


def make_tray(port, *, listening=True):
    tray = app_mod.JarvisSystemTray.__new__(app_mod.JarvisSystemTray)
    tray.web_chat_window = None
    tray._web_chat_port = port
    tray._reply_mode = "local"
    tray.is_listening = listening
    return tray


@pytest.mark.unit
class TestChatEntry:
    def test_the_web_chat_opens_from_the_tray(self, qapp):
        tray = make_tray(8766)
        tray.show_chat()
        assert len(FakeWebChatWindow.created) == 1 and FakeWebChatWindow.created[0].port == 8766
        assert FakeWebChatWindow.created[0].shown == 1

    def test_the_window_starts_in_the_daemons_state(self, qapp):
        make_tray(8766, listening=True).show_chat()
        make_tray(8766, listening=False).show_chat()
        assert [w.statuses[0] for w in FakeWebChatWindow.created] == ["running", "stopped"]

    def test_the_same_window_is_reused(self, qapp):
        tray = make_tray(8766)
        tray.show_chat()
        tray.show_chat()
        assert len(FakeWebChatWindow.created) == 1
        assert FakeWebChatWindow.created[0].shown == 2

    def test_daemon_state_changes_reach_the_web_chat_window(self, qapp):
        tray = make_tray(8766)
        tray.show_chat()
        tray._set_chat_daemon_status("stopped")
        tray._set_chat_daemon_status("running")
        assert FakeWebChatWindow.created[0].statuses[-2:] == ["stopped", "running"]

    def test_a_missing_embedded_browser_opens_the_default_browser(self, qapp, monkeypatch):
        opened = []
        monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
        tray = make_tray(8766)
        tray.web_chat_window = FakeWebChatWindow(8766, "running")
        tray.web_chat_window.has_embedded_view = False
        tray.show_chat()
        assert opened == ["http://127.0.0.1:8766/"]
        assert tray.web_chat_window.shown == 0

    def test_the_default_browser_is_not_sent_to_a_server_that_is_not_jarvis(self, qapp, monkeypatch):
        opened = []
        monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
        tray = make_tray(8766)
        tray.web_chat_window = FakeWebChatWindow(8766, "running")
        tray.web_chat_window.has_embedded_view = False
        tray.web_chat_window.verified = False
        tray.show_chat()
        assert opened == []
        assert tray.web_chat_window.shown == 1  # the window says why instead

    def test_the_window_checks_against_the_tray_identity(self, qapp):
        tray = make_tray(8766)
        tray.is_bundled = False
        tray._web_chat_token = "c" * 64
        tray.show_chat()
        assert FakeWebChatWindow.created[0].identity() == "c" * 64


@pytest.mark.unit
class TestReadingTheSetting:
    def test_settings_give_the_configured_port(self):
        from jarvis.config import update_config_values
        assert update_config_values({"web_chat_port": 9200})
        assert app_mod.configured_web_chat_port() == 9200

    @pytest.mark.parametrize("contents", ["{", '{"web_chat_port": "nine"}', '{"web_chat_port": 1}'])
    def test_an_unusable_setting_uses_the_default_port(self, contents):
        from jarvis.config import default_config_path, get_default_config
        default_config_path().write_text(contents, encoding="utf-8")
        assert app_mod.configured_web_chat_port() == get_default_config()["web_chat_port"]
