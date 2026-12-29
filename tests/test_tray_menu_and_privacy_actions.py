"""Exercise the tray and Settings without starting Jarvis."""
import io
import json
import threading

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def tray(qapp, monkeypatch):
    from PyQt6.QtWidgets import QSystemTrayIcon
    from desktop_app.app import JarvisSystemTray
    from desktop_app.face_widget import FaceWindow

    monkeypatch.setattr("desktop_app.cuda_recovery.cuda_recovery_action", lambda **kwargs: None)
    tray = JarvisSystemTray.__new__(JarvisSystemTray)
    tray.tray_icon = QSystemTrayIcon()
    tray.face_window = FaceWindow()
    tray.is_listening = False
    tray.is_bundled = False
    tray.daemon_process = None
    yield tray
    tray.face_window.close()


def labels(menu):
    return ["|" if action.isSeparator() else action.text()
            for action in menu.actions() if action.isVisible()]


def test_menu_order_and_submenus(tray):
    from PyQt6.QtGui import QAction
    from jarvis.bridge.modes import LABELS, LOCAL, MODES

    tray.create_menu()
    assert labels(tray.menu) == [
        "Stopped", "Start Listening", "|", "Open Chat", "Show Jarvis", f"Reply Mode: {LABELS[LOCAL]}",
        "|", "History", "Phone Access…", "Settings…", "Help", "|", "Quit Jarvis",
    ]
    menus = {a.text(): a.menu() for a in tray.menu.actions() if a.menu()}
    assert labels(menus["History"]) == ["Memory", "Dictation History"]
    assert labels(menus["Help"]) == [
        "Logs", "Runtime Status", "Check for Updates", "Setup Wizard", "Open Config Folder", "Open Data Folder",
    ]
    assert len(labels(menus[f"Reply Mode: {LABELS[LOCAL]}"])) == len(MODES)
    for action in (tray.settings_action, tray.quit_action):
        assert action.menuRole() == QAction.MenuRole.NoRole
    tray._show_listening_state(True)
    assert labels(tray.menu)[:2] == ["Listening", "Stop Listening"]
    assert not tray.menu.actions()[0].isEnabled()


def test_face_action_follows_every_show_and_hide(tray):
    tray.create_menu()
    tray.face_action.trigger()
    assert tray.face_window.isVisible() and tray.face_action.text() == "Hide Jarvis"
    tray.face_action.trigger()
    assert not tray.face_window.isVisible() and tray.face_action.text() == "Show Jarvis"
    tray.face_window.show()
    assert tray.face_action.text() == "Hide Jarvis"
    tray.face_window.close()
    assert tray.face_action.text() == "Show Jarvis"


def test_history_submenu_opens_dictation_history(tray):
    from PyQt6.QtWidgets import QWidget

    tray.dictation_history_window = QWidget()
    tray.create_menu()
    history = next(a.menu() for a in tray.menu.actions() if a.text() == "History")
    next(a for a in history.actions() if a.text() == "Dictation History").trigger()
    assert tray.dictation_history_window.isVisible()
    tray.dictation_history_window.close()


def test_gpu_recovery_is_in_help(tray, monkeypatch):
    from types import SimpleNamespace

    recovery = SimpleNamespace(label="Reinstall GPU libraries")
    monkeypatch.setattr("desktop_app.cuda_recovery.cuda_recovery_action", lambda **kwargs: recovery)
    tray.create_menu()
    help_menu = next(a.menu() for a in tray.menu.actions() if a.text() == "Help")
    assert recovery.label in labels(help_menu)
    assert recovery.label not in labels(tray.menu)


def test_activity_pause_appears_only_when_enabled(tray, monkeypatch):
    from jarvis.config import default_config_path

    path = default_config_path()
    tray.create_menu()
    assert "Pause Activity Log" not in labels(tray.menu)
    path.write_text('{"activity_log_enabled": true, "activity_log_paused": true}', encoding="utf-8")
    tray.menu.aboutToShow.emit()
    action = next(a for a in tray.menu.actions() if a.text() == "Pause Activity Log")
    assert action.isVisible() and action.isCheckable() and action.isChecked()
    requests = []
    monkeypatch.setattr("desktop_app.activity_menu.send_request",
                        lambda owner, request: requests.append((owner, request)))
    action.trigger()
    assert requests == [(tray, "resume")]
    path.write_text("{}", encoding="utf-8")
    tray.menu.aboutToShow.emit()
    assert "Pause Activity Log" not in labels(tray.menu)


