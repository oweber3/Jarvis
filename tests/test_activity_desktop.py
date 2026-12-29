"""Desktop side of the activity log: the tray pause and Settings confirmation, the IPC lines and the
Settings rows. Rendered offscreen only; the confirmation dialog is replaced by a test double."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytestmark = pytest.mark.unit


class TestActivityPause:
    def test_checkmark_follows_settings_and_toggling_requests_pause_then_resume(self, qapp):
        from desktop_app.activity_menu import ActivityMenu

        menu = ActivityMenu()
        requests = []
        menu.pause_toggled.connect(requests.append)
        menu.set_state(enabled=True, paused=True)
        assert menu.pause_action.isChecked()
        assert requests == []
        menu.pause_action.trigger()
        menu.pause_action.trigger()
        assert requests == [False, True]

    def test_the_real_dialog_defaults_to_no(self, qapp, monkeypatch):
        from PyQt6.QtWidgets import QMessageBox
        from desktop_app import activity_menu

        captured = {}

        def fake_question(parent, title, text, buttons, default):
            captured.update(buttons=buttons, default=default)
            return QMessageBox.StandardButton.No

        monkeypatch.setattr(QMessageBox, "question", staticmethod(fake_question))
        assert activity_menu.confirm_delete(None) is False
        assert captured["default"] == QMessageBox.StandardButton.No


class TestStoredState:
    def test_reads_enabled_and_paused_from_settings(self, tmp_path, monkeypatch):
        from desktop_app.activity_menu import configured_state
        path = tmp_path / "config.json"
        monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
        path.write_text("{}")
        assert configured_state() == (False, False)
        path.write_text(json.dumps({"activity_log_enabled": True, "activity_log_paused": True}))
        assert configured_state() == (True, True)


class TestRequests:
    def app(self, **kw):
        defaults = dict(is_listening=False, is_bundled=False, daemon_process=None)
        defaults.update(kw)
        return SimpleNamespace(**defaults)

    def test_subprocess_mode_writes_the_protocol_lines(self):
        from desktop_app.activity_menu import request_line, send_request
        from jarvis.daemon import ACTIVITY_IPC_PREFIX

        written = []
        stdin = SimpleNamespace(write=written.append, flush=lambda: None)
        app = self.app(is_listening=True, daemon_process=SimpleNamespace(stdin=stdin))
        for action in ("pause", "resume", "delete"):
            send_request(app, action)
        assert written == [ACTIVITY_IPC_PREFIX + json.dumps({"action": a}) + "\n"
                           for a in ("pause", "resume", "delete")]
        assert request_line("pause") == ACTIVITY_IPC_PREFIX + json.dumps({"action": "pause"})

    def test_bundled_mode_calls_the_daemon_off_the_gui_thread(self, monkeypatch):
        import threading
        from desktop_app.activity_menu import send_request
        from jarvis import daemon

        seen = []
        done = threading.Event()
        gui = threading.current_thread()
        monkeypatch.setattr(daemon, "set_activity_paused",
                            lambda paused: (seen.append((paused, threading.current_thread())), done.set()))
        monkeypatch.setattr(daemon, "delete_activity_history",
                            lambda: (seen.append(("delete", threading.current_thread())), done.set()))
        app = self.app(is_listening=True, is_bundled=True)
        send_request(app, "pause")
        assert done.wait(2)
        done.clear()
        send_request(app, "delete")
        assert done.wait(2)
        assert [s[0] for s in seen] == [True, "delete"] and all(s[1] is not gui for s in seen)

    def test_without_a_daemon_pause_is_stored_and_delete_clears_the_database(self, tmp_path, monkeypatch):
        from desktop_app.activity_menu import send_request
        from jarvis.config import load_settings
        from jarvis.memory.activity_log import ActivityStore

        path = tmp_path / "config.json"
        path.write_text(json.dumps({"db_path": str(tmp_path / "jarvis.db")}))
        monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
        store = ActivityStore(str(tmp_path / "jarvis.db"))
        store.open_session(1.0, "p", "P", "t", end=5.0)
        store.close()

        app = self.app()
        send_request(app, "pause")
        assert load_settings().activity_log_paused is True
        send_request(app, "resume")
        assert load_settings().activity_log_paused is False
        send_request(app, "delete")
        store = ActivityStore(str(tmp_path / "jarvis.db"))
        assert store.sessions(0, 10) == []
        store.close()


class TestSettingsRows:
    def field(self, key):
        from desktop_app.settings_window import FIELD_METADATA
        return next(f for f in FIELD_METADATA if f.key == key)

    def test_every_activity_setting_is_exposed_on_the_privacy_page(self):
        from desktop_app.settings_window import CATEGORIES, FIELD_METADATA
        from jarvis.config import get_default_config

        keys = {k for k in get_default_config() if k.startswith("activity_log_")}
        exposed = {fm.key: fm for fm in FIELD_METADATA if fm.key.startswith("activity_log_")}
        assert keys == set(exposed)
        assert all(fm.category == "privacy" and fm.section == "Activity log" for fm in exposed.values())
        assert "privacy" in {key for key, _ in CATEGORIES}

    def test_the_toggle_says_exactly_what_is_recorded_and_where_it_stays(self):
        fm = self.field("activity_log_enabled")
        text = fm.description.lower()
        assert fm.field_type == "bool"
        for word in ("application", "window title", "off", "this computer"):
            assert word in text, word

    def test_cloud_sharing_is_a_separate_off_by_default_switch(self):
        from desktop_app.settings_window import PROVIDERS
        from jarvis.config import get_default_config
        for mode, name in PROVIDERS.items():
            fm = self.field(f"{mode}_share_activity_log")
            assert fm.field_type == "bool" and name in fm.description
            assert get_default_config()[fm.key] is False

    @pytest.mark.parametrize("key", ["activity_log_excluded_processes", "activity_log_private_title_markers"])
    def test_exclusion_lists_are_editable(self, key):
        assert self.field(key).field_type == "list"


@pytest.mark.parametrize("paused,action", [(True, "pause"), (False, "resume")])
def test_pause_changes_reach_the_runtime_without_restarting(qapp, monkeypatch, paused, action):
    from desktop_app.app import JarvisSystemTray
    from desktop_app import activity_menu
    sent = []
    monkeypatch.setattr(activity_menu, "send_request", lambda app, action: sent.append(action))
    tray = JarvisSystemTray.__new__(JarvisSystemTray)
    tray.is_listening = True
    tray._apply_settings_now({"activity_log_paused": paused, "api_share_activity_log": False})
    assert sent == [action]
