"""Settings, the tray and Autopilot share the same saved choices. No devices or model calls."""
import json
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QRect

from desktop_app import settings_window as sw
from desktop_app.app import JarvisSystemTray
from jarvis import config
from jarvis.autopilot import brains, protocol, session
from jarvis.desktop_events import DesktopEvent, PREFIX


@pytest.fixture
def settings(monkeypatch, qapp):
    from desktop_app import setup_wizard
    monkeypatch.setattr(sw, "get_input_devices", lambda: [("", "Default")])
    monkeypatch.setattr(setup_wizard, "check_cloud_mode", lambda mode: None)
    path = config.default_config_path()
    path.write_text(json.dumps(dict(_config_version=7, codex_enabled=True, reply_mode="codex")))
    dialog = sw.SettingsWindow(running=True)
    dialog.show()
    dialog._sidebar.setCurrentItem(dialog._page_items["computer"])
    dialog._widgets["autopilot_enabled"].click()
    qapp.processEvents()
    yield dialog
    dialog.close()


def choose(window, key, value):
    combo = window._widgets[key]
    combo.setCurrentIndex(combo.findData(value))


def test_diagnostics_switch_and_confirmed_deletion(settings, tmp_path, monkeypatch):
    switch = settings._widgets["autopilot_diagnostics"]
    assert not switch.isChecked()
    switch.click()
    assert config.load_settings().autopilot_diagnostics is True
    switch.click()
    assert config.load_settings().autopilot_diagnostics is False
    assert not sw.needs_restart("autopilot_diagnostics")
    settings._merged["db_path"] = str(tmp_path / "custom.db")
    opened = []
    monkeypatch.setattr(sw.QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or True)
    buttons = {button.text(): button for button in settings.findChildren(sw.QPushButton)}
    buttons["Open folder"].click()
    folder = tmp_path / "autopilot-logs"
    assert opened == [folder.as_posix()]
    ours = folder / "session-20261001T120000-abcdef123456.jsonl"
    other = folder / "notes.jsonl"
    ours.touch()
    other.touch()
    for reply in (sw.QMessageBox.StandardButton.No, sw.QMessageBox.StandardButton.Yes):
        def confirm(*args):
            assert args[-1] == sw.QMessageBox.StandardButton.No
            return reply
        monkeypatch.setattr(sw.QMessageBox, "question", confirm)
        buttons["Delete logs"].click()
        assert other.exists() and ours.exists() == (reply == sw.QMessageBox.StandardButton.No)


def until(qapp, condition):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        qapp.processEvents()
        if condition():
            return
        time.sleep(0.005)
    assert condition()


def test_missing_api_offers_the_signed_in_reply_model_without_changing_permissions(settings, qapp):
    choose(settings, "autopilot_brain", "api")
    settings._widgets["autopilot_share_with_cloud"].click()
    assert config.load_settings().autopilot_brain == "api"
    panel = settings.autopilot_status
    assert "API" in panel.message.text() and "not set up" in panel.message.text()
    until(qapp, lambda: panel.use.isVisible() and "ChatGPT" in panel.use.text())
    panel.use.click()
    saved = config.load_settings()
    assert saved.autopilot_brain == saved.reply_mode == "codex"
    assert saved.autopilot_share_with_cloud and not saved.api_enabled
    assert "Ready" in panel.message.text()


def test_follow_uses_saved_mode_and_sign_in_runs_off_the_gui_thread(settings, qapp, monkeypatch):
    from desktop_app import setup_wizard
    threads = []

    def signed_out(mode):
        threads.append(threading.get_ident())
        return "signed_out"

    monkeypatch.setattr(setup_wizard, "check_cloud_mode", signed_out)
    choose(settings, "reply_mode", "local")  # inspect, without Use
    panel = settings.autopilot_status
    assert "screen" in panel.message.text() and "Codex" in panel.message.text()
    settings._widgets["autopilot_share_with_cloud"].click()
    until(qapp, lambda: "not signed in" in panel.message.text())
    assert threads and threading.get_ident() not in threads
    panel.use.click()
    assert config.load_settings().autopilot_brain == "local"
    choose(settings, "autopilot_brain", "claude")
    assert "not allowed" in panel.message.text()