@pytest.mark.parametrize("route", ["bundled", "subprocess", "stopped"])
@pytest.mark.parametrize("feature, action, label", [
    ("activity", "delete", "Delete Activity History…"),
    ("documents", "delete", "Delete Document Index…"),
    ("documents", "rebuild", "Rebuild Document Index…"),
])
def test_settings_button_dispatches_without_saving(tray, monkeypatch, route, feature, action, label):
    from types import SimpleNamespace
    from PyQt6.QtWidgets import QDialog, QMessageBox, QPushButton
    from desktop_app import settings_window
    from jarvis import daemon
    from jarvis.config import default_config_path, load_settings
    from jarvis.documents import runtime as documents
    from jarvis.memory import activity_runtime as activity

    path = default_config_path()
    monkeypatch.setattr(settings_window, "default_config_path", lambda: path)
    path.write_text(json.dumps({"document_search_enabled": action == "rebuild"}), encoding="utf-8")
    load_settings()
    tray.is_listening = route != "stopped"
    tray.is_bundled = route == "bundled"
    wire = io.StringIO()
    tray.daemon_process = SimpleNamespace(stdin=wire) if route == "subprocess" else None
    succeeded = threading.Event()
    if feature == "activity":
        monkeypatch.setattr(settings_window, "sys", SimpleNamespace(platform="win32"))
        monkeypatch.setattr(daemon, "delete_activity_history", succeeded.set)
        monkeypatch.setattr(activity, "delete_history", succeeded.set)
        prefix = daemon.ACTIVITY_IPC_PREFIX
    else:
        daemon_handler = "rebuild_document_index" if action == "rebuild" else "delete_document_index"
        monkeypatch.setattr(daemon, daemon_handler, succeeded.set)
        monkeypatch.setattr(documents, "delete_index", succeeded.set)
        prefix = daemon.DOCUMENTS_IPC_PREFIX

    answer = QMessageBox.StandardButton.No

    def ask(parent, title, text, buttons, default):
        assert parent is dialog
        assert "delete" in text.lower()
        assert default == QMessageBox.StandardButton.No
        return answer

    def exercise(window):
        nonlocal dialog, answer
        dialog = window
        button = next(b for b in window.findChildren(QPushButton) if b.text() == label)
        assert button.isEnabled()
        checkbox = window._widgets["screen_awareness_enabled"]
        checkbox.setChecked(not checkbox.isChecked())
        edited = checkbox.isChecked()
        original = path.read_bytes()
        assert load_settings().screen_awareness_enabled == edited
        button.click()
        assert not succeeded.is_set() and not wire.getvalue()
        answer = QMessageBox.StandardButton.Yes
        button.click()
        if route == "subprocess":
            assert wire.getvalue().startswith(prefix)
            assert json.loads(wire.getvalue().removeprefix(prefix)) == {"action": action}
        else:
            assert succeeded.wait(2)
        assert path.read_bytes() == original
        assert checkbox.isChecked() == edited
        return QDialog.DialogCode.Rejected

    dialog = None
    monkeypatch.setattr(QMessageBox, "question", ask)
    monkeypatch.setattr(settings_window.SettingsWindow, "exec", exercise)
    tray.show_settings()


def test_rebuild_uses_the_saved_document_search_switch(qapp, monkeypatch):
    from PyQt6.QtWidgets import QPushButton
    from desktop_app import settings_window
    from jarvis.config import default_config_path

    monkeypatch.setattr(settings_window, "default_config_path", default_config_path)
    window = settings_window.SettingsWindow()
    rebuild = next(b for b in window.findChildren(QPushButton) if b.text() == "Rebuild Document Index…")
    assert not rebuild.isEnabled()
    window._widgets["document_search_enabled"].setChecked(True)
    assert rebuild.isEnabled()
    window.close()