def test_restart_footer_fits_short_work_area_and_reports_autosave(settings, monkeypatch):
    assert "automatically" in settings.save_status.text()
    assert settings.restart.isVisible() and settings.restart.isEnabled()
    assert config.load_settings().autopilot_enabled
    monkeypatch.setattr(sw.SettingsWindow, "screen", lambda self: SimpleNamespace(
        availableGeometry=lambda: QRect(0, 0, 1024, 600)))
    other = sw.SettingsWindow(running=True)
    try:
        assert other.height() <= 600
        assert "No restart" in other.save_status.text()
    finally:
        other.close()


def test_listener_lost_while_editing_can_start_again_and_reports_real_outcome(qapp, monkeypatch):
    monkeypatch.setattr(sw, "get_input_devices", lambda: [("", "Default")])
    tray = JarvisSystemTray.__new__(JarvisSystemTray)
    tray.is_bundled = tray.is_listening = True
    tray._daemon_stop_expected = False
    tray._notifications = MagicMock()
    tray._show_listening_state = MagicMock()
    tray.daemon_thread = object()
    tray.stop_daemon = lambda: pytest.fail("already stopped")

    def start():
        tray.daemon_thread = object()
        tray.is_listening = True

    def edit(window):
        window.show()
        window._widgets["autopilot_enabled"].click()
        tray.is_listening = False
        tray._set_chat_daemon_status("crashed")
        window.restart.click()
        assert tray.is_listening and window.isVisible()
        assert "Starting" in window.save_status.text() and not window.restart.isEnabled()
        tray._on_daemon_output(PREFIX + DesktopEvent.LISTENER_READY, tray.daemon_thread)
        assert "Listening" in window.save_status.text() and not window.restart.isVisible()
        assert config.load_settings().autopilot_enabled
        window.close()

    monkeypatch.setattr(sw.SettingsWindow, "exec", edit)
    tray.start_daemon = start
    tray.show_settings()


def test_listener_failure_offers_restart_even_without_new_settings(qapp, monkeypatch):
    monkeypatch.setattr(sw, "get_input_devices", lambda: [("", "Default")])
    tray = JarvisSystemTray.__new__(JarvisSystemTray)
    tray.is_bundled = tray.is_listening = True
    tray._daemon_stop_expected = False
    tray._notifications = MagicMock()
    tray.daemon_thread = old = object()
    tray.status_action = MagicMock()
    monkeypatch.setattr("desktop_app.app.set_menu_icon", lambda *args: None)

    def edit(window):
        window.show()
        tray._on_daemon_output(PREFIX + DesktopEvent.LISTENER_EXITED, old)
        assert window.restart.isVisible() and window.restart.isEnabled()
        assert "unavailable" in window.save_status.text()
        window.restart.click()
        assert tray.daemon_thread is not old
        tray._on_daemon_finished(old)
        assert tray.is_listening and tray.daemon_thread is not None
        tray._set_chat_daemon_status("crashed")
        assert window.restart.isEnabled() and "stopped" in window.save_status.text()
        window.close()

    monkeypatch.setattr(sw.SettingsWindow, "exec", edit)
    tray.stop_daemon = lambda: setattr(tray, "is_listening", False)

    def start():
        tray.daemon_thread, tray.is_listening = object(), True

    tray.start_daemon = start
    tray.show_settings()


def test_follow_shows_sharing_for_saved_codex_while_inspecting_local(settings):
    choose(settings, "reply_mode", "local")
    assert settings.is_field_shown("autopilot_share_with_cloud")
    assert settings.is_field_shown("autopilot_codex_model")


def test_restart_timeout_keeps_old_thread_and_reports_failure(qapp, monkeypatch):
    from desktop_app import app
    monkeypatch.setattr(sw, "get_input_devices", lambda: [("", "Default")])
    tray = JarvisSystemTray.__new__(JarvisSystemTray)
    tray.is_bundled = tray.is_listening = True
    tray.daemon_thread = old = MagicMock()
    old.isFinished.return_value = False
    tray.daemon_process = None
    tray.app = tray.log_signals = tray._notifications = MagicMock()
    tray._show_listening_state = tray.update_icon = tray._set_face_asleep = MagicMock()
    tray.start_daemon = MagicMock()
    monkeypatch.setattr(app, "DiaryUpdateDialog", MagicMock())
    monkeypatch.setattr("jarvis.daemon.set_diary_update_callbacks", MagicMock())
    monkeypatch.setattr("jarvis.daemon.request_stop", MagicMock())
    clock = iter([0, 181])
    monkeypatch.setattr(app, "time", SimpleNamespace(time=lambda: next(clock), sleep=lambda _: None))

    def edit(window):
        window.show()
        window._widgets["autopilot_enabled"].click()
        window.restart.click()
        tray.start_daemon.assert_not_called()
        assert tray.daemon_thread is old and tray.is_listening
        assert "could not stop" in window.save_status.text() and window.restart.isEnabled()
        window.close()

    monkeypatch.setattr(sw.SettingsWindow, "exec", edit)
    tray.show_settings()


def test_missing_api_key_is_refused_before_any_screen_is_read(monkeypatch):
    monkeypatch.setattr("jarvis.api_connection.read_key", lambda address: "")
    cfg = SimpleNamespace(api_enabled=True, api_base_url="https://example.invalid/v1", api_model="test",
                          autopilot_share_with_cloud=True)
    with pytest.raises(brains.BrainError, match="key"):
        brains.create(cfg, "api")


def test_api_picture_reaches_the_transport_as_a_content_part(monkeypatch):
    @contextmanager
    def transport(url, payload, headers, cancel, deadline):
        sent.append(payload["messages"][-1]["content"])
        yield None

    sent = []
    monkeypatch.setattr("jarvis.api_connection.read_key", lambda address: "test")
    monkeypatch.setattr("jarvis.llm.backend._post", transport)
    cfg = SimpleNamespace(api_enabled=True, api_base_url="https://example.invalid/v1", api_model="test",
                          autopilot_share_with_cloud=True)
    brain = brains.create(cfg, "api")
    from jarvis.llm.backend import ChatEnd
    monkeypatch.setattr(type(brain._backend), "_read_chat_stream",
                        lambda self, response: iter([ChatEnd({"message": {"content": "ok"}})]))
    brain.ask("system", "help", image="ZmFrZQ==")
    assert sent == [[{"type": "text", "text": "help"},
                     {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,ZmFrZQ=="}}]]


@pytest.mark.parametrize("route", ["tray", "command"])
def test_missing_api_refusal_reaches_the_desktop_without_an_open_frame(route, monkeypatch):
    from jarvis.tools.builtin.autopilot_control import AutopilotControlTool
    from jarvis.tools.request_scope import user_commanding
    cfg = SimpleNamespace(autopilot_brain="api", autopilot_share_with_cloud=True)
    service = session.AutopilotService(cfg, None, None, reply_mode=lambda: "codex")
    tray = JarvisSystemTray.__new__(JarvisSystemTray)
    tray.is_listening = True
    tray._notifications = MagicMock()
    events = []
    done = threading.Event()
    service.set_deliver(lambda text: done.set())
    monkeypatch.setattr(session, "_service", service)
    monkeypatch.setattr(session, "_presenter", events.append)
    if route == "tray":
        service.handle_request({"type": "set_level", "level": "control"})
        assert done.wait(3)
    else:
        with user_commanding("autopilotControl"):
            reply = AutopilotControlTool().run({"action": "start", "level": "control"}, None)
            assert "API" in reply.reply_text
    assert not service.active and len(events) == 1
    event = protocol.parse_event(protocol.encode_event(events[0], "key"), "key")
    tray._on_autopilot_event(event)
    assert "API" in tray._notifications.autopilot_refused.call_args.args[0]
